"""Show the shared delegation policy, record launches, or check a delivery log."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NotRequired, TypedDict

POLICY = Path(__file__).resolve().parents[1] / "common" / "delegation-models.json"
HARNESSES = ("copilot", "claude-code")
TASK_TYPES = (
    "implementation", "complex_implementation", "standard_review",
    "strict_review", "focused_check", "lookup", "watcher", "ux_design",
    "hard_reasoning", "plan_critique",
)
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]*")


class ModelRule(TypedDict):
    models: list[str]
    no_fallback: NotRequired[str]


Policy = dict[str, dict[str, ModelRule]]


def load_policy() -> Policy:
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    if not isinstance(policy, dict) or set(policy) != set(HARNESSES):
        raise ValueError("policy must define both harnesses")
    for harness, tasks in policy.items():
        if not isinstance(tasks, dict) or set(tasks) != set(TASK_TYPES):
            raise ValueError(f"{harness}: policy must define every task type")
        for task, rule in tasks.items():
            if not isinstance(rule, dict) or set(rule) - {"models", "no_fallback"}:
                raise ValueError(f"{harness}/{task}: invalid model rule fields")
            models = rule.get("models")
            if (
                not isinstance(models, list) or not models
                or not all(isinstance(model, str) and MODEL_ID.fullmatch(model) for model in models)
                or len(models) != len(set(models))
            ):
                raise ValueError(f"{harness}/{task}: expected distinct model IDs, default first")
            reason = rule.get("no_fallback")
            if len(models) == 1 and (not isinstance(reason, str) or not reason.strip()):
                raise ValueError(f"{harness}/{task}: missing reason for no fallback")
            if len(models) > 1 and "no_fallback" in rule:
                raise ValueError(f"{harness}/{task}: fallback and no-fallback reason conflict")
    return policy


def git_output(directory: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(directory), *args])


def policy_revision(policy: Policy) -> str:
    digest = hashlib.sha256(json.dumps(policy, sort_keys=True).encode("utf-8"))
    if any((parent / ".git").exists() for parent in POLICY.parents):
        # A committed revert starts a new epoch even when its model data is identical.
        digest.update(git_output(POLICY.parent, "log", "-1", "--format=%H", "--", POLICY.name).strip())
    return digest.hexdigest()


def lint_model_ids(root: Path, policy: Policy) -> int:
    ids = {model for tasks in policy.values() for rule in tasks.values() for model in rule["models"]}
    alternatives = b"|".join(re.escape(model.encode("ascii")) for model in sorted(ids))
    pattern = re.compile(rb"(?<![\w.-])(?:" + alternatives + rb")(?![\w-]|\.\w)", re.IGNORECASE)
    failed = False
    for name in git_output(root, "ls-files", "-z").split(b"\0"):
        if not name:
            continue
        path = root / os.fsdecode(name)
        if path == POLICY:
            continue
        if pattern.search(name):
            print(f"{os.fsdecode(name)}: canonical model ID in filename", file=sys.stderr)
            failed = True
        data = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        for number, line in enumerate(data.splitlines(), 1):
            if pattern.search(line):
                print(f"{os.fsdecode(name)}:{number}: canonical model ID outside policy table", file=sys.stderr)
                failed = True
    return int(failed)


def mismatch(row: dict, policy: Policy) -> str | None:
    harness, task, model = (row.get(key) for key in ("harness", "task_type", "model"))
    if harness not in HARNESSES or task not in TASK_TYPES:
        return "missing or unknown harness/task_type"
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
        return "missing or invalid model ID"
    if harness == "claude-code":
        # Usage records may report the versioned model rather than its launch alias.
        match = re.fullmatch(r"claude-([a-z]+)-\d[0-9.-]*", model)
        if match:
            model = match[1]
    allowed = policy[harness][task]["models"]
    if row["model"] not in allowed and model not in allowed:
        return f"{harness}/{task}: model drift (allowed: {', '.join(allowed)})"
    return None


def check_log(path: Path, policy: Policy) -> int:
    try:
        log = path.open(encoding="utf-8")
    except FileNotFoundError:
        return 0
    with log:
        revision = policy_revision(policy)
        active = False
        errors: list[tuple[int, str]] = []
        for number, line in enumerate(log, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = None
            if not isinstance(row, dict):
                if active:
                    errors.append((number, "expected a JSON object"))
            elif row.get("source") == "delegation":
                recorded_revision = row.get("policy_revision")
                if not recorded_revision:
                    if active:
                        errors.append((number, "missing policy revision"))
                    continue
                if recorded_revision != revision:
                    active = False
                    errors.clear()
                    continue
                active = True
                if error := mismatch(row, policy):
                    errors.append((number, error))
    for number, error in errors:
        print(f"delivery line {number}: {error}", file=sys.stderr)
    return int(bool(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="print the validated model table")
    show.add_argument("harness", choices=HARNESSES, nargs="?")
    commands.add_parser("lint", help="reject canonical model IDs elsewhere in tracked files")
    commands.add_parser("check").add_argument("log", type=Path)
    record = commands.add_parser("record")
    record.add_argument("log", type=Path)
    record.add_argument("harness", choices=HARNESSES)
    record.add_argument("task_type", choices=TASK_TYPES)
    record.add_argument("model")
    args = parser.parse_args(argv)
    try:
        policy = load_policy()
        if args.command == "show":
            print(json.dumps({args.harness: policy[args.harness]} if args.harness else policy, indent=2))
        elif args.command == "lint":
            root = Path(os.fsdecode(git_output(POLICY.parent, "rev-parse", "--show-toplevel").rstrip()))
            return lint_model_ids(root, policy)
        elif args.command == "check":
            return check_log(args.log, policy)
        else:
            if not MODEL_ID.fullmatch(args.model):
                parser.error("record requires a model ID")
            row = dict(
                source="delegation", harness=args.harness, task_type=args.task_type,
                model=args.model, policy_revision=policy_revision(policy),
            )
            with args.log.open("a", encoding="utf-8") as log:
                log.write(json.dumps(row) + "\n")
            if error := mismatch(row, policy):
                print(error, file=sys.stderr)
                return 1
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR delegation models: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
