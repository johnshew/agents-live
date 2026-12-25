"""Declarative description of the public agents-live command surface."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Arg:
    flags: tuple[str, ...]
    help: str
    kind: str = "flag"
    required: bool = False
    default: object = None
    choices: tuple[str, ...] = ()
    hidden: bool = False


@dataclass(frozen=True)
class Cmd:
    name: str
    summary: str
    module: str
    dispatch: str
    aliases: tuple[str, ...] = ()
    # How this command resolves a project root: "required" (one must
    # resolve), "markerless" (may run without one), "none" (never
    # resolves one), or "registry" - required, but the sole registered
    # repository may answer it. "registry" is for read-only commands
    # only: it is what keeps a host-mutating command from acting on a
    # project the invocation never named (issue #192).
    root: str = "required"
    probes: tuple[str, ...] = ()
    dynamic_probes: str | None = None
    json: bool = False
    all_repos: bool = False
    name_sugar: bool = False
    default_notice: bool = False
    update_notice: bool = True
    subcommands: tuple["Cmd", ...] = ()
    args: tuple[Arg, ...] = ()
    hidden: bool = False
    # Validation constraints, enforced generically by validation_error().
    mutually_exclusive: tuple[tuple[str, ...], ...] = ()
    requires_one_of: tuple[str, ...] = ()
    subcommand_required: bool = False
    # JSON-mode dispatch policy: extra argv appended when the leading
    # flag is absent, and the shape of the command's stdout ("object" =
    # one JSON document, "records" = one JSON document per line).
    json_args: tuple[str, ...] = ()
    json_shape: str = "object"
    help_details: str = ""


GLOBAL_ARGS = (
    Arg(("--json",), "Machine-readable output and error envelopes."),
    Arg(("--repo",), "Pin a path or registered repository.", kind="value"),
    Arg(("--version",), "Show the installed version and exit."),
)

HELP_ARG = Arg(("-h", "--help", "help"), "Show command help and exit.")

POST_COMMAND_ARGS = (GLOBAL_ARGS[0], HELP_ARG)


COMMANDS = (
    Cmd(
        "updates", "Check or apply idle-only component updates.",
        "cli.commands.updates", "in-process", root="none", json=True,
        update_notice=False,
        args=(
            Arg(("--check",), "Refresh checks only (the default)."),
            Arg(("--apply",), "Update enabled components when idle, including check policies."),
            Arg(("--dry-run",), "Refresh the check cache while installing nothing."),
        ),
        mutually_exclusive=(("--check", "--apply"),),
    ),
    Cmd(
        "config", "Inspect or edit shared user Host Settings.",
        "cli.commands.config", "in-process", root="none", json=True,
        update_notice=False,
        subcommands=(
            Cmd("show", "Show effective Host Settings.", "cli.commands.config",
                "in-process", root="none", json=True),
            Cmd("set", "Save one Host Setting without applying host changes.",
                "cli.commands.config", "in-process", root="none", json=True,
                args=(
                    Arg(("key",), "Dotted Host Setting key.", kind="positional", required=True),
                    Arg(("value",), "Mode, boolean, or port.", kind="positional", required=True),
                )),
            Cmd("reset", "Remove an override and restore its default.",
                "cli.commands.config", "in-process", root="none", json=True,
                args=(Arg(("key",), "Dotted Host Setting key.",
                          kind="positional", required=True),)),
        ),
    ),
    Cmd(
        "context", "Inspect what one run step would receive.",
        "cli.commands.context", "in-process",
        root="registry", json=True, name_sugar=True,
        args=(
            Arg(("--name",), "Agent name.", kind="value", required=True),
            Arg(("--role",), "Step to inspect.", kind="value",
                choices=("pre", "agent", "post")),
            Arg(("--changed-files",), "JSON array of changed paths.", kind="value"),
            Arg(("-p", "--prompt"), "Additional invocation instructions.",
                kind="value"),
            Arg(("--prompt-file",), "Read instructions from a file or '-'.",
                kind="value"),
            Arg(("-o", "--option"), "NAME or NAME=VALUE. Repeatable.",
                kind="value"),
        ),
    ),
    Cmd(
        "run", "Execute an agent once.", "cli.commands.run", "in-process",
        json=True, name_sugar=True,
        help_details=(
            "Unattended provider sessions do not run implicit repository "
            "hooks, workspace MCP servers, or project extensions. Provider "
            "project instructions are also disabled. Only MCP servers "
            "explicitly named by agents-live.mcps are added."
        ),
        args=(
            Arg(("--name",), "Agent name.", kind="value", required=True),
            Arg(("--changed-files",), "JSON array of changed paths.", kind="value"),
            Arg(("-p", "--prompt"), "Additional instructions for the model.",
                kind="value"),
            Arg(("--prompt-file",), "Read additional instructions from a file, "
                "or '-' for stdin.", kind="value"),
            Arg(("-o", "--option"), "NAME for a flag, or NAME=VALUE. Repeatable.",
                kind="value"),
            Arg(("--quiet",), "Suppress progress output."),
            Arg(("--timeout",), "Lower the overall run timeout in seconds.", kind="value"),
            Arg(("--no-retry",), "Disable timeout and empty-output retries for this run."),
            Arg(("--metadata",), "Runtime subscription metadata.",
                kind="value", hidden=True),
        ),
    ),
    Cmd(
        "start", "Start automatic runs for an agent.", "cli.commands.start", "in-process",
        probes=("schedule", "watch"), dynamic_probes="start", json=True,
        name_sugar=True,
        requires_one_of=("--name", "--all"),
        args=(
            Arg(("--name",), "Agent name.", kind="value"),
            Arg(("--all",), "Start all configured agents."),
            Arg(("--dry-run", "-n"), "Preview without mutating."),
            Arg(("--transfer-here",),
                "Claim this agent for this runtime, then start it."),
            Arg(("--transfer-to",),
                "Assign this agent to another runtime identity.",
                kind="value"),
        ),
    ),
    Cmd(
        "internal", "Run internal watcher plumbing.", "cli.commands.internal", "in-process",
        probes=("schedule", "watch"), hidden=True, subcommand_required=True,
        subcommands=(
            Cmd(
                "watch-loop", "Run one watcher loop.", "cli.commands.internal", "in-process",
                args=(
                    Arg(("name",), "Agent name.", kind="positional", required=True),
                    Arg(("--watch-expression",), "Canonical watch expression.",
                        kind="value", hidden=True),
                    Arg(("--metadata",), "Runtime subscription metadata.",
                        kind="value", hidden=True),
                ),
            ),
            Cmd(
                "watch-supervise", "Observe one watcher loop.", "cli.commands.internal", "in-process",
                hidden=True,
                args=(
                    Arg(("name",), "Agent name.", kind="positional", required=True),
                    Arg(("--watch-expression",), "Canonical watch expression.",
                        kind="value", hidden=True),
                    Arg(("--metadata",), "Runtime subscription metadata.",
                        kind="value", hidden=True),
                ),
            ),
            Cmd(
                "watch-observe", "Observe a prepared watcher session.", "cli.commands.internal",
                "in-process", root="none", hidden=True,
                args=(Arg(("session",), "Prepared session directory.", kind="positional", required=True),),
            ),
            Cmd(
                "maintain", "Run automatic host maintenance.", "cli.commands.internal",
                "in-process", root="none", hidden=True,
                args=(
                    Arg(("--quiet",), "Suppress progress output."),
                    Arg(("--dry-run",), "Preview without mutating.", hidden=True),
                    Arg(("--skip-updates",), "Refresh health without component checks.", hidden=True),
                    Arg(("--metadata",), "Runtime subscription metadata.",
                        kind="value", hidden=True),
                ),
            ),
            Cmd(
                "liveness", "Refresh host liveness.", "cli.commands.internal",
                "in-process", root="none", hidden=True,
            ),
            Cmd(
                "install-liveness", "Install WSL host liveness.",
                "cli.commands.internal", "in-process", root="none", hidden=True,
                args=(Arg(("--distro",), "WSL distribution.", kind="value"),),
            ),
            Cmd(
                "migrate", "Converge persisted trigger invocations.",
                "legacy.migrate", "in-process", hidden=True,
                args=(
                    Arg(("--dry-run",), "Show planned trigger rewrites."),
                    Arg(("--adopt",), "Adopt triggers from a moved root.",
                        kind="value"),
                ),
            ),
        ),
    ),
    Cmd(
        "stop", "Stop automatic runs and keep the definition.", "cli.commands.stop",
        "in-process", probes=("schedule",), json=True, name_sugar=True,
        default_notice=True,
        args=(
            Arg(("--name",), "Agent name.", kind="value", required=True),
            Arg(("--dry-run", "-n"), "Preview without mutating."),
        ),
    ),
    Cmd(
        "status", "List agents and whether each is started; --json also reports the "
        "resolved runtime version, channel and commit.", "cli.commands.status", "in-process",
        root="registry", json=True, all_repos=True, update_notice=False,
        args=(
            Arg(("name",), "Optional agent name.", kind="positional"),
            Arg(("--all-repos",), "Read every registered repository."),
        ),
    ),
    Cmd(
        "logs", "Query logs and correlated event timelines.", "obs/qlog.py",
        "subprocess", root="registry", json=True,
        json_args=("--format", "jsonl"), json_shape="records",
        subcommands=(
            Cmd(
                "transcript", "Read a normalized run conversation.",
                "obs/transcript.py", "subprocess", root="registry", json=True,
                json_args=("--format", "json"),
                args=(
                    Arg(("run_id",), "Exact run ID.", kind="positional"),
                    Arg(("--agent",), "Filter by agent name.", kind="value"),
                    Arg(("--last",), "Last N matching runs.", kind="value",
                        default=1),
                    Arg(("--since",), "Start time.", kind="value"),
                    Arg(("--errors",), "Show errors only."),
                    Arg(("--attempt",), "Select a provider attempt number.", kind="value"),
                    Arg(("--attempts",), "List retained provider attempts and availability."),
                    Arg(("--summary",), "Show bounded prompt, final text, and tools."),
                    Arg(("--raw",), "Print the private provider envelope."),
                    Arg(("--format",), "Output format.", kind="value",
                        choices=("readable", "json", "raw"), hidden=True),
                ),
            ),
            Cmd(
                "timeline", "Show a correlated event timeline.", "obs/timeline.py",
                "subprocess", root="registry", json=True,
                args=(
                    Arg(("filter",), "Agent or content filter.",
                        kind="positional"),
                    Arg(("--all",), "Show all agents."),
                    Arg(("--since",), "Start time (ISO-8601 UTC).",
                        kind="value"),
                    Arg(("--last",), "Last N events.", kind="value", default=50),
                    Arg(("--logs",), "Specific log files.", kind="value"),
                ),
            ),
        ),
        args=(
            Arg(("name",), "Agent name.", kind="positional"),
            Arg(("--log",), "Log path or glob.", kind="value"),
            Arg(("--all",), "Read all logs."),
            Arg(("--agent",), "Filter by agent.", kind="value"),
            Arg(("--since",), "Start time.", kind="value"),
            Arg(("--until",), "End time.", kind="value"),
            Arg(("--phase",), "Filter by phase.", kind="value"),
            Arg(("--status",), "Filter by status.", kind="value"),
            Arg(("--trigger",), "Filter by trigger.", kind="value"),
            Arg(("--slow",), "Minimum duration.", kind="value"),
            Arg(("--errors",), "Show errors only."),
            Arg(("-n", "--limit", "--tail"), "Maximum rows.", kind="value",
                default=200),
            Arg(("--columns",), "Columns to show.", kind="value"),
            Arg(("--order-by",), "Sort column.", kind="value"),
            Arg(("--desc",), "Sort newest first."),
            Arg(("--asc",), "Sort oldest first."),
            Arg(("--sql",), "Run custom SQL against the `log` view; cannot be "
                "combined with --agent, --since, --until, --phase, --status, "
                "--trigger, --slow or --errors, so put those in the WHERE clause.",
                kind="value"),
            Arg(("--format",), "Output format.", kind="value",
                choices=("table", "jsonl", "csv"), default="table"),
            Arg(("--check-schema",), "Validate the log schema."),
        ),
    ),
    Cmd(
        "smoketest", "Run end-to-end validation.", "cli.commands.smoketest", "in-process",
        probes=("schedule", "watch"), json=True, default_notice=True,
        args=(
            Arg(("--runtime",), "Agent runtime.", kind="value"),
            Arg(("--model",), "Model override.", kind="value"),
        ),
    ),
    Cmd(
        "doctor", "Check environment and installation readiness.", "cli.commands.doctor",
        "in-process", root="markerless", json=True,
        all_repos=True, update_notice=False,
        mutually_exclusive=(
            ("--all-repos", "--repair"),
            ("--quick", "--all-repos"),
            ("--quick", "--repair"),
            ("--quick", "--dry-run"),
        ),
        args=(
            Arg(("--all-repos",), "Check every registered repository."),
            Arg(("--repair",), "Run immediate repair before diagnosis."),
            Arg(("--dry-run",), "Preview repairs without mutating."),
            Arg(("--quick",), "Read cached host health and refresh it when stale."),
        ),
    ),
    Cmd(
        "lock", "Run a command while holding a cross-platform file lock.",
        "cli.commands.lock", "in-process", root="none",
        args=(
            Arg(("path",), "Lock file path.", kind="positional", required=True),
            Arg(("command",), "Command and arguments after --.",
                kind="positional", required=True),
            Arg(("--timeout",), "Seconds to wait for the lock.", kind="value"),
        ),
    ),
    Cmd(
        "init", "Initialize the global or repository workspace.", "cli.commands.init",
        "in-process",
        root="none", json=True,
        args=(
            Arg(("--repo",), "Initialize and enroll a repository.",
                kind="value"),
            Arg(("--yes", "-y"), "Keep Host Settings without prompting."),
            Arg(("--non-interactive",), "Never prompt for Host Settings."),
        ),
    ),
    Cmd(
        "upgrade", "Upgrade runtime and project skill payloads.", "cli.commands.upgrade",
        "in-process", root="none", json=True, update_notice=False,
        mutually_exclusive=(("--runtime-only", "--skills-only"),
                            ("--from", "--skills-only")),
        args=(
            Arg(("--runtime-only",), "Upgrade only the runtime.", hidden=True),
            Arg(("--skills-only",), "Refresh only skill payloads.", hidden=True),
            Arg(("--from",), "Install the runtime from a local path "
                "instead of PyPI.", kind="value"),
            Arg(("--candidate",), "Record the local wheel as a release candidate."),
        ),
    ),
    Cmd(
        "versions", "Manage installed runtime versions.",
        "cli.commands.generations", "in-process", root="none", json=True,
        update_notice=False, subcommand_required=True,
        subcommands=(
            Cmd("list", "List installed versions.",
                "cli.commands.generations", "in-process", root="none"),
            Cmd("classify", "Record a version's release status.",
                "cli.commands.generations", "in-process", root="none",
                args=(Arg(("version",), "Installed version.", kind="positional", required=True),
                      Arg(("status",), "Release status.", kind="positional", required=True,
                          choices=("candidate", "rejected", "released")))),
            Cmd("activate", "Select an installed version.",
                "cli.commands.generations", "in-process", root="none",
                args=(Arg(("version",), "Installed version.",
                          kind="positional", required=True),)),
            Cmd("remove", "Remove one inactive version.",
                "cli.commands.generations", "in-process", root="none",
                args=(Arg(("version",), "Installed version.",
                          kind="positional", required=True),)),
            Cmd("collect", "Remove old inactive versions.",
                "cli.commands.generations", "in-process", root="none",
                args=(Arg(("--retain",), "Inactive versions to retain.",
                          kind="value", default=1),)),
        ),
    ),
    Cmd(
        "install-generation", "Build a self-managed runtime generation.",
        "cli.commands.install_generation", "in-process",
        root="none", hidden=True, update_notice=False,
        args=(
            Arg(("version",), "Exact package version.", kind="positional",
                required=True),
            Arg(("--from",), "Install from a local project or wheel.",
                kind="value"),
            Arg(("--install-root",), "Override the installation root.",
                kind="value"),
            Arg(("--activate",), "Activate after validation."),
        ),
    ),
    Cmd(
        "install-release", "Install an authenticated official release.",
        "cli.commands.install_release", "in-process",
        root="none", hidden=True, update_notice=False,
        args=(
            Arg(("version",), "Exact stable or prerelease version; defaults to latest stable.",
                kind="positional"),
            Arg(("--install-root",), "Override the installation root.",
                kind="value"),
            Arg(("--activate",), "Activate after validation."),
            Arg(("--wheel",), "Build from an already authenticated wheel.",
                kind="value", hidden=True),
        ),
    ),
    Cmd(
        "migrate", "Convert 5.x flat definitions.", "cli.commands.definition_migrate",
        "in-process",
        args=(
            Arg(("paths",), "Definitions to convert.", kind="positional"),
            Arg(("--dry-run",), "Preview without mutating."),
            Arg(("--bundle",), "Convert into <name>/SKILL.md directories, "
                "copying processors alongside."),
        ),
    ),
    Cmd(
        "uninstall", "Remove host integrations and the installed runtime.",
        "cli.commands.uninstall",
        "in-process", root="none",
        args=(
            Arg(("--distro",), "Distribution name.", kind="value"),
            Arg(("--retain-state",), "Retain runtime state."),
        ),
    ),
    Cmd(
        "repos", "Manage registered repositories.", "cli.commands.repos", "in-process",
        root="none", json=True, subcommand_required=True,
        subcommands=(
            Cmd("list", "List registered repositories.", "cli.commands.repos", "in-process",
                root="none"),
            Cmd(
                "add", "Register a repository.", "cli.commands.repos", "in-process",
                root="none",
                args=(Arg(("path",),
                          "Repository root (registered under its directory "
                          "name).",
                          kind="positional", required=True),),
            ),
            Cmd(
                "default", "Set or clear the fallback repository.", "cli.commands.repos",
                "in-process", root="none",
                args=(Arg(("repo",), "Repository path or alias.",
                          kind="positional"),
                      Arg(("--clear",), "Clear the fallback repository."),),
            ),
            Cmd(
                "remove", "Remove a registered repository.", "cli.commands.repos",
                "in-process", root="none",
                args=(Arg(("repo",), "Repository path or alias.",
                          kind="positional", required=True),),
            ),
        ),
    ),
    Cmd(
        "ownership", "Manage optional cross-machine ownership.",
        "cli.commands.ownership", "in-process", json=True,
        subcommand_required=True,
        subcommands=(
            Cmd(
                "status",
                "Report local, registry enabled, or unavailable state.",
                "cli.commands.ownership", "in-process", json=True,
            ),
            Cmd(
                "enable",
                "Explicitly enable registry ownership for this project.",
                "cli.commands.ownership", "in-process", json=True,
            ),
        ),
    ),
    Cmd(
        "supervisor", "Manage single-owner headless coordinator leases.",
        "cli.commands.supervisor", "in-process",
        root="none", json=True, update_notice=False, subcommand_required=True,
        subcommands=(
            Cmd(
                "ensure-role",
                "Ensure one healthy coordinator owns (host, role).",
                "cli.commands.supervisor", "in-process",
                root="none", json=True, update_notice=False,
                args=(
                    Arg(("role",), "Coordinator role name.",
                        kind="positional", required=True),
                    Arg(("--host",), "Host identifier override.", kind="value"),
                    Arg(("--state-dir",), "Supervisor state directory.", kind="value"),
                    Arg(("--cwd",), "Working directory for the worker.", kind="value"),
                    Arg(("--wedge-threshold",),
                        "Seconds without heartbeat before fencing as wedged.",
                        kind="value"),
                    Arg(("--max-failures",),
                        "Maximum failed recovery attempts within the window.",
                        kind="value"),
                    Arg(("--failure-window",),
                        "Sliding window in seconds for bounded recovery.",
                        kind="value"),
                    Arg(("--model",), "Optional model override.", kind="value"),
                    Arg(("--owner-pid",), "Optional live owner PID.", kind="value"),
                    Arg(("--reset",),
                        "Clear degraded or waiting-for-user/auth hold."),
                ),
            ),
            Cmd(
                "status",
                "Inspect coordinator leases and health state.",
                "cli.commands.supervisor", "in-process",
                root="none", json=True, update_notice=False,
                args=(
                    Arg(("role",), "Optional role filter.", kind="positional"),
                    Arg(("--host",), "Host identifier override.", kind="value"),
                    Arg(("--state-dir",), "Supervisor state directory.", kind="value"),
                    Arg(("--wedge-threshold",),
                        "Seconds without heartbeat before reporting wedged.",
                        kind="value"),
                ),
            ),
            Cmd(
                "fence",
                "Fence the current owner of a role and bump its epoch.",
                "cli.commands.supervisor", "in-process",
                root="none", json=True, update_notice=False,
                args=(
                    Arg(("role",), "Coordinator role name.",
                        kind="positional", required=True),
                    Arg(("--host",), "Host identifier override.", kind="value"),
                    Arg(("--state-dir",), "Supervisor state directory.", kind="value"),
                    Arg(("--reason",), "Reason recorded in fencing audit.",
                        kind="value"),
                ),
            ),
            Cmd(
                "stop",
                "Stop and fence the current owner of a role.",
                "cli.commands.supervisor", "in-process",
                root="none", json=True, update_notice=False,
                args=(
                    Arg(("role",), "Coordinator role name.",
                        kind="positional", required=True),
                    Arg(("--host",), "Host identifier override.", kind="value"),
                    Arg(("--state-dir",), "Supervisor state directory.", kind="value"),
                ),
            ),
        ),
    ),
    Cmd(
        "completions", "Generate shell completion scripts.", "cli.commands.completions",
        "in-process", root="none",
        mutually_exclusive=(("shell", "--update"),),
        requires_one_of=("shell", "--update"),
        help_details="""Completions are installed automatically by init and runtime upgrades.

Bash:
    # Load completions for the current session.
    source <(agents-live completions bash)

    Persistent discovery requires bash-completion to be installed and loaded.

Zsh:
    # Load completions for the current session.
    source <(agents-live completions zsh)

    Add the user site-functions directory to fpath before compinit:
        fpath=("${XDG_DATA_HOME:-$HOME/.local/share}/zsh/site-functions" $fpath)
        autoload -Uz compinit
        compinit

PowerShell:
    # Load completions for the current session.
    agents-live completions powershell | Out-String | Invoke-Expression

    On Windows, --update prints the persistent script path. Dot-source that
    Windows-local path from your PowerShell profile to load it in new sessions.

Persistent install or repair:
    agents-live completions --update

Windows installs Bash, Zsh, and PowerShell files in Windows-local user data.
Linux and WSL install Bash and Zsh files in their own XDG data home. Agents
Live never discovers or writes completion files across the Windows/WSL
boundary and never edits shell startup files.""",
        args=(
            Arg(("shell",), "Shell name.", kind="positional",
                choices=("bash", "zsh", "powershell")),
            Arg(("--update",), "Install or refresh runtime completions."),
        ),
    ),
    Cmd(
        "dashboard", "Open the interactive control panel.", "cli/scripts/dashboard.py",
        "subprocess", root="registry", all_repos=True,
        subcommands=(
            Cmd(
                "list", "List dashboards this host is running.",
                "cli/scripts/dashboards.py", "subprocess", root="none",
            ),
            Cmd(
                "stop", "Stop a dashboard this host is running.",
                "cli/scripts/dashboards.py", "subprocess", root="none",
                mutually_exclusive=(("--port", "--all"),),
                requires_one_of=("--port", "--all"),
                args=(
                    Arg(("--port",), "Dashboard port.", kind="value"),
                    Arg(("--all",), "Stop every dashboard on this host."),
                ),
            ),
        ),
        args=(
            Arg(("project",), "Project path or registered alias.",
                kind="positional"),
            Arg(("--native",), "Open a desktop window."),
            Arg(("--open",), "Open a browser."),
            Arg(("--no-open",), "Do not open a browser, overriding Host Settings."),
            Arg(("--dev",), "Enable development mode."),
            Arg(
                ("--port",), "Server port, or 'next' for the first available.",
                kind="value",
            ),
            Arg(("--all-repos",), "Show every registered repository."),
        ),
    ),
)


def command_map() -> dict[str, Cmd]:
    """Return canonical commands and aliases keyed by accepted verb."""
    result: dict[str, Cmd] = {}
    for command in COMMANDS:
        result[command.name] = command
        result.update((alias, command) for alias in command.aliases)
    return result


COMMAND_BY_NAME = command_map()


def visible_args(command: Cmd) -> tuple[Arg, ...]:
    return tuple(argument for argument in command.args if not argument.hidden)


def command_help(command: Cmd, invoked_as: str | None = None) -> str:
    """Render compact per-command help from the command spec."""
    name = invoked_as or command.name
    usage_parts = [f"usage: agents-live {name}"]
    if command.subcommands:
        usage_parts.append(
            "{" + ",".join(sub.name for sub in command.subcommands
                           if not sub.hidden) + "}")
    arguments = (*visible_args(command), *POST_COMMAND_ARGS)
    if arguments:
        usage_parts.append("[options]")
    lines = [" ".join(usage_parts), "", command.summary]
    if arguments:
        lines.extend(("", "arguments:"))
        for argument in arguments:
            flags = ", ".join(argument.flags)
            lines.append(f"  {flags:<24} {argument.help}")
    if command.help_details:
        lines.extend(("", command.help_details))
    return "\n".join(lines) + "\n"


def all_command_help(version: str, docs_url: str) -> str:
    """Render top-level and detailed help for every public command."""
    sections = [render_usage(version, docs_url).rstrip()]
    for command in COMMANDS:
        if command.hidden:
            continue
        sections.append(command_help(command).rstrip())
        sections.extend(
            command_help(child, f"{command.name} {child.name}").rstrip()
            for child in command.subcommands
            if not child.hidden
        )
    return "\n\n".join(sections) + "\n"


def render_usage(version: str, docs_url: str) -> str:
    """Render top-level usage and links from the public command spec."""
    commands = []
    for command in COMMANDS:
        if command.hidden:
            continue
        name = command.name
        if command.aliases:
            name += f" ({', '.join(command.aliases)})"
        commands.append(f"  {name:<24} {command.summary}")
    globals_text = [
        f"  {', '.join(argument.flags):<24} {argument.help}"
        for argument in (*GLOBAL_ARGS, HELP_ARG)
    ]
    blob = f"{docs_url}/blob/v{version}/src/agents_live/skill/docs"
    return "\n".join([
        "usage: agents-live [--json] [--repo PATH] <command> [args]",
        "       agents-live help [command]",
        "       agents-live help --all",
        "       agents-live --version",
        "",
        "commands:",
        *commands,
        "",
        "global flags:",
        *globals_text,
        "",
        f"docs: {docs_url}",
        f"  commands reference  {blob}/commands.md",
        f"  CLI grammar         {blob}/commands.md#cli-grammar",
        f"  architecture        {blob}/approach.md",
        f"  diagnostics         {blob}/diagnostics.md",
        "",
    ])


def _ebnf_flags(command: Cmd, *, skip: frozenset[str] = frozenset()) -> str:
    parts: list[str] = []
    for argument in visible_args(command):
        if any(flag in skip for flag in argument.flags):
            continue
        if argument.kind == "positional":
            if argument.choices:
                token = "( " + " | ".join(
                    f'"{choice}"' for choice in argument.choices) + " )"
            else:
                token = argument.flags[0].upper()
            parts.append(token if argument.required else f"[ {token} ]")
            continue
        flags = " | ".join(f'"{flag}"' for flag in argument.flags)
        if len(argument.flags) > 1:
            flags = f"( {flags} )"
        if argument.kind == "value":
            value = (
                "( " + " | ".join(f'"{choice}"'
                                   for choice in argument.choices) + " )"
                if argument.choices else "VALUE"
            )
            flags += f" {value}"
        parts.append(f"[ {flags} ]")
    return " ".join(parts)


def _ebnf_command(command: Cmd) -> list[str]:
    prefix = f'{command.name:<12} ::= "{command.name}"'
    if command.name_sugar:
        name_arg = next(
            argument for argument in command.args
            if "--name" in argument.flags)
        alternatives = ['NAME', '"--name" NAME']
        has_all = any("--all" in argument.flags for argument in command.args)
        if has_all:
            alternatives.append('"--all"')
        selector = "( " + " | ".join(alternatives) + " )"
        if not name_arg.required and not has_all:
            selector = f"[ {selector} ]"
        suffix = _ebnf_flags(
            command, skip=frozenset({"--name", "--all"}))
        return [f"{prefix} {selector}" + (f" {suffix}" if suffix else "")]
    exact_one = next(
        (group for group in command.mutually_exclusive
         if set(group) == set(command.requires_one_of)),
        None,
    )
    if exact_one is not None:
        alternatives = []
        skip = set()
        for selector in exact_one:
            argument = next(
                item for item in command.args if selector in item.flags)
            skip.update(argument.flags)
            if argument.kind == "positional" and argument.choices:
                alternatives.extend(f'"{choice}"' for choice in argument.choices)
            else:
                alternatives.extend(f'"{flag}"' for flag in argument.flags)
        suffix = _ebnf_flags(command, skip=frozenset(skip))
        group = "( " + " | ".join(alternatives) + " )"
        return [f"{prefix} {group}" + (f" {suffix}" if suffix else "")]
    if command.args and command.subcommands:
        # Own query flags OR a subcommand: render the query and each
        # subcommand's flags as named productions.
        query = f"{command.name}_query"
        alternatives = [query]
        productions = []
        for child in command.subcommands:
            if child.hidden:
                continue
            # A subcommand with no flags of its own is spelled inline: a
            # named production for it would be an empty right-hand side.
            suffix = _ebnf_flags(child)
            if suffix:
                alternatives.append(f'"{child.name}" {child.name}_args')
                productions.append(f"{child.name}_args ::= {suffix}")
            else:
                alternatives.append(f'"{child.name}"')
        lines = [f'{prefix} ( {" | ".join(alternatives)} )']
        lines.append(f"{query:<12} ::= {_ebnf_flags(command)}")
        lines.extend(productions)
        return lines
    if command.subcommands:
        alternatives = []
        for child in command.subcommands:
            if child.hidden:
                continue
            suffix = _ebnf_flags(child)
            alternatives.append(
                f'"{child.name}"' + (f" {suffix}" if suffix else ""))
        group = "( " + " | ".join(alternatives) + " )"
        if not command.subcommand_required:
            group = f"[ {group} ]"
        return [f"{prefix} {group}"]
    suffix = _ebnf_flags(command)
    return [prefix + (f" {suffix}" if suffix else "")]


def render_grammar() -> str:
    """Render the non-hidden command surface as EBNF."""
    public = [command for command in COMMANDS if not command.hidden]
    names = " | ".join(command.name for command in public)
    lines = [
        'invocation   ::= "agents-live" pre_command*'
        ' ( command post_command* | help_word )',
        'help_word    ::= "-h" | "--help" | "help" [ COMMAND | "--all" ]'
        ' | "--version" | ""',
        'pre_command  ::= "--json" | "--repo" ( PATH | ALIAS )',
        'post_command ::= "--json" | "-h" | "--help" | "help"',
        f"command      ::= {names}",
    ]
    for command in public:
        lines.extend(_ebnf_command(command))
    return "\n".join(lines)


def render_command_table() -> str:
    """Render the command policy and flag table for the reference docs."""
    header = (
        "| command | dispatch | root | probes | JSON | all repos | "
        "name sugar | flags | summary |\n"
        "|---|---|---|---|---|---|---|---|---|"
    )
    rows = [header]
    for command in COMMANDS:
        if command.hidden:
            continue
        name = command.name
        if command.aliases:
            name += f" (aliases: {', '.join(command.aliases)})"
        flags = ", ".join(
            flag for argument in visible_args(command)
            for flag in argument.flags if flag.startswith("-")
        ) or ""
        rows.append(
            f"| {name} | {command.dispatch} | {command.root} | "
            f"{', '.join(command.probes)} | "
            f"{'yes' if command.json else ''} | "
            f"{'yes' if command.all_repos else ''} | "
            f"{'yes' if command.name_sugar else ''} | {flags} | "
            f"{command.summary} |"
        )
        for child in command.subcommands:
            if child.hidden:
                continue
            child_flags = ", ".join(
                flag for argument in visible_args(child)
                for flag in argument.flags if flag.startswith("-")
            )
            rows.append(
                f"| {command.name} {child.name} | {child.dispatch} | "
                f"{child.root} | {', '.join(child.probes)} | "
                f"{'yes' if child.json else ''} | "
                f"{'yes' if child.all_repos else ''} |  | {child_flags} | "
                f"{child.summary} |"
            )
    return "\n".join(rows)


def render_docs_block() -> str:
    """Render the exact generated block embedded in commands.md."""
    return "\n".join([
        "<!-- BEGIN GENERATED CLI -->",
        "## CLI grammar",
        "",
        "The public command surface is generated from the declarative command",
        "spec. `VALUE`, `NAME`, `PATH`, and `ALIAS` are terminal values.",
        "",
        "```ebnf",
        render_grammar(),
        "```",
        "",
        "## CLI command and flag table",
        "",
        render_command_table(),
        "<!-- END GENERATED CLI -->",
    ])


def unknown_flag(command: Cmd, argv: list[str]) -> str | None:
    """Return the first option not declared for a command or subcommand."""
    current = command
    if argv:
        child = next(
            (item for item in command.subcommands if item.name == argv[0]),
            None,
        )
        if child is not None:
            current = child
            argv = argv[1:]
    arguments = current.args
    known = {flag for argument in arguments for flag in argument.flags
             if flag.startswith("-")}
    known.add("--all-repos")
    takes_value = {
        flag for argument in arguments if argument.kind == "value"
        for flag in argument.flags if flag.startswith("-")
    }
    skip_value = False
    for token in argv:
        if token == "--":
            break
        if skip_value:
            skip_value = False
            continue
        option = token.split("=", 1)[0]
        if option.startswith("-") and option not in known:
            # Attached short-option value (-n20), accepted by argparse.
            if (not option.startswith("--") and len(option) > 2
                    and option[:2] in takes_value):
                continue
            return option
        if option in takes_value and "=" not in token:
            skip_value = True
    return None


def _flag_present(argv: list[str], flag: str) -> bool:
    """True when *flag* appears as a token or in ``--flag=value`` form."""
    return any(token == flag or token.startswith(f"{flag}=")
               for token in argv)


def _selector_present(command: Cmd, argv: list[str], selector: str) -> bool:
    """Return whether a declared flag or positional selector is present."""
    if selector.startswith("-"):
        return _flag_present(argv, selector)
    argument = next(
        (item for item in command.args if selector in item.flags), None)
    if argument is None or argument.kind != "positional":
        return False
    return any(
        not token.startswith("-")
        and (not argument.choices or token in argument.choices)
        for token in argv
    )


def validation_error(command: Cmd, argv: list[str]) -> str | None:
    """Return a concise spec-derived usage error, or None.

    All constraints are declared on the spec (``mutually_exclusive``,
    ``requires_one_of``, ``subcommand_required``, ``required`` args);
    nothing here keys on a command's name.
    """
    current = command
    if command.subcommands:
        child = next(
            (item for item in command.subcommands if argv
             and item.name == argv[0]),
            None,
        )
        if child is not None:
            current = child
            argv = argv[1:]
        elif command.subcommand_required:
            return f"{command.name} requires one of: " + ", ".join(
                item.name for item in command.subcommands if not item.hidden)
    for group in current.mutually_exclusive:
        present = [
            selector for selector in group
            if _selector_present(current, argv, selector)
        ]
        if len(present) > 1:
            return " and ".join(present) + " are mutually exclusive"
    if current.requires_one_of:
        sugared = (current.name_sugar and argv
                   and not argv[0].startswith("-"))
        if not sugared and not any(
            _selector_present(current, argv, selector)
            for selector in current.requires_one_of):
            options = [
                "NAME, --name NAME" if flag == "--name" and current.name_sugar
                else flag
                for flag in current.requires_one_of
            ]
            return f"{current.name} requires " + ", or ".join(options)
    value_flags = {flag for argument in current.args if argument.kind == "value"
                   for flag in argument.flags}
    positional_values = []
    skip_value = False
    literal = False
    for token in argv:
        if skip_value:
            skip_value = False
        elif literal:
            positional_values.append(token)
        elif token == "--":
            literal = True
        elif token in value_flags:
            skip_value = True
        elif not token.startswith("-"):
            positional_values.append(token)
    position = 0
    for argument in current.args:
        if argument.hidden:
            continue
        if argument.kind == "positional":
            values = positional_values[position:position + 1]
            position += 1
            if argument.required and not values:
                return f"{argument.flags[0]} is required"
            if values and argument.choices and values[0] not in argument.choices:
                return (
                    f"{argument.flags[0]} must be one of: "
                    + ", ".join(argument.choices)
                )
        elif argument.kind == "value":
            for flag in argument.flags:
                if flag not in argv:
                    continue
                index = argv.index(flag)
                if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                    return f"{flag} requires a value"
            if argument.required and not any(
                    _flag_present(argv, flag) for flag in argument.flags):
                if not current.name_sugar or not argv or argv[0].startswith("-"):
                    return f"{argument.flags[0]} is required"
    return None
