#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML", "mcp[cli]", "jsonschema", "tomlkit>=0.13,<1"]
# ///
# The dependency list is the UNION of every in-process subcommand's PEP 723
# set (run.py needs mcp[cli] for pipeline mode; smoketest.py needs mcp +
# jsonschema) because in-process modules and their sys.executable children
# run in THIS env. This mirrors the packaged world, where these become the
# package's core dependencies. logs/dashboard stay out: they delegate via
# `uv run --script` to keep DuckDB/UI deps on-demand (decision 6.4).
"""Agents Live command dispatcher.

One dispatcher over the existing modules; the logic stays in them. Every
lifecycle operation is a subcommand:

    cli.py run <name> [...]          execute an agent once (run.py)
    cli.py start <name>|--all [...]  converge schedules and watchers
    cli.py stop <name>               deactivate, keep config
    cli.py status [...]              list agents and state (status.py)
    cli.py smoketest [...]           end-to-end validation (smoketest.py)
    cli.py doctor [...]              environment/install checks
    cli.py logs [timeline] [...]     query logs (qlog.py / timeline.py)
    cli.py dashboard [...]           interactive control panel (dashboard.py)

Global flag: ``--repo <path-or-alias>`` (before the subcommand) pins the
project root. Without it, resolution follows paths.py.

``run``/``start``/``stop`` accept the agent name positionally
(``cli.py run foo`` == ``cli.py run --name foo``).

``logs`` and ``dashboard`` delegate via ``uv run --script`` so their
heavier dependencies (DuckDB, UI) stay on-demand (decision §6.4); the
other subcommands dispatch in-process to the module's ``main()``.
"""
from __future__ import annotations

import os
import contextlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

from .. import state
from ..runtime import artifacts
from ..runtime.hosts import system
from . import identity, update_check
from .spec import (
    COMMAND_BY_NAME,
    Cmd,
    all_command_help,
    command_help,
    render_usage,
    unknown_flag,
    validation_error,
)

try:
    from importlib.metadata import version
    __version__ = version("agents-live")
except Exception:
    __version__ = "0"

JSON_ENV_VAR = "AGENTS_LIVE_JSON"

# First-use adoption (§3.2 amendment, 2026-07-15): `run` and `start`
DOCS_URL = "https://github.com/johnshew/agents-live"
INIT_REPO_ENV_VAR = "AGENTS_LIVE_INIT_REPO"


def _usage() -> str:
    return render_usage(__version__, DOCS_URL)


def _help_target(command: Cmd, invoked_as: str,
                 argv: list[str]) -> tuple[Cmd, str]:
    """Resolve a declared child command for spec-generated help."""
    if argv:
        child = next(
            (item for item in command.subcommands if item.name == argv[0]),
            None,
        )
        if child is not None:
            return child, f"{invoked_as} {child.name}"
    return command, invoked_as


def _apply_name_sugar(name_sugar: bool, rest: list[str]) -> list[str]:
    if name_sugar and rest and not rest[0].startswith("-"):
        return ["--name", rest[0], *rest[1:]]
    return rest


def _consume_project_argument(command: Cmd, argv: list[str]) -> tuple[str | None, list[str]]:
    project = next(
        (argument for argument in command.args
         if argument.kind == "positional" and "project" in argument.flags),
        None,
    )
    if project is None or (
        argv and any(child.name == argv[0] for child in command.subcommands)
    ):
        return None, argv
    value_options = {
        flag for argument in command.args if argument.kind == "value"
        for flag in argument.flags if flag.startswith("-")
    }
    skip_value = False
    for index, token in enumerate(argv):
        if skip_value:
            skip_value = False
            continue
        option = token.split("=", 1)[0]
        if option in value_options and "=" not in token:
            skip_value = True
            continue
        if token.startswith("-"):
            continue
        return token, [*argv[:index], *argv[index + 1:]]
    return None, argv


def _load_declared_plugins() -> tuple[str, ...]:
    """Attach every registered repository's declared plugins to the seams.

    After argument validation and before dispatch, so a broken plugin
    cannot take down `--help` or a usage error. Ordinary failures are
    reported by `doctor` or provider selection. Conflicting declarations
    must refuse execution rather than use whichever provider loaded first.
    """
    from .. import plugins
    from ..state import registry as repos

    roots = []
    selected = os.environ.get(state.ENV_VAR, "").strip()
    if selected:
        roots.append(Path(selected))
    try:
        roots.extend(
            Path(value) for _alias, value, error in repos.entries() if not error)
    except (OSError, ValueError):
        # An unreadable registry is the registry check's problem to
        # report; it must not stop the command that would report it.
        pass
    return tuple(
        f"plugin {item.plugin.name!r}: {item.detail}"
        for item in plugins.load(list(dict.fromkeys(roots)))
        if item.conflict)


def _finish(code: int, command: Cmd | None, rest: list[str],
            *, json_mode: bool) -> int:
    if (
        (command is None or command.update_notice)
        and not json_mode
        and "--quiet" not in rest
        and update_check.interactive()
    ):
        notice = update_check.consume_notice(__version__)
        update_check.launch_if_stale()
        if notice:
            print(f"\n{notice}", file=sys.stderr)
    return code


def _emit_failure(code: str, operation: str, detail: str,
                  *, json_mode: bool) -> None:
    message = detail.strip() or "command failed"
    if json_mode:
        print(json.dumps({"error": {
            "code": code,
            "capability": "command",
            "operation": operation,
            "detail": message,
        }}))
    else:
        print(f"error [{code}] {operation}: {message}", file=sys.stderr)


def _captured_result(code: int, cmd: str, stdout: str, stderr: str,
                     shape: str = "object") -> int:
    """Emit one JSON value for a captured JSON-capable command."""
    text = stdout.strip()
    lines = []
    for line in text.splitlines():
        try:
            lines.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if shape == "records" and code == 0:
        # One record per stdout line; the envelope always carries a
        # ``records`` list so consumers see one shape for 0, 1, or N
        # rows. Failures use the shared error handling below.
        print(json.dumps({"ok": True, "operation": cmd, "records": lines}))
        return code
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = lines[-1] if lines else None
        if code != 0:
            parsed = next(
                (item for item in reversed(lines)
                 if isinstance(item, dict) and "error" in item),
                parsed,
            )
    if code != 0:
        # A structured payload (an error envelope, or a result document
        # like doctor's {ok: false, checks: [...]}) passes through
        # untouched; only unstructured output becomes an envelope.
        if isinstance(parsed, dict):
            print(json.dumps(parsed))
        else:
            _emit_failure(
                "operation_failed", cmd, stderr.strip() or text,
                json_mode=True,
            )
    elif parsed is not None:
        print(json.dumps(parsed))
    else:
        payload = {"ok": True, "operation": cmd}
        if text:
            payload["detail"] = text
        print(json.dumps(payload))
    return code


def main(argv: list[str] | None = None) -> int:
    # Reconfiguring only this process leaves the subprocess-dispatched
    # subcommands (logs, timeline, dashboard) on the console code page,
    # so a single emoji in a log line takes them down. `use_utf8_io`
    # also exports PYTHONUTF8 and switches the console itself (#241).
    system.use_utf8_io()
    args = list(sys.argv[1:] if argv is None else argv)
    selected_repo: Path | None = None
    metadata: artifacts.InvocationMetadata | None = None
    option_boundary = args.index("--") if "--" in args else len(args)

    metadata_indexes = [
        index for index, token in enumerate(args[:option_boundary])
        if token == "--metadata"
    ]
    if len(metadata_indexes) > 1:
        _emit_failure(
            "usage_error", "--metadata", "--metadata may be specified only once",
            json_mode="--json" in args)
        return 2
    if metadata_indexes:
        index = metadata_indexes[0]
        if index + 1 >= len(args):
            _emit_failure(
                "usage_error", "--metadata", "--metadata requires a value",
                json_mode="--json" in args)
            return 2
        metadata = artifacts.decode(args[index + 1])
        if metadata is None:
            _emit_failure(
                "usage_error", "--metadata", "--metadata is invalid",
                json_mode="--json" in args)
            return 2
        del args[index:index + 2]

    repo_indexes = [
        index for index, token in enumerate(args[:option_boundary])
        if token == "--repo"
    ]
    if len(repo_indexes) > 1:
        _emit_failure(
            "usage_error", "--repo", "--repo may be specified only once",
            json_mode="--json" in args)
        return 2
    if repo_indexes:
        index = repo_indexes[0]
        if index + 1 >= len(args):
            _emit_failure(
                "usage_error", "--repo", "--repo requires a path or alias",
                json_mode="--json" in args)
            return 2
        if index != 0:
            selection = args[index:index + 2]
            del args[index:index + 2]
            args[0:0] = selection

    # Global flags, accepted in any order before the subcommand.
    json_mode = False
    while args:
        if args[0] == "--version":
            # __version__ is the same source every other consumer reads
            # (update checks, doctor), so the numbers can never disagree.
            print(identity.label(__version__))
            return 0
        if args[0] == "--json":
            json_mode = True
            # Layer 2 (§3.6): carry json mode into in-process subcommands
            # and their children so typed errors downstream of the
            # preflight are serialized as envelopes too.
            os.environ[JSON_ENV_VAR] = "1"
            args = args[1:]
            continue
        if args[0] == "--repo":
            if len(args) < 2:
                _emit_failure(
                    "usage_error", "--repo", "--repo requires a path or alias",
                    json_mode=json_mode)
                return 2
            try:
                root = state.resolve_root(args[1])
            except ValueError as exc:
                _emit_failure(
                    "no_project_root", "--repo", str(exc), json_mode=json_mode)
                return 2
            # Env var carries the choice into in-process resolution and any
            # child processes (watchers, handlers, subprocess subcommands).
            os.environ[state.ENV_VAR] = str(root)
            selected_repo = root
            state.clear_root_cache()
            args = args[2:]
            continue
        break

    if args and args[0] == "init" and selected_repo is not None:
        os.environ[INIT_REPO_ENV_VAR] = str(selected_repo)

    if not args or args[0] in ("-h", "--help"):
        print(_usage())
        return _finish(0, None, [], json_mode=json_mode)

    if args[0] == "help":
        if len(args) == 1:
            print(_usage())
            return _finish(0, None, [], json_mode=json_mode)
        if args[1] == "--all":
            print(all_command_help(__version__, DOCS_URL), end="")
            return _finish(0, None, args[2:], json_mode=json_mode)
        command = COMMAND_BY_NAME.get(args[1])
        if command is None:
            _emit_failure(
                "unknown_command", args[1],
                f"unknown command '{args[1]}'", json_mode=json_mode)
            return 2
        target, invoked_as = _help_target(command, args[1], args[2:])
        print(command_help(target, invoked_as), end="")
        return _finish(0, target, args[2:], json_mode=json_mode)

    cmd, rest = args[0], args[1:]
    command = COMMAND_BY_NAME.get(cmd)
    if command is None:
        _emit_failure(
            "unknown_command", cmd, f"unknown command '{cmd}'",
            json_mode=json_mode)
        return 2
    metadata_route = (
        "run" if cmd == "run" else
        f"internal {rest[0]}" if cmd == "internal" and rest else
        ""
    )
    supported_metadata_routes = {
        "run", "internal watch-loop", "internal watch-supervise", "internal maintain",
    }
    if metadata is not None and metadata_route not in supported_metadata_routes:
        _emit_failure(
            "usage_error", "--metadata",
            f"--metadata is not valid for {metadata_route or cmd}",
            json_mode=json_mode)
        return 2
    if metadata_route == "run" and metadata is not None \
            and metadata.origin not in {"clock", "boot"}:
        _emit_failure(
            "usage_error", "--metadata",
            "automated run metadata requires a clock or boot origin",
            json_mode=json_mode)
        return 2
    if metadata_route in {"internal watch-loop", "internal watch-supervise", "internal maintain"} \
            and metadata is not None and metadata.origin is not None:
        _emit_failure(
            "usage_error", "--metadata",
            f"{metadata_route} metadata must not include an origin",
            json_mode=json_mode)
        return 2
    if "--json" in rest:
        json_mode = True
        os.environ[JSON_ENV_VAR] = "1"
        rest = [argument for argument in rest if argument != "--json"]
    quick_doctor = command.name == "doctor" and "--quick" in rest
    if quick_doctor:
        json_mode = True
        os.environ[JSON_ENV_VAR] = "1"
    if any(arg in ("-h", "--help", "help") for arg in rest):
        target, invoked_as = _help_target(command, cmd, rest)
        print(command_help(target, invoked_as), end="")
        return _finish(0, target, rest, json_mode=json_mode)
    project, rest = _consume_project_argument(command, rest)
    if project is not None:
        try:
            root = state.resolve_root(project)
        except ValueError as exc:
            _emit_failure(
                "no_project_root", cmd, str(exc), json_mode=json_mode)
            return 2
        os.environ[state.ENV_VAR] = str(root)
        selected_repo = root
        state.clear_root_cache()
    # Commands without envelope support (command.json False) still accept
    # --json: the env var carries envelope mode to any typed errors, and
    # the command's own output passes through uncaptured.
    capture = json_mode and command.json
    unknown = unknown_flag(command, rest)
    if unknown is not None:
        _emit_failure(
            "usage_error", cmd, f"unrecognized argument: {unknown}",
            json_mode=json_mode)
        return 2
    all_repos = "--all-repos" in rest
    if all_repos and not command.all_repos:
        _emit_failure(
            "usage_error", cmd,
            f"{cmd} does not support --all-repos; select one repository",
            json_mode=json_mode)
        return 2
    invalid = validation_error(command, rest)
    if invalid is not None:
        _emit_failure("usage_error", cmd, invalid, json_mode=json_mode)
        return 2

    # Resolve the project root ONCE before dispatch so a missing root is a
    # structured CLI error, never a traceback from an imported or
    # delegated module. A named subcommand answers for itself: a
    # host-scoped one can sit under a project-scoped parent, as
    # `dashboard list` does under `dashboard` (#198). Every other pair in
    # the spec declares the same kind as its parent, so consulting the
    # child leaves them as they were.
    active_root = command.root
    if quick_doctor:
        active_root = "none"
    if command.subcommands and rest:
        child = next(
            (item for item in command.subcommands if item.name == rest[0]),
            None,
        )
        if child is not None:
            active_root = child.root
    if active_root != "none" and not all_repos:
        try:
            state.resolve_root(
                allow_sole_registered=active_root == "registry")
        except ValueError as exc:
            allow_markerless_invocation = (
                active_root == "markerless"
                and not os.environ.get(state.ENV_VAR, "").strip()
            )
            if not allow_markerless_invocation:
                _emit_failure(
                    "no_project_root", cmd, str(exc), json_mode=json_mode)
                return 2

    rest = _apply_name_sugar(command.name_sugar, rest)

    if command.name in {"start", "stop"} and any(
            flag in rest for flag in ("--dry-run", "-n")):
        from .. import agent
        from ..state import registry
        from . import resolve
        try:
            target = state.resolve_root()
            if "--all" not in rest and not resolve.repository_pinned():
                name = next((token.split("=", 1)[1] for token in rest
                             if token.startswith("--name=")), None)
                if name is None and "--name" in rest:
                    name = rest[rest.index("--name") + 1]
                if name is not None:
                    if command.name == "stop":
                        from .commands.stop import _select
                        target, _ = _select(name, target)
                    else:
                        target = resolve.resolve(name, root=target, action="start").root
            registry.require_registered(target)
        except ValueError as exc:
            _emit_failure("repository_not_registered", cmd, str(exc),
                          json_mode=json_mode)
            return 1
        except (agent.DefinitionError, state.StartedStateUnavailable) as exc:
            _emit_failure("agent_invalid", cmd, str(exc), json_mode=json_mode)
            return 1

    plugin_conflicts = () if command.name == "config" else _load_declared_plugins()
    if plugin_conflicts and command.name not in {
            "doctor", "repos", "upgrade", "init", "config"}:
        _emit_failure(
            "plugin_conflict", cmd, "; ".join(plugin_conflicts),
            json_mode=json_mode)
        return 1

    if command.dispatch == "subprocess":
        active = command
        script = command.module
        if rest:
            subcommand = next(
                (sub for sub in command.subcommands if sub.name == rest[0]),
                None,
            )
            if subcommand is not None:
                # The action token survives when the target script serves
                # more than one command, because then it is the only
                # thing that says which action was asked for. `logs
                # timeline` has a script to itself and does not need it;
                # `dashboard list` and `dashboard stop` share one and do.
                serving = [item for item in (command, *command.subcommands)
                           if item.module == subcommand.module]
                active, script = subcommand, subcommand.module
                if len(serving) == 1:
                    rest = rest[1:]
        if capture and active.json_args:
            lead = active.json_args[0]
            required = active.json_args[1] if len(active.json_args) > 1 else None
            explicit = None
            for index, token in enumerate(rest):
                if token == lead:
                    explicit = rest[index + 1] if index + 1 < len(rest) else ""
                elif token.startswith(f"{lead}="):
                    explicit = token.split("=", 1)[1]
            if explicit is None:
                rest.extend(active.json_args)
            elif required is not None and explicit != required:
                # The envelope parses stdout as JSON lines; any other
                # format silently yields an empty-but-ok result.
                _emit_failure(
                    "usage_error", cmd,
                    f"--json requires {lead} {required} (got {explicit!r})",
                    json_mode=json_mode)
                return 2
        uv = shutil.which("uv") or "uv"
        # A delegated script runs in its own uv environment and cannot
        # rediscover the CLI that launched it, so hand it down (#288).
        # This is what keeps an editable source run acting on the source.
        child_env = os.environ.copy()
        child_env[state.CLI_ENV_VAR] = json.dumps(state.cli_base())
        try:
            completed = subprocess.run(
                [uv, "run", "--script", str(SCRIPT_DIR / script), *rest],
                check=False,
                env=child_env,
                **({"capture_output": True, "text": True,
                    "encoding": "utf-8", "errors": "replace"}
                   if capture else {}),
            )
        except KeyboardInterrupt:
            # Ctrl-C reaches the child (same process group) which handles
            # its own shutdown; the waiting parent reports the
            # conventional interrupt status instead of a traceback.
            return 130
        code = completed.returncode
        if code < 0:
            code = 128 - code  # signal death -> conventional 128+signum
        if capture:
            return _captured_result(
                code, cmd, completed.stdout, completed.stderr,
                shape=active.json_shape)
        return _finish(code, command, rest, json_mode=json_mode)

    import importlib
    # Package-aware dispatch (Phase 4): as loose scripts the modules are
    # top-level; installed as a package they are agents_live.<name>.
    active = command
    if rest:
        child = next(
            (item for item in command.subcommands if item.name == rest[0]),
            None,
        )
        if child is not None:
            active = child
            if child.module != command.module:
                rest = rest[1:]
    module_name = active.module
    if __package__:
        module_name = f"{__package__.rsplit('.', 1)[0]}.{module_name}"
    module = importlib.import_module(module_name)
    # Boot observation must relaunch its exact entry point, not another PATH command.
    sys.argv = [
        sys.argv[0] if metadata_route == "internal watch-supervise" else f"agents-live {cmd}",
        *rest,
    ]
    try:
        if capture:
            stdout = io.StringIO()
            stderr = io.StringIO()
            try:
                with (
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = (
                        module.main(metadata=metadata)
                        if metadata_route in supported_metadata_routes
                        else module.main()
                    )
            except SystemExit as exc:
                # A subcommand's own argparse exits inside the redirect;
                # surface its captured message as an envelope instead of
                # exiting with empty stdout and stderr.
                code = exc.code if isinstance(exc.code, int) else (
                    1 if exc.code else 0)
                if code != 0:
                    _emit_failure(
                        "usage_error", cmd,
                        stderr.getvalue().strip() or stdout.getvalue().strip(),
                        json_mode=True)
                    return code
            return _captured_result(
                code, cmd, stdout.getvalue(), stderr.getvalue(),
                shape=command.json_shape)
        code = (
            module.main(metadata=metadata)
            if metadata_route in supported_metadata_routes
            else module.main()
        )
        return _finish(code, command, rest, json_mode=json_mode)
    except Exception as exc:
        # Layer-2 safety net: a typed error that escapes a subcommand's
        # own handling still leaves as the envelope, never a traceback.
        # Untyped exceptions are programming bugs; re-raise so the crash
        # site stays diagnosable.
        if getattr(exc, "category", None) is None:
            raise
        _emit_failure(
            getattr(exc, "category", "operation_failed"), cmd, str(exc),
            json_mode=json_mode)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
