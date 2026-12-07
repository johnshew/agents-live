"""Lifecycle composition above the runtime and agent ports."""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from .. import agent, paths, runtime, state
from ..runtime import convergence, handoff
from ..runtime.hosts import system as hostruntime
from ..state import ownership, registry as repos
from ..obs import clock, admin


class CollectionUnavailable(RuntimeError):
    pass


class PlanChanged(RuntimeError):
    pass


@dataclass(frozen=True)
class Collected:
    subscriptions: tuple[runtime.Subscription, ...]
    unavailable_repositories: tuple[str, ...]
    legacy: tuple[tuple[Path, str], ...] = ()
    broken_definitions: tuple[tuple[Path, str], ...] = ()
    protected_scopes: tuple[str, ...] = ()
    protected_targets: tuple[str, ...] = ()
    protected_process_keys: tuple[str, ...] = ()
    unknown_metadata: tuple[tuple[Path, tuple[str, ...]], ...] = ()
    started_updates: tuple[tuple[Path, frozenset[str]], ...] = ()


def collect(
    *,
    additions: dict[Path, set[str]] | None = None,
    removals: dict[Path, set[str]] | None = None,
    selected_roots: Iterable[Path] | None = None,
    persist: bool = True,
    installed_items: tuple[runtime.InstalledTrigger, ...] | None = None,
) -> Collected:
    additions = {
        root.resolve(): names for root, names in (additions or {}).items()}
    removals = {
        root.resolve(): names for root, names in (removals or {}).items()}
    try:
        registry = repos.load()
    except ValueError as exc:
        raise CollectionUnavailable(str(exc)) from exc
    candidates = (
        (Path(value) for value in registry["repos"].values())
        if selected_roots is None else selected_roots
    )
    roots_by_path: dict[Path, bool] = {}
    for root in candidates:
        resolved = root.resolve()
        roots_by_path[resolved] = resolved.is_dir()
    roots = list(roots_by_path.items())
    host = runtime.current()
    try:
        if installed_items is None:
            installed_items = tuple(host.trigger_store.list())
        installed = {item.key for item in installed_items}
        running_watchers = (
            host.supervisor.owned(role="watcher")
            if selected_roots is not None else []
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise CollectionUnavailable(
            f"trigger store is unreadable: {exc}") from exc
    discovered: dict[Path, dict[str, tuple[runtime.Subscription, ...]]] = {}
    specs_by_root: dict[Path, dict[str, agent.AgentSpec]] = {}
    unavailable: list[str] = []
    selected_scopes = {f"repo:{root}" for root in roots_by_path}
    selected_installed_keys = {
        item.key for item in installed_items if item.scope in selected_scopes}
    protected: list[str] = (
        sorted({
            item.scope
            for item in installed_items
            if selected_roots is not None
            and item.scope.startswith("repo:")
            and item.scope not in selected_scopes
        })
    )
    broken: list[tuple[Path, str]] = []
    broken_by_root: dict[Path, tuple[agent.BrokenDefinition, ...]] = {}
    for root, readable in roots:
        if not readable:
            unavailable.append(str(root))
            protected.append(f"repo:{root}")
            discovered[root] = {}
            continue
        try:
            root_specs, discovered[root], root_broken = _discover(root)
        except runtime.WatchSyntaxError as exc:
            raise CollectionUnavailable(
                f"invalid watch configuration in {root}: {exc}") from exc
        except (OSError, agent.DefinitionError, ValueError) as exc:
            unavailable.append(f"{root}: {exc}")
            protected.append(f"repo:{root}")
            discovered[root] = {}
        else:
            specs_by_root[root] = {
                spec.identifier: spec for spec in root_specs}
            broken.extend((item.path, item.message) for item in root_broken)
            broken_by_root[root] = root_broken

    registry_roots: set[Path] = set()
    blocked_ownership_roots: set[Path] = set()
    for root, readable in roots:
        if not readable:
            continue
        try:
            if not ownership.local_only(root):
                registry_roots.add(root)
        except ownership.OwnershipUnavailableError as exc:
            unavailable.append(f"{root}: {exc}")
            protected.append(f"repo:{root}")
            blocked_ownership_roots.add(root)

    owners_by_root: dict[Path, dict[str, str]] = {}
    for root in registry_roots:
        try:
            owners_by_root[root] = ownership.load_owners(root=root)
        except ownership.OwnershipUnavailableError as exc:
            unavailable.append(f"{root}: {exc}")
            protected.append(f"repo:{root}")
            blocked_ownership_roots.add(root)

    owner_by_identifier: dict[str, str | None] = {}
    for root, owners in owners_by_root.items():
        if root in blocked_ownership_roots:
            continue
        try:
            specs = specs_by_root.get(root, {}).values()
            owner_by_identifier.update(ownership.resolve_owners(
                ((spec.identifier, spec.name) for spec in specs), owners))
        except ownership.OwnershipUnavailableError as exc:
            unavailable.append(f"{root}: {exc}")
            protected.append(f"repo:{root}")
            blocked_ownership_roots.add(root)

    snapshots: dict[Path, frozenset[str]] = {}
    initialized: dict[Path, bool] = {}
    legacy: list[tuple[Path, str]] = []
    for root, definitions in discovered.items():
        adopted = {
            name for name, subscriptions in definitions.items()
            if any(item.key in installed for item in subscriptions)
        }
        try:
            legacy_names = host.legacy_agents(str(root))
        except (OSError, RuntimeError, ValueError) as exc:
            raise CollectionUnavailable(
                f"legacy trigger store is unreadable for {root}: {exc}") from exc
        identifiers_by_name: dict[str, list[str]] = {}
        for identifier, spec in specs_by_root.get(root, {}).items():
            identifiers_by_name.setdefault(spec.name, []).append(identifier)
        for name in legacy_names:
            matches = identifiers_by_name.get(name, [])
            if len(matches) > 1:
                raise CollectionUnavailable(
                    f"legacy trigger {name!r} in {root} is ambiguous; "
                    "start the intended definitions by canonical identifier")
            if matches:
                adopted.add(matches[0])
        try:
            initialized[root] = state.load(root).initialized
            snapshot = state.load_or_adopt(root, adopted, persist=False)
        except state.StartedStateUnavailable as exc:
            raise CollectionUnavailable(str(exc)) from exc
        snapshots[root] = frozenset(
            (snapshot.agents | additions.get(root, set()))
            - removals.get(root, set()))
        legacy.extend(
            (root, name) for name in legacy_names
            if identifiers_by_name.get(name, [None])[0] in snapshots[root]
        )

    started_updates = []
    for root, agents in snapshots.items():
        complete = (
            f"repo:{root}" not in protected
            and not broken_by_root.get(root))
        explicit = bool(additions.get(root) or removals.get(root))
        if (not agents and not initialized.get(root)
                and not complete and not explicit):
            # Incomplete empty adoption would spend the one chance to adopt.
            continue
        started_updates.append((root, agents))
        if persist:
            state.replace(root, agents)

    desired: list[runtime.Subscription] = []
    for root, definitions in discovered.items():
        if root in blocked_ownership_roots:
            continue
        for identifier in sorted(snapshots[root]):
            if root in registry_roots:
                owner = owner_by_identifier.get(identifier)
                if owner is not None and not ownership.owns(owner):
                    continue
            desired.extend(definitions.get(identifier, ()))
    desired.append(maintenance_subscription())
    # A started definition that stopped parsing has an unknown desired state,
    # not an empty one, so its artifacts are held rather than withdrawn.
    protected_targets = [
        f"agent:{identifier}"
        for root, items in broken_by_root.items()
        for identifier in (item.identifier_in(root) for item in items)
        if identifier in snapshots.get(root, frozenset())
    ]
    return Collected(
        tuple(desired),
        tuple(unavailable),
        tuple(legacy),
        tuple(broken),
        tuple(protected),
        tuple(protected_targets),
        tuple(sorted({
            process.key
            for process in running_watchers
            if selected_roots is not None
            and process.key
            and process.key not in selected_installed_keys
        })),
        tuple(
            (spec.prompt_path, spec.unknown_metadata)
            for specs in specs_by_root.values()
            for spec in specs.values()
            if spec.unknown_metadata
        ),
        tuple(started_updates),
    )


@dataclass(frozen=True)
class MaintenancePlan:
    epoch: int
    inputs: tuple[tuple[Path, bytes | None], ...]
    collected: Collected
    runtime_plan: convergence.Plan


def _maintenance_inputs() -> tuple[tuple[Path, bytes | None], ...]:
    def token(path: Path) -> tuple[Path, bytes | None]:
        try:
            return path, path.read_bytes()
        except FileNotFoundError:
            return path, None

    registry_token = token(repos.config_path())
    roots = sorted(set(repos.load()["repos"].values()))
    return (registry_token, *(
        token(paths.repo_state_dir(Path(root)) / "started.json")
        for root in roots
    ))


def plan_maintenance() -> MaintenancePlan:
    try:
        epoch = handoff.commit_epoch()
        inputs = _maintenance_inputs()
        host = runtime.current()
        installed = tuple(host.trigger_store.list())
        watchers = tuple(host.supervisor.owned(role="watcher"))
        collected = collect(persist=False, installed_items=installed)
        prepared = convergence.plan(
            collected.subscriptions,
            installed=installed,
            watchers=watchers,
            protected_scopes=collected.protected_scopes,
            protected_targets=collected.protected_targets,
            protected_process_keys=collected.protected_process_keys,
            _host=host,
        )
        return MaintenancePlan(epoch, inputs, collected, prepared)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CollectionUnavailable(str(exc)) from exc


def maintenance_plan_current(prepared: MaintenancePlan) -> bool:
    """Revalidate under the gate; an interrupted writer requires a fresh plan."""
    try:
        epoch = handoff.commit_epoch()
        if epoch % 2:
            # Holding the gate proves the odd writer is no longer running.
            with handoff.commit():
                pass
            return False
        return (
            prepared.epoch % 2 == 0
            and epoch == prepared.epoch
            and _maintenance_inputs() == prepared.inputs
        )
    except (OSError, ValueError) as exc:
        raise CollectionUnavailable(str(exc)) from exc


def commit_maintenance(prepared: MaintenancePlan) -> runtime.Converged:
    """Caller holds the gate and has revalidated the plan."""
    try:
        with handoff.commit():
            for root, agents in prepared.collected.started_updates:
                state.replace(root, agents)
            result = _cleanup_legacy(
                prepared.collected, convergence.commit(prepared.runtime_plan),
                host=prepared.runtime_plan.host)
            _observe_clocks(prepared.collected, result)
            return result
    except (OSError, state.StartedStateUnavailable, ValueError) as exc:
        raise CollectionUnavailable(str(exc)) from exc


def converge(
    *,
    additions: dict[Path, set[str]] | None = None,
    removals: dict[Path, set[str]] | None = None,
    selected_roots: Iterable[Path] | None = None,
    dry_run: bool = False,
) -> runtime.Converged:
    try:
        with handoff.gate(), (nullcontext() if dry_run else handoff.commit()):
            return _converge(
                additions=additions, removals=removals,
                selected_roots=selected_roots, dry_run=dry_run)
    except hostruntime.LockBusy as exc:
        raise CollectionUnavailable(
            "runtime activation or convergence is in progress; retry shortly") from exc
    except (OSError, ValueError) as exc:
        raise CollectionUnavailable(str(exc)) from exc


def _converge(
    *,
    additions: dict[Path, set[str]] | None = None,
    removals: dict[Path, set[str]] | None = None,
    selected_roots: Iterable[Path] | None = None,
    dry_run: bool = False,
) -> runtime.Converged:
    collected = collect(
        additions=additions,
        removals=removals,
        selected_roots=selected_roots,
        persist=not dry_run,
    )
    converged = runtime.converge(
        collected.subscriptions,
        dry_run=dry_run,
        protected_scopes=collected.protected_scopes,
        protected_targets=collected.protected_targets,
        protected_process_keys=collected.protected_process_keys,
    )
    if dry_run:
        return converged
    result = _cleanup_legacy(collected, converged, host=runtime.current())
    _observe_clocks(collected, result)
    return result


def _observe_clocks(collected: Collected, result: runtime.Converged) -> None:
    try:
        clock.observe(collected.subscriptions, protected_scopes=collected.protected_scopes,
                      protected_targets=collected.protected_targets,
                      complete=not result.failed)
    except (OSError, ValueError, TypeError) as exc:
        admin.record("clock-observation", status="error", message=str(exc))


def _cleanup_legacy(
    collected: Collected, converged: runtime.Converged, *,
    host: runtime.HostAdapter,
) -> runtime.Converged:
    if converged.failed:
        return converged
    done = list(converged.done)
    failed = list(converged.failed)
    for root, name in collected.legacy:
        operation = runtime.Operation(
            "remove-legacy", f"{root}:{name}",
            "canonical subscriptions replaced legacy triggers")
        try:
            host.remove_legacy(str(root), name)
        except Exception as exc:
            failed.append((operation, str(exc)))
        else:
            done.append(operation)
    health = converged.health
    if failed and health.healthy:
        health = runtime.Health(
            False, health.liveness, health.budget_tripped,
            (*health.detail, "legacy trigger cleanup failed"))
    return runtime.Converged(
        False, tuple(done), tuple(failed), health)


def _discover(
    root: Path,
) -> tuple[
    tuple[agent.AgentSpec, ...],
    dict[str, tuple[runtime.Subscription, ...]],
    tuple[agent.BrokenDefinition, ...],
]:
    result: dict[str, tuple[runtime.Subscription, ...]] = {}
    discovery = agent.discover(root)
    for spec in discovery.specs:
        config = spec.execution
        if config is None:
            continue
        subscriptions: list[runtime.Subscription] = []
        scope = f"repo:{root}"
        target = f"agent:{spec.identifier}"
        for schedule in config.schedules:
            canonical = runtime.parse_schedule(schedule).canonical
            subscriptions.append(runtime.Subscription.create(
                scope=scope, target=target, kind="schedule", trigger=canonical))
        if config.watch:
            watch = runtime.parse_watch(config.watch)
            runtime.validate_watch_paths(watch, root)
            subscriptions.append(runtime.Subscription.create(
                scope=scope, target=target, kind="watch", trigger=watch.canonical))
        result[spec.identifier] = tuple(subscriptions)
    return discovery.specs, result, discovery.broken


def maintenance_subscription() -> runtime.Subscription:
    identity = ownership.current_owner_id()
    installation = identity.rsplit(":", 1)[-1]
    return runtime.Subscription.create(
        scope=f"runtime:{installation}",
        target="runtime",
        kind="schedule",
        trigger="*/5 * * * *",
    )
