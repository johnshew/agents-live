"""Single-flight, idle-only component maintenance with cached diagnostics."""
from __future__ import annotations

import json
import importlib.metadata
import math
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

from .. import __version__, deploy, paths, plugins, runtime
from ..agent import providers
from ..agent.values import ProviderCli, ProviderUpdate
from ..dispatch import _LOCK_MAX_AGE_SECONDS
from ..obs import admin
from ..state import registry, user_config
from ..runtime import handoff
from ..runtime.hosts import system
from ..runtime.hosts.processes import pid_exists

CHECK_INTERVAL = 6 * 60 * 60
FAILURE_INTERVAL = 6 * 60 * 60
COMMAND_TIMEOUT = 300
_VERSION = re.compile(
    r"(?<![\w.])(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|-[\w.-]+)?"
    r"(?:\+[\w.-]+)?)(?!\w|\.+\w)")
_STABLE_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-(\d+))?(?:\+[\w.-]+)?")


class Busy(RuntimeError):
    """Run admission or active work prevents component replacement."""


class CacheCorrupt(ValueError):
    """A cache cannot be trusted; only its locked writer may quarantine it."""


@dataclass
class ComponentState:
    policy: str = "check"
    installed: str | None = None
    available: str | None = None
    checked_at: float | None = None
    attempted_at: float | None = None
    result: str = "never"
    error: str | None = None
    failed_version: str | None = None


def state_path() -> Path:
    return paths.state_home() / "component-updates.json"


def cached() -> dict[str, ComponentState]:
    """Read an atomic snapshot, never contact a registry or run a command."""
    try:
        document = json.loads(state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise CacheCorrupt(f"component update state corrupt: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"component update state unreadable: {exc}") from exc
    if not isinstance(document, dict) or document.get("format") != 1:
        raise CacheCorrupt("invalid component update state format")
    components = document.get("components")
    if not isinstance(components, dict):
        raise CacheCorrupt("invalid component update records")
    result = {}
    allowed = {field.name for field in fields(ComponentState)}
    for name, value in components.items():
        if not isinstance(value, dict) or value.keys() - allowed:
            raise CacheCorrupt(f"invalid component update record: {name}")
        for key, item in value.items():
            valid = (item is None or (
                type(item) in (int, float) and math.isfinite(item) and item >= 0
                if key in {"checked_at", "attempted_at"} else isinstance(item, str)))
            if not valid:
                raise CacheCorrupt(f"invalid component update field: {name}.{key}")
        result[name] = ComponentState(**value)
    return result


def snapshot() -> dict:
    return {name: asdict(value) for name, value in cached().items()}


def describe(name: str, record: dict) -> str:
    checked = record["checked_at"]
    checked_text = (datetime.fromtimestamp(checked).astimezone().isoformat(timespec="seconds")
                    if checked is not None else "never")
    detail = (
        f"{name}: {record['result']}; last check={checked_text}; "
        f"installed={record['installed'] or 'unknown'}; "
        f"available={record['available'] or 'unknown'}")
    if record["error"]:
        detail += f"; last failure: {record['error']}"
    return detail


def _save(records: dict[str, ComponentState]) -> None:
    # The caller owns component-updates.lock through the entire transaction.
    paths.atomic_write_text(state_path(), json.dumps({
        "format": 1, "components": {name: asdict(value) for name, value in records.items()},
    }, sort_keys=True) + "\n", mode=0o600)


def require_idle() -> None:
    """Called under handoff.gate(), the same gate dispatch uses for run locks."""
    # Include abandoned/unregistered repositories so removing a registration
    # cannot make its still-running agent invisible to maintenance.
    roots = [paths.repo_state_dir(Path(value))
             for value in registry.load()["repos"].values()]
    try:
        roots.extend((paths.state_home() / "repos").iterdir())
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Busy(f"cannot inspect repository run state: {exc}") from exc
    for root in set(roots):
        try:
            locks = list((root / "locks").iterdir())
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise Busy(f"cannot inspect repository run locks: {exc}") from exc
        for lock in locks:
            if lock.suffix != ".lock":
                continue
            try:
                owner = json.loads(lock.read_text(encoding="ascii"))
                pid = owner["pid"]
                if type(pid) is not int or pid <= 0:
                    raise ValueError("invalid run owner")
            except FileNotFoundError:
                continue
            except (ValueError, KeyError, TypeError) as exc:
                try:
                    old = time.time() - lock.stat().st_mtime > _LOCK_MAX_AGE_SECONDS
                except FileNotFoundError:
                    continue
                except OSError as stat_error:
                    raise Busy(f"cannot inspect active run lock {lock.name}: {stat_error}") from stat_error
                if old:
                    admin.record("component_update_lock_stale", status="warning",
                                 message=f"ignoring unparseable run lock older than 24 hours: {lock.name}")
                    continue
                raise Busy(f"cannot verify active run lock {lock.name}: {exc}") from exc
            except OSError as exc:
                raise Busy(f"cannot verify active run lock {lock.name}: {exc}") from exc
            if pid_exists(pid):
                raise Busy("a managed agent run is active")
    if runtime.current().supervisor.owned(role="provider-child"):
        raise Busy("a managed provider child is active")


def run_command(argv: tuple[str, ...]) -> str:
    executable = shutil.which(argv[0])
    if executable is None:
        raise FileNotFoundError(f"update command not found: {argv[0]}")
    with tempfile.TemporaryDirectory(prefix="agents-live-update-") as cwd:
        completed = subprocess.run(
            [executable, *argv[1:]], capture_output=True, text=True, cwd=cwd,
            encoding="utf-8", errors="replace", timeout=COMMAND_TIMEOUT, check=False,
        )
    if completed.returncode:
        raise RuntimeError(
            f"{argv[0]} exited {completed.returncode}: "
            f"{(completed.stderr or completed.stdout).strip()}")
    return completed.stdout.strip()


def version(output: str) -> str:
    matches = _VERSION.findall(output.strip().strip('"'))
    if len(matches) != 1:
        raise ValueError("version response must identify exactly one release")
    return matches[0].rstrip(".")


def _stable_order(value: str) -> tuple[int, int, int, int] | None:
    match = _STABLE_VERSION.fullmatch(value)
    if match is None:
        return None
    major, minor, patch, revision = match.groups()
    return int(major), int(minor), int(patch), int(revision) if revision else -1


def _newer(target: tuple[int, int, int, int], installed: str) -> bool:
    source = _stable_order(installed)
    if source is None:
        current = re.fullmatch(r"(\d+)\.(\d+)\.(\d+).+", installed)
        if current is None:
            raise ValueError("installed version is not recognizable")
        major, minor, patch = current.groups()
        # A prerelease sorts below its stable release but above older releases.
        source = int(major), int(minor), int(patch), -2
    return target > source


def _runtime_latest() -> str:
    return deploy.release_artifact.resolve().version


def _upgrade_runtime(target: str) -> None:
    from .commands import install_generation, upgrade
    installation = deploy.ownership.describe()
    if not installation.self_managed or installation.contested:
        raise RuntimeError(
            "automatic updates require an uncontested self-managed installation; "
            "use the official bootstrap to install one")
    roots = [Path(value) for value in registry.load()["repos"].values()]
    global_root = paths.global_root()
    if paths.config_source(global_root) is not None and global_root not in roots:
        roots.append(global_root)
    errors = upgrade._compatibility_errors(roots, [], source=None)
    if errors:
        raise RuntimeError("; ".join(errors))
    try:
        requirements = tuple(sorted({
            f"{name}=={importlib.metadata.version(name)}"
            for plugin in plugins.union(roots).values()
            for name in plugins.requirements(plugin.entry_file)
            if re.sub(r"[-_.]+", "-", name).lower() != "agents-live"
        }))
    except importlib.metadata.PackageNotFoundError as exc:
        raise RuntimeError(f"installed plugin dependency is missing: {exc}") from exc
    artifact = deploy.release_artifact.resolve(target)
    provenance = deploy.generation.Provenance(
        "github-release", artifact.name, artifact.sha256)
    try:
        built = deploy.generation.load(target)
    except deploy.generation.GenerationError:
        with deploy.release_artifact.verified_download(artifact) as wheel:
            built = install_generation.install(
                target, source=wheel, provenance=provenance,
                plugin_requirements=requirements)
    else:
        if built.provenance != provenance:
            raise RuntimeError("installed generation has different release provenance")
    install_generation.validate(built)
    probe = (
        "import sys; from pathlib import Path; from agents_live import plugins; "
        "errors=plugins.compatibility_errors([Path(p) for p in sys.argv[1:]], "
        f"runtime_requirement='agents-live=={target}'); "
        "print('\\n'.join(errors)); sys.exit(bool(errors))")
    run_command((str(install_generation._interpreter(built.path)),
                 "-I", "-c", probe, *(str(root) for root in roots)))
    install_generation.activate_generation(built, idle_only=True)


def _upgrade_provider(cli: ProviderCli, descriptor: ProviderUpdate, target: str,
                      runner: Callable[[tuple[str, ...]], str]) -> None:
    if not descriptor.upgrade_argv:
        raise RuntimeError("provider declares checks only; update this CLI manually")
    if descriptor.npm_package:
        package_root = Path(runner(("npm", "root", "--global"))).resolve()
        resolved = shutil.which(cli.executable or "")
        if resolved is None:
            raise OSError("provider executable disappeared before update")
        executable = Path(resolved).resolve()
        # Unix npm launchers are symlinks into the package; Windows npm
        # launchers sit beside node_modules. Neither permits native binaries.
        owned = executable.is_relative_to(package_root / descriptor.npm_package)
        if system.id() == system.WINDOWS and executable.suffix.lower() in {".cmd", ".ps1"}:
            shim = executable.read_text(encoding="utf-8").replace("\\", "/")
            owned = (executable.parent == package_root.parent
                     and descriptor.npm_package in shim)
        if not owned:
            raise RuntimeError("CLI is not npm-owned; use its original installer to update")
    runner(tuple(argument.replace("{version}", target)
                 for argument in descriptor.upgrade_argv))
    actual = version(runner((cli.executable or "", *cli.probe_argv)))
    if actual != target:
        raise RuntimeError(f"provider health verification reports {actual}, expected {target}")


def maintain(*, apply: bool | None = None, force: bool = False,
             dry_run: bool = False, now: float | None = None,
             runner: Callable[[tuple[str, ...]], str] | None = None,
             latest_runtime: Callable[[], str] | None = None,
             upgrade_runtime: Callable[[str], None] | None = None) -> dict:
    """Check all declared components; only auto policies apply unattended.

    Explicit apply includes check policies, never off. Dry runs refresh the
    check cache when checks run, but install nothing.
    """
    try:
        with system.exclusive_lock(paths.state_home() / "component-updates.lock",
                                   kind="component-updates"):
            return _maintain(
                apply=apply, force=force, dry_run=dry_run,
                now=time.time() if now is None else now, runner=runner or run_command,
                latest_runtime=latest_runtime or _runtime_latest,
                upgrade_runtime=upgrade_runtime or _upgrade_runtime)
    except system.LockBusy:
        return {"ok": True, "status": "deferred", "reason": "another update is in progress"}


def _maintain(*, apply: bool | None, force: bool, dry_run: bool, now: float,
              runner: Callable[[tuple[str, ...]], str],
              latest_runtime: Callable[[], str],
              upgrade_runtime: Callable[[str], None]) -> dict:
    settings_warnings: list[str] = []
    settings = user_config.load_host_settings(warnings=settings_warnings).updates
    try:
        records = cached()
    except CacheCorrupt as exc:
        path = state_path()
        quarantine = path.with_name(f"{path.name}.{time.time_ns()}-{uuid.uuid4().hex}.corrupt")
        path.replace(quarantine)
        message = f"{exc}; quarantined as {quarantine.name}; rebuilding check cache"
        settings_warnings.append(message)
        admin.record("component_update_cache", status="warning", message=message)
        records = {}
    components: list[tuple[str, str, ProviderCli | None, ProviderUpdate | None]] = [
        ("agents-live", settings.agents_live, None, None)]
    for name in providers.names():
        cli = providers.get(name).cli
        descriptor = cli.update_descriptor(system.id())
        if cli.executable and descriptor is not None:
            components.append((cli.executable, settings.provider_mode(cli.executable),
                               cli, descriptor))
    results = {}
    for name, policy, cli, descriptor in components:
        record = records.setdefault(name, ComponentState())
        record.policy = policy
        if policy == "off":
            results[name] = "off"
            continue
        interval = FAILURE_INTERVAL if record.error or record.result == "updating" else CHECK_INTERVAL
        last = max(record.checked_at or 0, record.attempted_at or 0)
        check_due = force or not last or last > now or now - last >= interval
        if record.attempted_at is not None and record.attempted_at > now:
            # Retire the future attempt's influence after the immediate recovery check.
            record.attempted_at = now
        can_apply = apply is not False and (apply is True or policy == "auto")
        cached_pending = (
            record.available is not None and record.installed is not None
            and record.result in {"available", "deferred", "would-update"})
        if not check_due and not (cached_pending and can_apply and not record.error):
            results[name] = "cooldown"
            continue
        previous_error = record.error
        previous_failed_version = record.failed_version
        try:
            if check_due:
                record.installed = __version__ if cli is None else version(
                    runner((cli.executable or "", *cli.probe_argv)))
                if cli is None:
                    record.available = version(latest_runtime())
                elif descriptor is not None:
                    record.available = version(runner(descriptor.latest_argv))
                record.checked_at = now
            if record.available is None or record.installed is None:
                raise ValueError("component version metadata is incomplete")
            target = _stable_order(record.available)
            if target is None:
                if cli is None:
                    raise ValueError("latest runtime version must be stable")
                record.result = results[name] = "non-stable"
                record.error = None
                _save(records)
                continue
            pending = _newer(target, record.installed)
            record.result = "available" if pending else "current"
            if (pending and can_apply and apply is None and record.failed_version
                    and not _newer(target, record.failed_version)):
                record.result = "blocked"
            elif pending and can_apply:
                with handoff.gate(operation="component-update"):
                    require_idle()
                    if not dry_run:
                        record.attempted_at = now
                        record.result = "updating"
                        record.failed_version = record.available
                        _save(records)
                        if cli is not None and descriptor is not None:
                            _upgrade_provider(cli, descriptor, record.available, runner)
                if dry_run:
                    record.result = "would-update"
                else:
                    # Runtime activation takes the admission gate itself and
                    # rechecks idleness atomically before switching generations.
                    if cli is None:
                        upgrade_runtime(record.available)
                    record.installed = record.available
                    record.result = "updated"
                    record.error = None
                    record.failed_version = None
                    admin.record("component_update", component=name, status="ok",
                                 version=record.available)
            elif not pending:
                record.error = None
            results[name] = record.result
        except (Busy, system.LockBusy) as exc:
            record.result = "deferred"
            record.error = previous_error
            record.failed_version = previous_failed_version
            # Retry a busy update on the next tick, without querying again.
            results[name] = "deferred"
            results[f"{name}:reason"] = str(exc)
        except FileNotFoundError as exc:
            record.checked_at = now
            if cli is not None and record.installed is None:
                record.result = "not-installed"
                record.error = None
                results[name] = record.result
            else:
                record.result = "failed"
                record.error = str(exc)
                results[name] = "failed"
                admin.record("component_update", component=name, status="error",
                             message=str(exc))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            record.checked_at = now
            record.result = "failed"
            record.error = str(exc)
            results[name] = "failed"
            admin.record("component_update", component=name, status="error",
                         message=str(exc))
        _save(records)
    _save(records)
    return {
        "ok": not any(value == "failed" for value in results.values()),
        "status": "deferred" if "deferred" in results.values() else "completed",
        "results": results, "components": {name: asdict(value) for name, value in records.items()},
        "warnings": settings_warnings,
    }
