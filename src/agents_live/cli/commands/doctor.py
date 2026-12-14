"""Read runtime health and optionally invoke the one convergence path."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

from ... import agent, deploy, paths, plugins, runtime, state
from ...agent import providers
from ...agent.values import ProviderCli
from ...runtime.hosts import system as hostruntime
from ...state import ownership, registry as repos, user_config
from .. import agent_view, component_updates as updates, lifecycle, update_check
from . import internal


HEALTH_STALE_SECONDS = 60 * 60


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all-repos", action="store_true")
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args(argv)
    settings_check = _host_settings_check()
    component_check = _component_updates_check()
    if args.quick:
        checks = [] if settings_check["ok"] else [settings_check]
        checks.append(_quick())
        if not component_check["ok"] or component_check.get("component_updates"):
            checks.append(component_check)
        return _finish(checks, json_mode=True)
    checks: list[dict[str, object]] = [settings_check, component_check]
    try:
        registry = repos.load()
    except ValueError as exc:
        checks.append({"check": "repository registry", "ok": False, "detail": str(exc)})
        registry = None
    else:
        checks.append({"check": "repository registry", "ok": True,
                       "detail": f"{len(registry['repos'])} registered"})
    host_check_index = len(checks)
    try:
        health = runtime.health()
    except (OSError, RuntimeError, ValueError) as exc:
        checks.append({
            "check": "host runtime", "ok": False, "detail": str(exc)})
    else:
        checks.append(_host_check(health))
    checks.append(_installation_check())
    selected_roots: tuple[Path, ...] | None = ()
    if registry is not None:
        repository_items = sorted(registry["repos"].items())
        if not args.all_repos:
            try:
                selected_root = state.resolve_root(allow_sole_registered=True)
            except (KeyError, ValueError):
                repository_items = []
            else:
                selected_name = next((
                    name for name, value in repository_items
                    if Path(value).resolve() == selected_root
                ), selected_root.name)
                repository_items = [(selected_name, str(selected_root))]
        checks.extend({
            "check": f"plugin {item.plugin.name} ({item.plugin.root.name})",
            "ok": item.ok,
            "detail": item.detail,
        } for item in plugins.load([
            Path(value).resolve() for _name, value in repository_items
            if os.path.isdir(value)
        ]))
        checked_roots: list[Path] = []
        for name, value in repository_items:
            root = state.resolve_root(value) if os.path.isdir(value) else None
            if root is None:
                checks.append({
                    "check": f"repository {name}", "ok": False,
                    "detail": "registered but cannot be read; its triggers are preserved",
                })
                continue
            checked_roots.append(root)
            git_index = _git_index_check(root, name)
            if git_index is not None:
                checks.append(git_index)
            try:
                state.load(root)
            except state.StartedStateUnavailable as exc:
                checks.append({
                    "check": f"started state {name}", "ok": False, "detail": str(exc)})
            else:
                checks.append({
                    "check": f"started state {name}", "ok": True, "detail": "readable"})
                torn = _damaged_records(root)
                if torn:
                    # Reported, not failed: the loss is in history a
                    # healthy host can no longer change, and a permanent
                    # nonzero exit would gate every check that reads it.
                    checks.append({
                        "check": f"event log {name}", "ok": True,
                        "detail": (
                            f"{torn} unreadable record(s) from before "
                            "record-atomic appends; that history will not "
                            "appear in logs, timeline, or the dashboard"),
                    })
            checks.append(_ownership_check(root, name))
        selected_roots = None if args.all_repos else tuple(checked_roots)
        collected = None
        try:
            collected = lifecycle.collect(
                selected_roots=selected_roots, persist=False)
        except lifecycle.CollectionUnavailable as exc:
            checks.append({
                "check": "definition collection", "ok": False,
                "detail": str(exc),
            })
        else:
            for detail in collected.unavailable_repositories:
                checks.append({
                    "check": "definition collection", "ok": False,
                    "detail": f"{detail}; its installed triggers are preserved",
                })
            for _, message in collected.broken_definitions:
                checks.append({
                    "check": "definition", "ok": False, "detail": message,
                })
            for path, keys in collected.unknown_metadata:
                checks.append({
                    "check": "definition metadata",
                    "ok": False,
                    "detail": (
                        f"{path}: unrecognized metadata "
                        f"{', '.join(keys)}; this may be a typo or require "
                        "a newer agents-live runtime"
                    ),
                })
            if isinstance(collected, lifecycle.Collected):
                try:
                    gaps = agent_view.trigger_registration_gaps(
                        collected.subscriptions)
                except (OSError, RuntimeError, ValueError) as exc:
                    checks.append({
                        "check": "started triggers", "ok": False,
                        "detail": f"registrations cannot be verified: {exc}",
                    })
                else:
                    for identifier, reasons in sorted(gaps.items()):
                        checks.append({
                            "check": f"started trigger {identifier}",
                            "ok": False,
                            "detail": "; ".join(reasons),
                        })
        if hostruntime.id() == hostruntime.WINDOWS:
            configured, required = _configured_provider_names({
                "repos": dict(repository_items),
            }, {(item.scope, item.target) for item in collected.subscriptions}
                if collected is not None else set())
            for check in _provider_cli_checks(configured):
                name = str(check["check"]).removeprefix("provider CLI ")
                if name not in required:
                    ready = "ready" if check["ok"] else "not ready"
                    check = {
                        **check, "ok": True,
                        "detail": f"on-demand launch {ready}; {check['detail']}",
                    }
                checks.append(check)
            if collected is not None:
                checks.extend(_schedule_trigger_checks(collected.subscriptions))
        health_payload = _health_payload(paths.health_beacon_path())
        if health_payload is not None:
            checks.extend(_agent_failure_checks(health_payload))
    if args.repair or args.dry_run:
        try:
            result = lifecycle.converge(
                selected_roots=selected_roots, dry_run=args.dry_run)
        except lifecycle.CollectionUnavailable as exc:
            checks.append({"check": "repair", "ok": False, "detail": str(exc)})
        else:
            if not args.dry_run:
                checks[host_check_index] = _host_check(result.health)
            checks.append({
                "check": "repair",
                "ok": not result.failed,
                "detail": f"{len(result.done)} changes, {len(result.failed)} failures",
            })
    return _finish(checks)


def _host_settings_check() -> dict[str, object]:
    warnings: list[str] = []
    try:
        settings = user_config.load_host_settings(warnings=warnings)
    except ValueError as exc:
        return {"check": "Host Settings", "ok": False, "detail": str(exc)}
    return {
        "check": "Host Settings", "ok": not warnings,
        "detail": "; ".join(warnings) if warnings else
                  "valid user config (defaults apply to absent settings)",
        "host_settings": settings.to_dict(),
    }


def _component_updates_check() -> dict[str, object]:
    try:
        components = updates.snapshot()
    except ValueError as exc:
        return {"check": "component updates", "ok": False, "advisory": True,
                "detail": str(exc)}
    failed = any(value["error"] or value["result"] == "updating"
                 for value in components.values())
    return {
        "check": "component updates", "ok": not failed, "advisory": True,
        "detail": "; ".join(updates.describe(name, value)
                            for name, value in components.items()) if components else
                  "cached checks only; use agents-live updates --check to refresh",
        "component_updates": components,
    }


def _schedule_trigger_checks(
    subscriptions: Iterable[runtime.Subscription],
) -> list[dict[str, object]]:
    """Registered clock triggers that will not fire as their schedules ask.

    A task registered before a host UTC offset change keeps firing at the
    old instant after a daylight saving or time zone change, and dispatch
    then skips every firing as not due without failing anything (#609).
    """
    read = getattr(runtime.current().trigger_store, "registered_definition", None)
    if read is None:
        return []
    from ...runtime.hosts import task_scheduler
    checks: list[dict[str, object]] = []
    compared = 0
    for item in subscriptions:
        if item.kind != "schedule" or item.trigger.strip() == "@reboot":
            continue
        label = item.target.removeprefix("agent:")
        try:
            document = read(item.key)
        except (OSError, RuntimeError, ValueError) as exc:
            checks.append({"check": f"schedule trigger {label}", "ok": False,
                           "detail": f"registered trigger cannot be read: {exc}"})
            continue
        if document is None:
            continue
        compared += 1
        drift = task_scheduler.trigger_drift(document, [item.trigger])
        if drift is not None:
            checks.append({
                "check": f"schedule trigger {label}", "ok": False,
                "detail": (
                    f"{item.trigger}: {drift}; automatic maintenance "
                    "re-registers it, or run `agents-live doctor --repair`"),
            })
    if compared and not checks:
        checks.append({"check": "schedule triggers", "ok": True,
                       "detail": f"{compared} registered for the current local UTC offset"})
    return checks


def _configured_provider_names(
    registry: dict, desired: set[tuple[str, str]],
) -> tuple[set[str], set[str]]:
    """Return locally eligible providers and those required by started agents."""
    names: set[str] = set()
    required: set[str] = set()
    for value in registry.get("repos", {}).values():
        root = state.resolve_root(value) if os.path.isdir(value) else None
        if root is None:
            continue
        try:
            discovery = agent.discover(root)
            started = state.load(root).agents
            owners = {} if ownership.local_only(root) else ownership.resolve_owners(
                ((spec.identifier, spec.name) for spec in discovery.specs),
                ownership.load_owners(root=root))
        except (OSError, ValueError, agent.DefinitionError,
                state.StartedStateUnavailable, ownership.OwnershipUnavailableError):
            continue
        for spec in discovery.specs:
            owner = owners.get(spec.identifier)
            if owner is not None and not ownership.owns(owner):
                continue
            config = spec.execution
            if config is None:
                continue
            try:
                provider = providers.get(config.selector.provider)
            except ValueError:
                continue
            if provider.cli.executable:
                names.add(provider.name)
                if spec.identifier in started or (
                    f"repo:{root}", f"agent:{spec.identifier}"
                ) in desired:
                    required.add(provider.name)
    return names, required


def _provider_cli_checks(names: set[str]) -> list[dict[str, object]]:
    host = hostruntime.id()
    checks = []
    for name in sorted(names):
        try:
            provider = providers.get(name)
        except ValueError as exc:
            checks.append({
                "check": f"provider CLI {name}",
                "ok": False,
                "detail": str(exc),
            })
            continue
        cli = provider.cli
        if not cli.executable:
            continue
        try:
            executable = hostruntime.pin_executable(cli.executable)
        except hostruntime.ExecutableNotFound as exc:
            install = cli.install_command(host)
            remedy = (
                f"; install the native CLI with `{install}`" if install
                else "; install the native CLI"
            )
            checks.append({
                "check": f"provider CLI {name}",
                "ok": False,
                "detail": f"{exc}{remedy}",
            })
        else:
            checks.append(_probe_check(name, executable, cli))
    return checks


def _probe_check(
        name: str, executable: str, cli: ProviderCli,
) -> dict[str, object]:
    """Run the command the provider says proves its CLI answers.

    A pinned executable is only a file. The provider names the arguments
    that make it report itself, including a nested subcommand, so doctor
    learns that the CLI is broken here rather than during a run.
    """
    argv = [executable, *cli.probe_argv]
    printable = " ".join(argv)
    try:
        probe = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "check": f"provider CLI {name}",
            "ok": False,
            "detail": f"`{printable}` did not answer: {exc}",
        }
    if probe.returncode != 0:
        return {
            "check": f"provider CLI {name}",
            "ok": False,
            "detail": f"`{printable}` exited {probe.returncode}",
        }
    error = cli.version_error(probe.stdout)
    if error:
        return {"check": f"provider CLI {name}", "ok": False, "detail": error}
    return {
        "check": f"provider CLI {name}",
        "ok": True,
        "detail": f"launchable executable: {executable}; probe: {printable}",
    }


def _quick() -> dict[str, object]:
    beacon = paths.health_beacon_path()
    payload = _health_payload(beacon)
    if payload is not None:
        return _quick_payload(payload, "cached")
    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            internal.main(["maintain", "--quiet", "--skip-updates"])
    except (OSError, RuntimeError, ValueError):
        return _quick_result(
            False,
            "automatic maintenance could not refresh health",
            "refresh-failed",
            category="maintenance_failed",
            remedy="agents-live doctor",
        )
    payload = _health_payload(beacon)
    if payload is not None:
        return _quick_payload(payload, "refreshed")
    return _quick_result(
        False,
        "automatic maintenance wrote no fresh valid health record",
        "refresh-failed",
        category="health_record_missing",
        remedy="agents-live doctor",
    )


def _quick_payload(payload: dict, source: str) -> dict[str, object]:
    verdict = agent_view.health_verdict(payload)
    if verdict.healthy:
        return _quick_result(True, "fresh", source)
    return _quick_result(
        False,
        verdict.detail,
        source,
        category=verdict.category,
        remedy=verdict.remedy,
    )


def _agent_failure_checks(payload: dict) -> list[dict[str, object]]:
    raw = payload.get("agent_failures")
    if not isinstance(raw, list):
        return []
    checks = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        identifier = item.get("agent")
        count = item.get("consecutive_failures")
        if not isinstance(identifier, str) or not isinstance(count, int):
            continue
        checks.append({
            "check": f"agent health {identifier}",
            "ok": False,
            "detail": f"{identifier} has {count} consecutive failures",
            "remedy": f"agents-live logs --agent {identifier} --errors",
        })
    return checks


def _fresh(beacon: Path) -> bool:
    try:
        return time.time() - beacon.stat().st_mtime <= HEALTH_STALE_SECONDS
    except OSError:
        return False


def _health_payload(beacon: Path) -> dict | None:
    if not _fresh(beacon):
        return None
    try:
        payload = json.loads(beacon.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _quick_result(
    ok: bool,
    detail: str,
    source: str,
    *,
    category: str | None = None,
    remedy: str | None = None,
) -> dict[str, object]:
    check: dict[str, object] = {
        "check": "automatic maintenance",
        "ok": ok,
        "detail": detail,
        "source": source,
    }
    if category is not None:
        check["category"] = category
    if remedy is not None:
        check["remedy"] = remedy
    return check


def _finish(checks: list[dict[str, object]], *, json_mode: bool = False) -> int:
    ok = all(item["ok"] or item.get("advisory") for item in checks)
    if json_mode or os.environ.get("AGENTS_LIVE_JSON") == "1":
        print(json.dumps({"ok": ok, "checks": checks}))
    else:
        for item in checks:
            level = "ok" if item["ok"] else "WARNING" if item.get("advisory") else "ERROR"
            print(f"{level}: {item['check']}: {item['detail']}")
        if update_check.interactive():
            print(f"\n{update_check.status_text()}")
    return 0 if ok else 1


def _damaged_records(root) -> int:
    """Undecodable lines in this repository's event logs.

    A dropped line looks exactly like one that was never written, so the
    loss has to be counted somewhere an operator reads (#290).
    """
    from ... import obs, paths  # noqa: PLC0415 - keeps import cost off --help
    try:
        return obs.query.damaged(obs.files(paths.repo_state_dir(root) / "logs"))
    except (OSError, ValueError):
        return 0


def _git_index_check(root: Path, name: str) -> dict[str, object] | None:
    """Report unresolved index entries without exposing repository paths."""
    try:
        probe = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--unmerged", "-z"],
            capture_output=True, timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {
            "check": f"git index {name}", "ok": False,
            "detail": f"could not inspect the Git index: {exc}",
        }
    if result.returncode != 0:
        detail = (
            result.stderr.decode(errors="replace").strip()
            or f"git exited {result.returncode}"
        )
        return {
            "check": f"git index {name}", "ok": False,
            "detail": f"could not inspect the Git index: {detail}",
        }
    conflicted_paths = {
        record.split(b"\t", 1)[1]
        for record in result.stdout.split(b"\0")
        if b"\t" in record
    }
    count = len(conflicted_paths)
    return {
        "check": f"git index {name}",
        "ok": count == 0,
        "detail": (
            "clean" if count == 0 else
            f"{count} unmerged path(s); resolve the Git index before "
            "running automated agents"
        ),
    }


def _host_check(health: runtime.Health) -> dict[str, object]:
    return {
        "check": "host runtime",
        "ok": health.healthy,
        "detail": "; ".join(health.detail) or health.liveness,
    }


def _installation_check() -> dict[str, object]:
    """Report which channel owns this installation (#369).

    An operator should be able to see who may replace the runtime
    without reading a design document, and should see it before two
    channels can race to do it. Only two conditions fail: a generation
    pointer that exists and does not answer, and a host where a
    generation layout and another channel's installation both claim the
    name. Everything else - and today that is every real installation,
    since nothing writes a generation layout yet - is reported and
    passes.
    """
    try:
        installation = deploy.ownership.describe()
    except OSError as exc:
        return {
            "check": "installation", "ok": False,
            "detail": f"installation model could not be inspected: {exc}",
        }
    damaged = installation.pointer_state == deploy.pointer.INVALID
    detail = installation.summary()
    generation_damaged = False
    if installation.self_managed and not damaged and not installation.contested:
        missing_commands = [
            path.name for path in (
                deploy.layout.command_path(name, installation.root)
                for name in ("agents-live", "al"))
            if not path.is_file()
        ]
        try:
            if installation.active_generation is None:
                raise deploy.generation.GenerationError(
                    "no active generation is recorded")
            deploy.generation.load(
                installation.active_generation, root=installation.root)
            if (deploy.layout.current_path(installation.root).resolve()
                    != deploy.layout.generation_dir(
                        installation.active_generation, installation.root).resolve()):
                raise deploy.generation.GenerationError(
                    "current does not select the recorded active generation")
        except (OSError, ValueError, deploy.generation.GenerationError) as exc:
            generation_damaged = True
            detail = f"{detail}; active generation is damaged: {exc}"
        if missing_commands:
            generation_damaged = True
            detail = (
                f"{detail}; missing stable command(s): "
                f"{', '.join(missing_commands)}")
        elif not generation_damaged:
            detail = f"{detail}; current selection and generation record are valid"
    return {
        "check": "installation",
        "ok": not (damaged or generation_damaged or installation.contested),
        "detail": detail,
    }


def _ownership_check(root: Path, name: str) -> dict[str, object]:
    try:
        if ownership.local_only(root):
            return {
                "check": f"ownership {name}", "ok": True,
                "detail": "local-only (cross-machine assignment not enabled)",
            }
        ownership.validate_registry(root, rate_limit_secs=10**9)
    except (ownership.OwnershipUnavailableError, ValueError) as exc:
        return {
            "check": f"ownership {name}", "ok": False,
            "detail": f"registry declared but unavailable: {exc}",
        }
    return {
        "check": f"ownership {name}", "ok": True,
        "detail": "registry enabled",
    }


if __name__ == "__main__":
    raise SystemExit(main())
