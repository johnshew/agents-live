"""Report definitions in the user's started, stopped, and run vocabulary."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ... import __version__, agent, obs, paths, runtime, state
from ...state import ownership, registry as repos, user_config
from .. import agent_view, component_updates as updates, identity, resolve


def _policy(spec: agent.AgentSpec,
            registered: dict[str, str] | None = None) -> dict[str, object] | None:
    """How the definition runs, for callers that would otherwise parse it.

    Deliberately omits env, whose values are the definition's secrets.
    *registered* maps a schedule to the task definition Task Scheduler
    holds for it, so diagnostics compare the registered trigger, not
    only the one that would be computed now (#609).
    """
    config = spec.execution
    if config is None:
        return None
    policy: dict[str, object] = {
        "selector": config.selector.canonical,
        "provider": config.selector.provider,
        "model": config.selector.model,
        "mode": config.mode,
        "schedules": list(config.schedules),
        "watch": config.watch,
        "mcps": list(config.mcps),
        "pre_processor": config.pre_processor,
        "post_processor": config.post_processor,
    }
    schedule_diagnostics = []
    for schedule in config.schedules:
        try:
            from ...runtime.hosts import task_scheduler
            schedule_diagnostics.append(task_scheduler.diagnostics(
                schedule, registered=(registered or {}).get(schedule)))
        except Exception:
            pass
    if schedule_diagnostics:
        policy["schedule_diagnostics"] = schedule_diagnostics
    return policy


def _registered_triggers(root: Path, spec: agent.AgentSpec) -> dict[str, str]:
    """Task definitions registered for *spec*'s schedules, on Windows only."""
    from ...runtime.hosts import system as hostruntime
    if spec.execution is None or hostruntime.id() != hostruntime.WINDOWS:
        return {}
    try:
        read = getattr(runtime.current().trigger_store, "registered_definition", None)
        if read is None:
            return {}
        found: dict[str, str] = {}
        for schedule in spec.execution.schedules:
            key = runtime.Subscription.create(
                scope=f"repo:{root.resolve()}", target=f"agent:{spec.identifier}",
                kind="schedule", trigger=runtime.parse_schedule(schedule).canonical,
            ).key
            document = read(key)
            if document is not None:
                found[schedule] = document
        return found
    except Exception:
        # Status reports what it can read; an unreadable store only
        # removes the comparison, as the diagnostics above already do.
        return {}


def _rows(root: Path, selected: str | None = None) -> list[dict[str, object]]:
    logs = paths.repo_state_dir(root) / "logs"
    failure_streaks = obs.consecutive_failures(
        obs.files(logs, strict=True), strict=True)
    try:
        started = state.load(root)
        started_names = started.agents if started.initialized else frozenset()
        state_error = None
    except state.StartedStateUnavailable as exc:
        started_names = frozenset()
        state_error = str(exc)
    try:
        discovery = agent.discover(root)
        discovered = {spec.identifier: spec for spec in discovery.specs}
        unloadable = discovery.broken
    except agent.DefinitionError as exc:
        discovered = {}
        unloadable = (agent.BrokenDefinition(root, str(exc)),)
    ownership_available = True
    owner_by_identifier: dict[str, str | None] = {
        identifier: None for identifier in discovered
    }
    is_owner_by_identifier: dict[str, bool] = {
        identifier: True for identifier in discovered
    }
    try:
        if not ownership.local_only(root):
            owners = ownership.load_owners(root=root)
            owner_by_identifier.update(ownership.resolve_owners(
                ((spec.identifier, spec.name) for spec in discovered.values()),
                owners,
            ))
            is_owner_by_identifier = {
                identifier: ownership.owns(owner) if owner is not None else True
                for identifier, owner in owner_by_identifier.items()
            }
    except ownership.OwnershipUnavailableError:
        ownership_available = False
        is_owner_by_identifier = {
            identifier: False for identifier in discovered
        }
    observations = agent_view.runtime_observations(
        root, tuple(discovered.values()), started_names,
        is_owner_by_identifier,
        failure_streaks=failure_streaks,
    )
    identifiers = set(discovered) | set(started_names)
    if selected:
        try:
            identifiers &= {agent.load(selected, root=root).identifier}
        except agent.DefinitionError:
            identifiers &= {selected}
    rows = []
    for identifier in sorted(identifiers):
        load_error = state_error
        description = None
        policy = None
        prompt_path = None
        unknown_metadata: list[str] = []
        name = identifier
        owner = owner_by_identifier.get(identifier)
        try:
            spec = discovered.get(identifier) or agent.load(identifier, root=root)
            name = spec.name
            description = spec.properties.description
            policy = _policy(spec, _registered_triggers(root, spec)
                             if identifier in started_names else None)
            prompt_path = str(spec.prompt_path)
            unknown_metadata = list(spec.unknown_metadata)
        except agent.DefinitionError as exc:
            load_error = str(exc)
        rows.append({
            "repository": str(root),
            "name": name,
            "identifier": identifier,
            "state": "started" if identifier in started_names else "stopped",
            "loadable": load_error is None,
            "description": description,
            "path": prompt_path,
            "execution": policy,
            "unknown_metadata": unknown_metadata,
            "owner": owner,
            "is_owner": is_owner_by_identifier.get(identifier, False),
            "ownership_available": ownership_available,
            "consecutive_failures": observations.get(
                identifier, (failure_streaks.get(identifier, 0),
                             "not-required"))[0],
            "watcher_liveness": observations.get(
                identifier, (0, "not-required"))[1],
            "trigger_liveness": observations.get(
                identifier, (0, "not-required", None, "unavailable"))[3],
            "error": load_error,
        })
    for item in unloadable:
        if selected and item.name != selected:
            continue
        rows.append({
            "repository": str(root),
            "name": item.name,
            "identifier": "",
            "state": "unloadable",
            "loadable": False,
            "description": None,
            "path": str(item.path),
            "execution": None,
            "unknown_metadata": [],
            "owner": None,
            "is_owner": False,
            "ownership_available": ownership_available,
            "consecutive_failures": 0,
            "watcher_liveness": "not-required",
            "trigger_liveness": "unavailable",
            "error": item.message,
        })
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("name", nargs="?")
    parser.add_argument("--all-repos", action="store_true")
    args = parser.parse_args(argv)
    warnings: list[str] = []
    try:
        host_settings = user_config.load_host_settings(warnings=warnings)
    except ValueError as exc:
        host_settings = user_config.HostSettings()
        warnings.append(f"{exc}; using default Host Settings")
    try:
        component_updates = updates.snapshot()
    except ValueError as exc:
        component_updates = {}
        warnings.append(str(exc))
    try:
        if args.all_repos:
            registry = repos.load()
            roots = [Path(value) for value in registry["repos"].values()]
        else:
            roots = [state.resolve_root(allow_sole_registered=True)]
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    rows = [row for root in roots for row in _rows(root, args.name)]
    if args.name and not rows and not args.all_repos:
        rows = _elsewhere(args.name, roots[0])
    if os.environ.get("AGENTS_LIVE_JSON") == "1":
        payload: dict[str, object] = {
            "ok": True,
            "runtime": identity.details(__version__),
            "capabilities": {"no_content_logs": True, "verified_descendant_cancellation": True},
            "host_settings": host_settings.to_dict(),
            "component_updates": component_updates,
            "agents": rows,
        }
        if warnings:
            payload["warnings"] = warnings
        print(json.dumps(payload))
    else:
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        print(identity.label(__version__))
        for name, update in component_updates.items():
            print(f"Updates {updates.describe(name, update)}")
        print(
            f"Host Settings: updates agents-live={host_settings.updates.agents_live}, "
            f"providers={host_settings.updates.provider_default}, "
            f"overrides={json.dumps(host_settings.updates.providers, sort_keys=True)}; "
            f"WSL keep-alive={str(host_settings.wsl.keep_alive).lower()}; "
            f"dashboard port={host_settings.dashboard.port}, "
            f"auto-start={str(host_settings.dashboard.auto_start).lower()}, "
            f"auto-open-browser={str(host_settings.dashboard.auto_open_browser).lower()}")
        if not rows:
            print("No agent definitions found.")
        else:
            for row in rows:
                suffix = f" ({row['error']})" if row["error"] else ""
                raw_failures = row["consecutive_failures"]
                failures = raw_failures if isinstance(raw_failures, int) else 0
                if failures:
                    suffix += f"; {failures} consecutive failure(s)"
                trigger_liveness = row["trigger_liveness"]
                if (row["state"] == "started"
                        and trigger_liveness not in {"registered", "not-required"}):
                    detail = str(trigger_liveness).removeprefix("missing: ")
                    suffix += f"; trigger mismatch: {detail}"
                label = row["identifier"] or "unreadable"
                print(f"{row['name']} ({label}): {row['state']}{suffix}")
    return 0


def _elsewhere(name: str, root: Path) -> list[dict[str, object]]:
    """Rows for a name this repository does not have, if a peer does.

    A read of a registered repository owns no state, so the fallback is
    safe to run whenever the local lookup came back empty (#388); an
    explicit repository selection still narrows it away. Reporting is
    not selection, so several answers are all listed rather than refused:
    the caller sees each qualified identifier and can pick one.
    """
    if resolve.repository_pinned():
        return []
    found: list[dict[str, object]] = []
    for candidate in resolve.registered_roots(exclude=root):
        found.extend(_rows(candidate, name))
    return found


if __name__ == "__main__":
    raise SystemExit(main())
