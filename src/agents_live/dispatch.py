"""The fixed handoff from one runtime firing to one agent outcome."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import agent, obs, paths, runtime, state
from .agent import Outcome, RawOutput, Request, Step, StepContext
from .obs.events import append as append_event
from .runtime import ChildRunner, handoff, parse_schedule
from .runtime.budget import claim as claim_budget
from .runtime.hosts import system as hostruntime
from .runtime.hosts.processes import RunCancelled, check_run_cancellation, pid_exists
from .obs import timing

# An unreadable lock is only abandoned once it outlives any plausible run.
_LOCK_MAX_AGE_SECONDS = 24 * 60 * 60
# A log line, not the artifact: enough to diagnose, not enough to bloat.
_RECORDED_MAX_CHARS = 4096
# Concise single-line failure summary written to an optional failure sink.
_SINK_SUMMARY_MAX_CHARS = 500
# Where run-scoped provider configuration lives for the length of a run.
PROVIDER_DIRECTORY = "provider"
_CLOCK_ACTIVATION_WAIT_SECONDS = 60.0
_SAFE_ERROR_CATEGORIES = frozenset({
    "agent_error", "agent_invalid", "agent_output_invalid", "authentication_failed", "cancelled",
    "cli_argument_rejected", "cli_crash", "cli_version_unsupported",
    "completion_output_limit", "diagnostic_output_limit", "empty_output",
    "execution_budget_exhausted", "invocation_input_overflow",
    "output_parse_error", "output_schema_rejected", "post_processor_crash",
    "pre_processor_crash", "provider_turn_failed", "resource_unavailable",
    "runtime_activation_timeout", "runtime_outdated", "state_unavailable", "timeout",
})


@dataclass(frozen=True)
class Firing:
    agent_id: str
    root: str
    origin: str
    subscription_key: str = ""
    changed_files: tuple[str, ...] = ()
    debounce_ms: int | None = None
    instructions: str = ""
    options: tuple[tuple[str, str | bool], ...] = ()
    timeout: int | None = None
    no_retry: bool = False
    no_content_logs: bool = False
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        if self.origin not in {"clock", "boot", "watch", "manual"}:
            raise ValueError(f"unknown firing origin: {self.origin}")


def dispatch(
    firing: Firing,
    *,
    runner: ChildRunner | None = None,
    now: datetime | None = None,
) -> Outcome:
    firing = replace(firing, root=str(Path(firing.root).resolve()))
    started = time.monotonic()
    # The due check reads the local wall clock, as every host's native
    # trigger does, so both follow time zone and daylight saving changes.
    instant = (now or datetime.now()).astimezone()
    accounting = _Accounting(
        firing.agent_id, uuid.uuid4().hex,
        budget_now=now.timestamp() if now is not None else None,
        no_content_logs=firing.no_content_logs)
    if firing.origin == "clock":
        accounting.planned_at = instant.replace(second=0, microsecond=0)
        accounting.planned_source = "arrival-minute"
        obs.record(_event_path(Path(firing.root).resolve(), firing.agent_id), obs.create(
            "clock-arrival", "received", repository=firing.root,
            agent=firing.agent_id, run_id=accounting.run_id, origin=firing.origin,
            attributes=(("planned_at", accounting.planned_at.isoformat()),
                        ("arrival_at", instant.isoformat()),
                        ("planned_source", "arrival-minute")),
        ), no_content_logs=firing.no_content_logs)
    with timing.context("dispatch", run_id=accounting.run_id, agent=firing.agent_id,
                        repository=firing.root, origin=firing.origin):
        try:
            check_run_cancellation()
            result = _dispatch(firing, accounting, runner=runner, now=instant,
                               started=started)
            check_run_cancellation()
        except RunCancelled:
            result = _failure(accounting.run_id, "cancelled", "run cancelled")
    if accounting.attempts:
        result = replace(result, usage=_total_usage(accounting.attempts))
        if not result.transcript:
            result = replace(result, transcript=accounting.attempts[-1].get("transcript"))
    model_called = bool(accounting.attempts)
    transcript_state = (
        "no_model_call" if not model_called
        else "available" if result.transcript
        else "disabled" if not accounting.transcript_enabled
        else "missing"
    )
    duration_s = time.monotonic() - started
    resolved_root = Path(firing.root).resolve()
    obs.record(_event_path(resolved_root, accounting.identifier), obs.create(
        "firing" if result.status == "skipped" and not accounting.durations else "run",
        result.status,
        repository=firing.root, agent=accounting.identifier,
        run_id=result.run_id, origin=firing.origin,
        category=_logged_category(firing, result),
        message="" if firing.no_content_logs else _recorded(result),
        transcript=result.transcript, exit_code=result.exit_code, usage=result.usage,
        attributes=(
            *_firing_attributes(firing),
            ("duration_s", duration_s),
            ("pre_duration_s", accounting.durations.get(Step.PRE)),
            ("agent_duration_s", accounting.durations.get(Step.AGENT)),
            ("post_duration_s", accounting.durations.get(Step.POST)),
            ("attempt", len(accounting.attempts)),
            ("attempts", [
                {key: attempt[key] for key in (
                    "attempt", "status", "category", "exit_code", "probe_s",
                    "timeout_s", "duration_s", "cleanup_s", "parse_s",
                ) if key in attempt}
                for attempt in accounting.attempts
            ] if firing.no_content_logs else accounting.attempts),
            ("completion_reason", accounting.completion_reason if result.ok else None),
            ("processor_record", accounting.processor_record),
            ("model_called", model_called),
            ("transcript_state", transcript_state),
            ("gate_wait_s", accounting.gate_wait_s),
            ("planned_at", accounting.planned_at.isoformat() if accounting.planned_at else None),
            ("actual_start_at", accounting.actual_start_at.isoformat() if accounting.actual_start_at else None),
            ("launch_lag_s", (accounting.actual_start_at - accounting.planned_at).total_seconds()
             if accounting.actual_start_at and accounting.planned_at else None),
            ("planned_source", accounting.planned_source),
            ("fire_status", ("skipped" if result.status == "skipped" else
                             "launched" if accounting.actual_start_at else "failed")
             if firing.origin == "clock" else None),
        ),
    ), no_content_logs=firing.no_content_logs)
    if not result.ok:
        _notify_failure_sink(
            resolved_root,
            agent_id=accounting.identifier,
            firing=firing,
            result=result,
            duration_s=duration_s,
        )
    return result


@dataclass
class _Accounting:
    identifier: str
    run_id: str
    budget_now: float | None = None
    no_content_logs: bool = False
    gate_wait_s: float | None = None
    planned_at: datetime | None = None
    actual_start_at: datetime | None = None
    planned_source: str | None = None
    transcript_enabled: bool = True
    completion_reason: str | None = None
    processor_record: str | None = None
    durations: dict[Step, float] = field(default_factory=dict)
    attempts: list[dict] = field(default_factory=list)


def _total_usage(attempts: list[dict]) -> tuple[tuple[str, str | None], ...]:
    usages = [dict(attempt["usage"]) for attempt in attempts]
    if len(usages) == 1:
        return tuple(usages[0].items())
    totals = []
    for key in sorted({key for usage in usages for key in usage}):
        values = []
        for usage in usages:
            value = usage.get(key)
            if not isinstance(value, str):
                break
            multiplier = {"k": 1000, "m": 1000000}.get(value[-1:].lower(), 1)
            try:
                number = Decimal(value[:-1] if multiplier != 1 else value) * multiplier
            except InvalidOperation:
                break
            if not number.is_finite() or number < 0:
                break
            values.append(number)
        totals.append((key, str(sum(values)) if len(values) == len(usages) else None))
    return tuple(totals)


def _dispatch(
    firing: Firing,
    accounting: _Accounting,
    *,
    runner: ChildRunner | None,
    now: datetime | None,
    started: float,
) -> Outcome:
    root = Path(firing.root).resolve()
    run_id = accounting.run_id
    instant = (now or datetime.now()).astimezone()
    timeout = _CLOCK_ACTIVATION_WAIT_SECONDS if firing.origin == "clock" else 0
    try:
        with handoff.gate(timeout=timeout, operation="dispatch", run_id=run_id,
                  agent=firing.agent_id, repository=firing.root) as observation:
            accounting.gate_wait_s = observation["gate_wait_s"]
            if firing.origin != "manual":
                try:
                    if not state.is_started(root, firing.agent_id):
                        return _skip(run_id, "not-started")
                except state.StartedStateUnavailable as exc:
                    return _failure(run_id, "state_unavailable", str(exc))
            try:
                spec = agent.load(firing.agent_id, root=root)
            except agent.UnsupportedSchemaVersion as exc:
                return _failure(run_id, "runtime_outdated", str(exc))
            except agent.DefinitionError as exc:
                return _failure(run_id, "agent_invalid", str(exc))
            if spec.identifier != firing.agent_id:
                firing = replace(firing, agent_id=spec.identifier)
            accounting.identifier = spec.identifier
            config = spec.execution
            if config is None:
                return _failure(
                    run_id, "agent_invalid",
                    f"skill '{spec.name}' has no Agents Live execution metadata")
            if firing.timeout is not None and (
                    isinstance(firing.timeout, bool) or firing.timeout <= 0
                    or firing.timeout > (config.overall_timeout or config.timeout or 120)):
                raise ValueError("run --timeout must be positive and cannot raise the overall timeout")
            accounting.transcript_enabled = config.transcript and not firing.no_content_logs
            if firing.origin == "clock":
                schedules = tuple(parse_schedule(item) for item in config.schedules)
                if not any(schedule.matches(instant) for schedule in schedules):
                    candidates = [planned for schedule in schedules
                                  if (planned := schedule.previous(instant)) is not None]
                    accounting.planned_at = max(candidates) if candidates else None
                    accounting.planned_source = "previous-due-minute"
                    return _skip(run_id, "not-due")
                accounting.planned_source = "due-minute"
            lock = _RunLock(root, firing.agent_id)
            if not lock.acquire():
                return _skip(run_id, "already-running")
    except hostruntime.LockBusy as exc:
        accounting.gate_wait_s = getattr(exc, "observation", {}).get("gate_wait_s")
        if firing.origin == "clock":
            return _failure(
                run_id, "runtime_activation_timeout",
                f"scheduled launch could not acquire the activation gate within {timeout:g}s")
        return _skip(run_id, "runtime-activation")
    try:
        budget = claim_budget(
            _budget_path(root), now=accounting.budget_now)
        if not budget.allowed:
            return _skip(run_id, "dispatch-budget")
        selected_runner = runner or runtime.current().child_runner
        try:
            _event_path(root, firing.agent_id).parent.mkdir(parents=True, exist_ok=True)
            accounting.actual_start_at = instant.astimezone(UTC) + timedelta(
                seconds=time.monotonic() - started)
            return _pipeline(spec, firing, selected_runner, run_id, accounting)
        except (agent.DefinitionError, ValueError) as exc:
            return _failure(
                run_id, "agent_invalid", str(exc))
        except OSError as exc:
            return _failure(
                run_id, "cli_crash", str(exc))
        except RuntimeError as exc:
            return _failure(
                run_id, "resource_unavailable", str(exc))
    finally:
        lock.release()


def _pipeline(spec, firing: Firing, runner: ChildRunner, run_id: str, accounting: _Accounting) -> Outcome:
    shape = agent.shape(spec)
    config = spec.execution
    if config is None:
        raise agent.DefinitionError(
            f"skill '{spec.name}' has no Agents Live execution metadata")
    results = {}
    total_timeout = config.overall_timeout or config.timeout or 120
    if firing.timeout is not None:
        total_timeout = firing.timeout
    deadline = time.monotonic() + total_timeout
    absolute_deadline = datetime.fromtimestamp(time.time() + total_timeout, UTC).isoformat()
    post_reserve = min(config.post_timeout, total_timeout / 2) if config.post_on_failure else 0
    agent_deadline = deadline - post_reserve
    request = Request(
        text=firing.instructions,
        changed_files=firing.changed_files,
        options=firing.options,
    )
    if config.schema_version != "1":
        # Every ingress lands here, so the bound holds for adapters and
        # APIs as much as for a typed command line.
        overflow = (
            agent.changed_files_overflow(firing.changed_files)
            or agent.instructions_overflow(firing.instructions)
            or agent.options_overflow(firing.options)
        )
        if overflow is not None:
            return _failure(
                run_id, "invocation_input_overflow", overflow)
    with _run_scratch(spec, run_id, firing.no_content_logs) as scratch:
        with _resource(
            spec, shape.needs_mcp, run_id, scratch, no_content_logs=firing.no_content_logs
        ) as (resource_env, session):
            resource_env = (*resource_env, ("AGENTS_LIVE_DEADLINE", absolute_deadline))
            if session is not None:
                session.seed([("/run/deadline", absolute_deadline)])
            def context(step: Step, **extra) -> StepContext:
                return StepContext(
                    request,
                    resource_env=resource_env,
                    run_id=run_id,
                    origin=firing.origin,
                    scratch=scratch,
                    **extra,
                )

            def snapshot():
                return (
                    session.snapshot(config.result_path)
                    if session is not None and config.result_path is not None
                    else None
                )

            def finish(pipeline_result=None) -> Outcome:
                return _finish(
                    spec, results, run_id,
                    pipeline_result=pipeline_result)

            def execute(step, launch, attempt=1):
                check_run_cancellation()
                remaining = (deadline if step is Step.POST else agent_deadline) - time.monotonic()
                if remaining <= 0:
                    return agent.StepResult(step, False, category="execution_budget_exhausted",
                                            message="overall execution deadline exhausted")
                return _run(spec, step, replace(launch, timeout=min(launch.timeout or remaining, remaining)),
                            runner, run_id=run_id, attempt=attempt, scratch=scratch,
                            accounting=accounting,
                            deadline=deadline if step is Step.POST else agent_deadline,
                            on_child_complete=close_attempt if session is not None and step is Step.AGENT else None)

            if shape.has_pre:
                launch = agent.prepare(spec, Step.PRE, context(Step.PRE))
                results[Step.PRE] = execute(Step.PRE, launch)
                if not results[Step.PRE].ok or results[Step.PRE].skip:
                    if results[Step.PRE].ok:
                        accounting.completion_reason = "preprocessor_skip"
                    if results[Step.PRE].ok and not firing.no_content_logs:
                        completed = results[Step.PRE]
                        record_path = scratch / "pre-completion.jsonl"
                        obs.record(record_path, obs.create(
                            "pre-processor", "success", repository=firing.root,
                            agent=firing.agent_id, run_id=run_id, origin=firing.origin,
                            message="\n".join(part for part in (
                                completed.message.strip(), completed.text.strip()) if part),
                            attributes=(("duration_s", accounting.durations[Step.PRE]),),
                        ))
                        accounting.processor_record = str(record_path)
                    return finish(snapshot())

            if shape.has_agent:
                timeout_retries = 0 if firing.no_retry else config.timeout_retries
                empty_retries = 0 if firing.no_retry else config.empty_retries
                attempt = 0
                while True:
                    check_run_cancellation()
                    attempt += 1
                    if session is not None:
                        session.begin_attempt(attempt)
                    attempt_closed = False
                    def close_attempt():
                        nonlocal attempt_closed
                        if session is not None and not attempt_closed:
                            session.close_attempt()
                            attempt_closed = True
                    try:
                        with contextlib.ExitStack() as attempt_resources:
                            attempt_env = dict(resource_env)
                            if session is not None:
                                attempt_directory = scratch / f"attempt-{attempt}"
                                attempt_resources.callback(_discard_if_empty, attempt_directory)
                                attempt_env.update(attempt_resources.enter_context(_provider_files(
                                    attempt_directory,
                                    agent.provider_artifacts(spec, session.provider_endpoint))))
                                attempt_env["PIPELINE_MCP_TOKEN"] = session.provider_endpoint.token
                            launch = agent.prepare(
                                spec, Step.AGENT,
                                replace(context(Step.AGENT, pre=results.get(Step.PRE), attempt=attempt),
                                        resource_env=tuple(sorted(attempt_env.items()))))
                            result = execute(Step.AGENT, launch, attempt)
                    finally:
                        close_attempt()
                    if accounting.transcript_enabled and result.transcript:
                        transcript = Path(result.transcript)
                        envelope = json.loads(transcript.read_text(encoding="utf-8"))
                        published = snapshot()
                        if published is not None:
                            envelope["pipeline_result"] = {
                                "path": config.result_path, "present": published[0],
                                "value": published[1] if published[0] else None,
                            }
                        envelope["usage"] = dict(result.usage)
                        envelope["attempt"] = attempt
                        _write_json(transcript, envelope)
                    results[Step.AGENT] = result
                    if time.monotonic() >= agent_deadline:
                        break
                    if not result.retryable:
                        break
                    if result.category == "timeout" and timeout_retries:
                        timeout_retries -= 1
                        continue
                    if result.category == "empty_output" and empty_retries:
                        empty_retries -= 1
                        time.sleep(min(2, max(0, agent_deadline - time.monotonic())))
                        continue
                    break
                if not results[Step.AGENT].ok and not config.post_on_failure:
                    return finish(snapshot())

            # Taken before the post-processor runs, because that is what it
            # is handed on stdin.
            published = snapshot()
            if published is not None and published[0]:
                size = len(_snapshot_text(published).encode("utf-8"))
                cap = config.output_max_bytes or agent.port.DEFAULT_OUTPUT_MAX_BYTES
                if size > cap:
                    results[Step.AGENT] = agent.StepResult(
                        Step.AGENT, False, category="agent_output_invalid",
                        message=f"pipeline result is {size} bytes, over the {cap}-byte cap")
                    return finish(published)
            if shape.has_post:
                model_result = results.get(Step.AGENT)
                agent_outcome = (
                    "success" if model_result is None or model_result.ok else
                    "timeout" if model_result.category in {"timeout", "execution_budget_exhausted"} else "error")
                post_env = (
                    ("AGENTS_LIVE_AGENT_OUTCOME", agent_outcome),
                    ("AGENTS_LIVE_RESULT_STATUS", "not_declared" if published is None else "present" if published[0] else "absent"),
                )
                launch = agent.prepare(
                    spec,
                    Step.POST,
                    context(
                        Step.POST,
                        pre=results.get(Step.PRE),
                        agent=results.get(Step.AGENT),
                        result_snapshot=(
                            _snapshot_text(published)
                            if config.mode == "pipeline" else None
                        ),
                    ),
                )
                launch = replace(launch, env=(*launch.env, *post_env),
                                 timeout=min(launch.timeout or config.post_timeout, config.post_timeout)
                                 if model_result is not None and not model_result.ok and config.post_on_failure
                                 else launch.timeout)
                model_result = results.get(Step.AGENT)
                if accounting.transcript_enabled and model_result and model_result.transcript:
                    transcript = Path(model_result.transcript)
                    envelope = json.loads(transcript.read_text(encoding="utf-8"))
                    envelope["postprocessor_input"] = launch.input_text
                    if published is not None:
                        envelope["pipeline_result"] = {
                            "path": config.result_path,
                            "present": published[0],
                            "value": published[1] if published[0] else None,
                        }
                    _write_json(transcript, envelope)
                results[Step.POST] = execute(Step.POST, launch)
            return finish(published)


@contextlib.contextmanager
def _run_scratch(spec, run_id: str, no_content_logs: bool):
    if no_content_logs:
        # Processor control and output files are still needed to complete the run.
        with tempfile.TemporaryDirectory(prefix="agents-live-run-") as directory:
            yield Path(directory)
    else:
        scratch = _scratch(spec, run_id)
        try:
            yield scratch
        finally:
            _discard_if_empty(scratch)


def _scratch(spec, run_id: str) -> Path:
    """Where this run's children may write control, logs, and results."""
    from .obs.retention import mark_active
    from .paths import repo_state_dir
    directory = repo_state_dir(spec.root) / "runs" / spec.name / run_id
    directory.mkdir(parents=True, exist_ok=True)
    mark_active(directory)
    return directory


def _discard_if_empty(scratch: Path) -> None:
    """Leave nothing behind for a run whose children wrote nothing.

    An unused channel should not wait for retention before disappearing.
    """
    from .obs.retention import ACTIVE_MARKER
    with contextlib.suppress(OSError):
        (scratch / ACTIVE_MARKER).unlink(missing_ok=True)
        scratch.rmdir()


def _snapshot_text(published) -> str | None:
    if published is None:
        return None
    present, value = published
    if not present:
        return None
    return value if isinstance(value, str) else json.dumps(value)


def _run(
    spec,
    step: Step,
    launch,
    runner: ChildRunner,
    *,
    run_id: str,
    attempt: int = 1,
    scratch: Path | None = None,
    accounting: _Accounting | None = None,
    deadline: float | None = None,
    on_child_complete: Callable[[], None] | None = None,
):
    started = time.monotonic() if accounting is not None else 0.0
    try:
        return _run_child(
            spec, step, launch, runner, run_id=run_id, attempt=attempt,
            scratch=scratch, accounting=accounting, deadline=deadline,
            on_child_complete=on_child_complete)
    finally:
        if accounting is not None:
            accounting.durations[step] = (
                accounting.durations.get(step, 0.0) + time.monotonic() - started)


def _run_child(
    spec,
    step: Step,
    launch,
    runner: ChildRunner,
    *,
    run_id: str,
    attempt: int,
    scratch: Path | None,
    accounting: _Accounting | None,
    deadline: float | None,
    on_child_complete: Callable[[], None] | None,
):
    environment = os.environ.copy()
    environment.update(launch.env)
    environment.pop("AGENTS_LIVE_CAPTURE_PREFIX", None)
    environment.pop("AGENTS_LIVE_CAPTURE_COMPLETION", None)
    no_content_logs = accounting is not None and accounting.no_content_logs
    if no_content_logs:
        for key in ("AGENTS_LIVE_LOG_FILE", "AGENTS_LIVE_LOG"):
            if key in environment:
                environment[key] = os.devnull
    if step is Step.AGENT and launch.provider == "claude":
        environment["AGENTS_LIVE_CAPTURE_COMPLETION"] = "1"
    timeout = launch.timeout
    if timeout is not None:
        step_deadline = time.monotonic() + timeout
        deadline = min(deadline, step_deadline) if deadline is not None else step_deadline
    probe_s = 0.0
    if step is Step.AGENT and launch.provider:
        from .agent.providers import get as get_provider
        cli = get_provider(launch.provider).cli
        if cli.minimum_version is not None:
            remaining = deadline - time.monotonic() if deadline is not None else 30
            if remaining <= 0:
                return agent.StepResult(step, False, category="execution_budget_exhausted",
                                        message="overall execution deadline exhausted")
            probe_started = time.monotonic()
            probe = runner.run_child(
                (launch.argv[0], *cli.probe_argv),
                cwd=launch.cwd,
                env=environment,
                timeout=min(remaining, 30),
            )
            probe_s = time.monotonic() - probe_started
            if probe.timed_out:
                return agent.StepResult(
                    step, False, retryable=True, category="timeout",
                    message="provider version probe timed out")
            error = cli.version_error(
                probe.stdout if probe.returncode == 0 else "")
            if error:
                return agent.StepResult(
                    step, False, category="cli_version_unsupported", message=error)
            if timeout is not None:
                timeout -= probe_s
                if timeout <= 0:
                    return agent.StepResult(
                        step, False, retryable=True, category="timeout",
                        message="provider version probe exhausted the agent timeout")
    attempt_record = None
    if step is Step.AGENT and accounting is not None:
        attempt_record = {
            "attempt": attempt, "provider": launch.provider,
            "status": "failed", "usage": (), "transcript": None,
            "probe_s": probe_s, "timeout_s": timeout,
        }
    capture_prefix = None
    write_transcript = (not no_content_logs and step is Step.AGENT
                        and spec.execution is not None and spec.execution.transcript)
    if write_transcript and scratch is not None:
        capture_prefix = str(scratch / f"attempt-{attempt}")
        environment["AGENTS_LIVE_CAPTURE_PREFIX"] = capture_prefix
        pending = runtime.ChildResult(launch.argv, 0, "", "")
        _write_transcript(spec, run_id, attempt, launch, pending, None,
                          finalized=False, capture_prefix=capture_prefix)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        # Clamp so float rounding in the deadline arithmetic never exceeds the step timeout.
        timeout = remaining if timeout is None else min(timeout, remaining)
        if timeout <= 0:
            transcript = (_write_transcript(spec, run_id, attempt, launch, pending, None)
                          if capture_prefix is not None else None)
            return agent.StepResult(step, False, category="execution_budget_exhausted",
                                    message="overall execution deadline exhausted",
                                    transcript=str(transcript) if transcript is not None else None)
    if attempt_record is not None:
        attempt_record["timeout_s"] = timeout
        accounting.attempts.append(attempt_record)
    started = time.monotonic() if attempt_record is not None else 0.0
    try:
        raw = runner.run_child(
            launch.argv,
            cwd=launch.cwd,
            env=environment,
            input_text=launch.input_text,
            timeout=timeout,
            use_pty=launch.use_pty,
        )
    finally:
        if on_child_complete is not None:
            on_child_complete()
        if attempt_record is not None:
            attempt_record["duration_s"] = time.monotonic() - started
    parse_started = time.monotonic() if attempt_record is not None else 0.0
    if no_content_logs and attempt_record is not None:
        attempt_record["exit_code"] = raw.returncode
    interpreted = agent.interpret(
        spec,
        step,
        launch,
        RawOutput(raw.returncode, raw.stdout, raw.stderr, raw.timed_out, raw.output_limited,
              raw.completion_stdout, raw.completion_limited),
        _signals(spec, step, scratch),
    )
    if no_content_logs:
        interpreted = replace(interpreted, transcript=None)
    if attempt_record is not None:
        attempt_record.update(
            status="success" if interpreted.ok else "failed",
            category=(_safe_category(interpreted.category) if no_content_logs
                      else interpreted.category),
            usage=interpreted.usage,
            transcript=interpreted.transcript,
            cleanup_s=raw.cleanup_s,
            parse_s=time.monotonic() - parse_started,
        )
    remaining = deadline - time.monotonic() if deadline is not None else 60
    if (
        remaining > 0
        and not raw.timed_out
        and not interpreted.ok
        and interpreted.category in {
            "pre_processor_crash", "post_processor_crash"}
    ):
        try:
            from .cli import processor_check
            diagnosis = processor_check.diagnose(
                Path(launch.cwd or spec.root),
                Path(launch.argv[-1]),
                f"{raw.stderr}\n{raw.stdout}",
                timeout=min(60, remaining),
            )
        except (OSError, ValueError):
            diagnosis = None
        if diagnosis:
            interpreted = replace(
                interpreted,
                message=f"{interpreted.message}\n{diagnosis}",
            )
    if write_transcript:
        persistence_started = time.monotonic()
        transcript = _write_transcript(
            spec, run_id, attempt, launch, raw, interpreted.transcript)
        interpreted = replace(interpreted, transcript=str(transcript))
        if attempt_record is not None:
            attempt_record["transcript"] = str(transcript)
            attempt_record["persistence_s"] = time.monotonic() - persistence_started
        if capture_prefix:
            for suffix in (".stdout", ".stderr"):
                Path(capture_prefix + suffix).unlink(missing_ok=True)
    return interpreted


def _signals(spec, step: Step, scratch: Path | None) -> agent.StepSignals:
    """What the step wrote to a channel other than its streams.

    A malformed control file is ignored rather than fatal: it is an
    instruction the step failed to give, and the exit code already said
    whether the step succeeded.
    """
    if scratch is None or step not in {Step.PRE, Step.POST}:
        return agent.StepSignals()
    if spec.execution is not None and spec.execution.schema_version == "1":
        return agent.StepSignals()
    files = agent.step_files(scratch, step)
    control = None
    try:
        parsed = json.loads(files.control.read_text(encoding="utf-8"))
        control = parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        control = None
    output = None
    try:
        output = files.output.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeError):
        output = None
    return agent.StepSignals(control, output)


def _write_transcript(spec, run_id: str, attempt: int, launch, raw, provider_ref,
                      *, finalized: bool = True, capture_prefix: str | None = None):
    from .paths import repo_state_dir
    directory = repo_state_dir(spec.root) / "runs" / spec.name
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{run_id}-agent-{attempt}.json"
    _write_json(destination, {
        "run_id": run_id,
        "agent": spec.name,
        "attempt": attempt,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "finalized": finalized,
        "capture_prefix": capture_prefix,
        "argv": list(raw.argv),
        "prompt": launch.prompt,
        "provider": launch.provider,
        "model": spec.execution.selector.model if spec.execution else None,
        "effort": spec.execution.selector.effort if spec.execution else None,
        "provider_transcript": provider_ref,
        "returncode": raw.returncode,
        "stderr": raw.stderr,
        "stdout": raw.stdout,
        "timed_out": raw.timed_out,
        "diagnostic_retention": "limited" if raw.output_limited else "complete" if finalized else "in_progress",
        "stdout_bytes": raw.stdout_bytes,
        "stderr_bytes": raw.stderr_bytes,
        "diagnostic_limit": raw.diagnostic_limit,
        "completion_limit": raw.completion_limit,
        "completion_retention": "limited" if raw.completion_limited else "complete" if raw.completion_stdout is not None else "not_selected",
        "diagnostic_strategy": "prefix_tail" if raw.output_limited else "complete",
        "cleanup_s": raw.cleanup_s,
    })
    return destination


def _write_json(destination: Path, payload: object) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.stem}.", text=True)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _finish(
    spec,
    results,
    run_id: str,
    *,
    pipeline_result: tuple[bool, object] | None = None,
) -> Outcome:
    result = replace(agent.outcome(spec, results), run_id=run_id)
    if pipeline_result is not None:
        present, value = pipeline_result
        result = replace(
            result,
            structured=value if present else None,
            result_status="published" if present else "not_published",
        )
    return result


def _recorded(result: Outcome) -> str:
    """What the run produced, for the durable record.

    A scheduled run is invoked with --quiet and its streams go nowhere, so
    anything not recorded here is lost. Bounded because this is a log line,
    not the artifact.
    """
    parts = [part for part in (result.message.strip(), result.text.strip()) if part]
    joined = "\n".join(parts)
    if len(joined) <= _RECORDED_MAX_CHARS:
        return joined
    return joined[:_RECORDED_MAX_CHARS] + "... (truncated)"


def _failure_summary(result: Outcome) -> str:
    """Concise single-line failure summary without model output or prompts."""
    raw = " ".join(result.message.split())
    if not raw:
        raw = result.category or result.status
    if len(raw) <= _SINK_SUMMARY_MAX_CHARS:
        return raw
    return raw[:_SINK_SUMMARY_MAX_CHARS - 3] + "..."


def _safe_category(category: str | None) -> str | None:
    if category is None:
        return None
    # A provider plugin can supply a category derived from its output.
    return category if isinstance(category, str) and category in _SAFE_ERROR_CATEGORIES else "agent_error"


def _logged_category(firing: Firing, result: Outcome) -> str | None:
    return _safe_category(result.category) if firing.no_content_logs else result.category


def _correlation(firing: Firing) -> tuple[tuple[str, str], ...]:
    fields = []
    if firing.correlation_id is not None:
        fields.append(("correlation_id", firing.correlation_id))
    if firing.no_content_logs and firing.subscription_key:
        fields.append(("subscription_key", firing.subscription_key))
    return tuple(fields)


def _notify_failure_sink(
    root: Path,
    *,
    agent_id: str,
    firing: Firing,
    result: Outcome,
    duration_s: float,
) -> None:
    """Append one compact JSONL failure record to the configured sink, if any.

    Sink configuration and I/O errors are logged locally and never affect
    dispatch completion.
    """
    try:
        sink = paths.failure_sink(root)
        if sink is None:
            return
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "repo": firing.root,
            "agent": agent_id,
            "run_id": result.run_id,
            "trigger": firing.origin,
            "status": result.status,
            "category": _logged_category(firing, result),
            "exit_code": result.exit_code,
            "duration_s": round(duration_s, 3),
            **dict(_correlation(firing)),
        }
        if firing.no_content_logs:
            record["no_content_logs"] = True
        else:
            record["summary"] = _failure_summary(result)
        sink.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(record, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        append_event(sink, payload)
    except Exception as exc:
        with contextlib.suppress(Exception):
            obs.record(_event_path(root, agent_id), obs.create(
                "failure-sink", "failed",
                repository=firing.root, agent=agent_id,
                run_id=result.run_id or "", origin=firing.origin,
                category="notification_sink_error",
                message="" if firing.no_content_logs else f"failed to write failure sink: {exc}",
            ), no_content_logs=firing.no_content_logs)


def _skip(run_id: str, reason: str) -> Outcome:
    return Outcome(True, "skipped", message=reason, run_id=run_id)


def _failure(
    run_id: str,
    category: str,
    message: str,
) -> Outcome:
    return Outcome(
        False, "failed", category=category, message=message, run_id=run_id)


def _firing_attributes(firing: Firing) -> tuple[tuple[str, object], ...]:
    attributes: list[tuple[str, object]] = list(_correlation(firing))
    if firing.no_content_logs:
        attributes.append(("no_content_logs", True))
    if firing.origin == "watch":
        attributes.append(("matched_path_count", len(firing.changed_files)))
        if firing.debounce_ms is not None:
            attributes.append(("watch_debounce_ms", firing.debounce_ms))
    return tuple(attributes)


@contextlib.contextmanager
def _resource(spec, needed: bool, run_id: str, scratch: Path, *, no_content_logs: bool = False):
    """Everything one run needs on disk or on a port, and its cleanup.

    The pipeline server comes up first so a provider can describe how it
    would reach it; the provider's own files are materialized after and
    removed before the server goes away.
    """
    environment: dict[str, str] = {}
    pipeline_session = None
    endpoint = None
    config = spec.execution
    with contextlib.ExitStack() as stack:
        if needed:
            from .paths import repo_state_dir
            from .pipeline import pipeline_runtime
            log = (
                repo_state_dir(spec.root)
                / "runs"
                / spec.name
                / f"{run_id}-pipeline.jsonl"
            )
            pipeline_session = stack.enter_context(pipeline_runtime(
                log,
                seed_puts=list(spec.pipeline_puts),
                run_id=run_id,
                no_content_logs=no_content_logs,
            ))
            environment.update(pipeline_session)
            endpoint = pipeline_session.endpoint
        if config is not None and pipeline_session is None:
            environment.update(stack.enter_context(_provider_files(
                scratch, agent.provider_artifacts(spec, endpoint))))
        yield tuple(sorted(environment.items())), pipeline_session


@contextlib.contextmanager
def _provider_files(scratch: Path, artifacts):
    """Create what the provider asked for, bind it, and take it away.

    The provider names the files and their permissions; where they live
    and how long they live is dispatch's to decide, so a provider never
    holds a path outside the run it belongs to.
    """
    owned = (scratch / PROVIDER_DIRECTORY).resolve()
    environment: dict[str, str] = {}
    # Resolve every path before creating anything, so a run that asks for
    # somewhere it does not own writes nothing at all.
    placed = tuple(
        (artifact, _artifact_path(owned, artifact.relative_path))
        for artifact in artifacts)
    try:
        owned.mkdir(parents=True, exist_ok=True)
        owned.chmod(0o700)
        for artifact, target in placed:
            if artifact.kind == "directory":
                target.mkdir(parents=True, exist_ok=True)
                target.chmod(artifact.mode)
            elif artifact.kind == "file":
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    artifact.mode,
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(artifact.text or "")
                target.chmod(artifact.mode)
            else:
                raise ValueError(
                    f"unknown provider run artifact kind: {artifact.kind}")
            for name in artifact.env:
                environment[name] = str(target)
        yield environment
    finally:
        shutil.rmtree(owned, ignore_errors=True)


def _artifact_path(owned: Path, relative: str) -> Path:
    """Where an artifact lands, refusing anything outside the run."""
    candidate = Path(relative)
    target = (owned / candidate).resolve()
    if candidate.is_absolute() or not target.is_relative_to(owned):
        raise ValueError(
            f"provider run artifact escapes the run directory: {relative}")
    return target


def _event_path(root: Path, agent_id: str) -> Path:
    from .paths import repo_state_dir
    return repo_state_dir(root) / "logs" / f"{agent_id}.jsonl"


def _budget_path(root: Path) -> Path:
    from .paths import repo_state_dir
    return repo_state_dir(root) / "dispatch-budget.json"


class _RunLock:
    def __init__(self, root: Path, key: str) -> None:
        from .paths import repo_state_dir
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in key)
        self.path = repo_state_dir(root) / "locks" / f"{safe}.lock"
        self._owned = False
        self._hold = None

    def acquire(self) -> bool:
        started = time.monotonic()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self._stale():
            self.path.unlink(missing_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            json.dump({"pid": os.getpid(), "created": time.time()}, stream)
        self._owned = True
        self._hold = timing.acquired(self.path, "agent-run", started)
        return True

    def _stale(self) -> bool:
        try:
            value = json.loads(self.path.read_text(encoding="ascii"))
            pid = int(value["pid"])
            if pid <= 0:
                return True
            return not pid_exists(pid)
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            # An unreadable lock names no owner to wait for, so age is the
            # only evidence left. Without this the agent never runs again.
            return self._older_than(_LOCK_MAX_AGE_SECONDS)

    def _older_than(self, seconds: float) -> bool:
        try:
            return (time.time() - self.path.stat().st_mtime) > seconds
        except OSError:
            return False

    def release(self) -> None:
        if self._owned:
            try:
                self.path.unlink(missing_ok=True)
            finally:
                self._owned = False
                if self._hold is not None:
                    self._hold.finish()
