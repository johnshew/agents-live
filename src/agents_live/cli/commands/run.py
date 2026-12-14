"""Execute one definition through the dispatch handoff."""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

from ... import agent, paths, runtime
from ...dispatch import Firing, dispatch
from ...runtime.hosts.processes import cancellable_run
from .. import resolve


def main(
    argv: list[str] | None = None,
    *,
    metadata: runtime.artifacts.InvocationMetadata | None = None,
) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--changed-files")
    parser.add_argument("-p", "--prompt")
    parser.add_argument("--prompt-file")
    parser.add_argument("-o", "--option", action="append", default=[])
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--timeout", type=_positive_timeout)
    parser.add_argument("--no-retry", action="store_true")
    parser.add_argument("--no-content-logs", action="store_true")
    parser.add_argument("--correlation-id")
    args = parser.parse_args(argv)
    try:
        changed = tuple(json.loads(args.changed_files)) if args.changed_files else ()
        if not all(isinstance(item, str) for item in changed):
            raise ValueError("--changed-files must be a JSON string array")
        instructions = _instructions(args)
        options = _options(args.option)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    origin = metadata.origin if metadata is not None else (
        "watch" if changed else "manual")
    root = paths.resolve_root()
    name = args.name
    if origin == "manual":
        # Only an interactive run resolves across repositories; a
        # persisted invocation names its own repository and must stay
        # in it (#388). A name nothing answers is still handed to
        # dispatch, which records the failed run where a reader of this
        # agent's history will find it.
        try:
            resolution = resolve.resolve(name, root=root, action="run")
        except resolve.AmbiguousAgent as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except agent.DefinitionError:
            resolution = None
        if resolution is not None:
            root, name = resolution.root, resolution.identifier
            if resolution.warning:
                print(resolution.warning, file=sys.stderr)
            if resolution.fallback:
                print(f"Running '{resolution.spec.name}' in {root}.",
                      file=sys.stderr)
    if args.timeout is not None:
        try:
            config = agent.load(name, root=root).execution
        except agent.DefinitionError:
            config = None
        if config is not None and args.timeout > (config.overall_timeout or config.timeout or 120):
            parser.error("run --timeout cannot raise the overall timeout")
    firing = Firing(
        name,
        str(root),
        origin,
        metadata.id if metadata is not None else "",
        changed_files=changed,
        instructions=instructions,
        options=options,
        timeout=args.timeout,
        no_retry=args.no_retry,
        no_content_logs=args.no_content_logs,
        correlation_id=args.correlation_id,
    )
    with cancellable_run() as cancellation:
        try:
            result = dispatch(firing)
        except KeyboardInterrupt:
            cancellation.requested = True
            result = agent.Outcome(False, "failed", category="cancelled", message="run cancelled")
        if cancellation.requested and result.category != "cancelled":
            result = replace(result, ok=False, status="failed", category="cancelled",
                             message="run cancelled")
    if cancellation.cleanup_error is not None and result.category == "cancelled":
        result = replace(result, message=f"{result.message}; {cancellation.cleanup_error}")
    if os.environ.get("AGENTS_LIVE_JSON") == "1":
        payload = {
            "ok": result.ok,
            "operation": "run",
            "agent": args.name,
            "status": result.status,
            "category": result.category,
            "message": result.message,
            "text": result.text,
            "structured": result.structured,
            "transcript": result.transcript,
            "usage": dict(result.usage),
            "run_id": result.run_id,
            "no_content_logs": args.no_content_logs,
            "repository": str(root),
        }
        if args.correlation_id is not None:
            payload["correlation_id"] = args.correlation_id
        if result.result_status is not None:
            payload["result_status"] = result.result_status
        if (cancellation.requested or cancellation.timed_out or cancellation.cleanup_error is not None
                or result.category in {"timeout", "execution_budget_exhausted"}):
            payload["descendants_stopped"] = cancellation.cleanup_error is None
            if cancellation.cleanup_error is not None:
                payload["teardown_error"] = cancellation.cleanup_error
        print(json.dumps(payload))
    elif not args.quiet:
        if result.ok and result.text:
            print(result.text)
        elif not result.ok:
            print(result.message, file=sys.stderr)
    return 0 if result.ok else 1


def _positive_timeout(value: str) -> int:
    timeout = int(value)
    if timeout <= 0:
        raise argparse.ArgumentTypeError("run --timeout must be positive")
    return timeout


def _instructions(args) -> str:
    """Additional instructions for the model, from exactly one source."""
    if args.prompt is not None and args.prompt_file is not None:
        raise ValueError("--prompt and --prompt-file are mutually exclusive")
    if args.prompt is not None:
        if not args.prompt.strip():
            raise ValueError("--prompt must not be empty")
        return args.prompt
    if args.prompt_file is None:
        return ""
    if args.prompt_file == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(args.prompt_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"--prompt-file is unreadable: {exc}") from None
        except UnicodeError:
            raise ValueError("--prompt-file is not valid UTF-8") from None
    if not text.strip():
        raise ValueError("--prompt-file must not be empty")
    return text


def _options(supplied: list[str]) -> tuple[tuple[str, str | bool], ...]:
    """``-o name`` is a flag, ``-o name=value`` carries one.

    Nothing is declared, so the presence of ``=`` is the whole grammar.
    A repeat is refused rather than resolved: a silently discarded option
    is the failure mode that wastes an agent run.
    """
    options: list[tuple[str, str | bool]] = []
    seen: set[str] = set()
    for item in supplied:
        name, separator, value = item.partition("=")
        if not name:
            raise ValueError(f"option name is missing: {item!r}")
        if name in seen:
            raise ValueError(f"option supplied more than once: {name}")
        seen.add(name)
        options.append((name, value if separator else True))
    return tuple(options)


if __name__ == "__main__":
    raise SystemExit(main())
