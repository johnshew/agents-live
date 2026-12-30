"""Pytest integration tests for board_watch.py + Plane 1 encrypted AgentBus."""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from tools import board_watch as bw
from tools.bus.bus import AgentBus
from tools.bus.crypto import decode_key, generate_key
from tools.bus.transport import InMemoryTransport


def _pilot(tmp_path, **kwargs):
    path = tmp_path / "pilot.json"
    if not path.exists():
        bw.save_state(path, {"last_comment_id": 1, "etag": '"seed"'})
    out = io.StringIO()
    options = dict(
        repo="owner/repo", issue=426, state_path=path, ignore_prefixes=(),
        interval=1, max_seconds=2, once=False, seed_id=None, timer_wake=True,
        fetcher=lambda *a, **kw: bw.FetchResult(304, '"seed"', []),
        token_provider=lambda: "tok", out=out,
    )
    rc = bw.run_watcher(**(options | kwargs))
    return rc, out.getvalue(), bw.load_state(path)


def test_nats_wins_after_direct_voip_batch_consumed_before_thread_returns(tmp_path, monkeypatch):
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    publisher = AgentBus(transport, key)
    checkpoint = tmp_path / "bus-state.json"
    consumed = threading.Event()
    released = threading.Event()
    ready = threading.Event()

    class DirectBus(AgentBus):
        def replay(self, *args, **kwargs):
            batch = super().replay(*args, **kwargs)
            ready.set()
            return batch

    def factory():
        return DirectBus(transport, key, state_path=checkpoint)

    class DelayedRead(bw.AzureBusWakeListener):
        def wait(self, timeout):
            assert ready.wait(3)
            publisher.publish("board", {"source": "voipms", "type": "sms"})
            batch = super().wait(timeout)
            assert len(batch) == 1
            consumed.set()
            # Hold the already-dequeued result until the NATS winner interrupts us.
            assert released.wait(3)
            return batch

        def close(self):
            released.set()
            super().close()

    async def nats_winner(*args):
        assert await asyncio.to_thread(consumed.wait, 3)
        return "knav-phone"

    monkeypatch.setattr(bw, "_next_nats_wake", nats_winner)
    listener = DelayedRead(topic="board", bus_factory=factory)
    rc, first, _ = _pilot(tmp_path, bus_listener=listener, nats_subjects=("knav-phone",),
                          interval=600, max_seconds=600)
    assert rc == 1 and consumed.is_set() and released.is_set()
    assert first.splitlines() == ["NATS knav-phone", "BUS voipms"]

    # A fresh marker proves replay ran on re-arm and skipped the consumed hint.
    publisher.publish("board", {"source": "remote", "type": "wake"})
    again = bw.AzureBusWakeListener(topic="board", bus_factory=factory)
    rc, second, _ = _pilot(tmp_path, bus_listener=again, interval=600, max_seconds=3)
    assert rc == 1 and second == "BUS remote\n"


def test_jetstream_interrupts_bus_wait_and_timer(tmp_path, monkeypatch):
    pytest.importorskip("nats")
    client = mock.Mock()
    client.close = mock.AsyncMock()
    bus = bw.AzureBusWakeListener(topic="board", bus_factory=mock.Mock)
    subjects = []

    async def subscribe(subject, **opts):
        assert opts["deliver_policy"] == "new" and opts["headers_only"]
        subjects.append(subject)
        if subject == "knav-phone":
            await opts["cb"](mock.Mock(subject=subject, data=b"private"))

    client.jetstream.return_value.subscribe = subscribe
    connect = mock.AsyncMock(return_value=client)
    monkeypatch.setattr("nats.connect", connect)
    args = bw.parse_args(["--nats-subject", "daemon", "--nats-subject", "knav-phone"])
    rc, output, state = _pilot(tmp_path, bus_listener=bus, nats_subjects=tuple(args.nats_subject))
    assert subjects == ["daemon", "knav-phone"]
    assert (rc, output, state["last_wake_source"]) == (1, "NATS knav-phone\n", "nats")
    client.close.assert_awaited_once()


@pytest.mark.parametrize("source,kind", [("graph", "change"), ("github", "change"),
                                          ("voipms", "sms"), ("remote", "wake")])
def test_bus_hint_replay_wins_over_nats_and_timer(tmp_path, monkeypatch, source, kind):
    transport = InMemoryTransport()
    key, hint_key = generate_key(), generate_key()
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_KEY", hint_key)
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_TOPIC", "pilot.hints")
    topic = "board" if source == "remote" else "pilot.hints"
    AgentBus(transport, decode_key(key if source == "remote" else hint_key)).publish(
        topic, {"source": source, "type": kind, "id": "opaque", "ts": bw.utc_now()}
    )
    listener = bw.AzureBusWakeListener(
        topic="board", bus_factory=lambda: AgentBus(
            transport, decode_key(key), receive_keys_by_topic={"pilot.hints": decode_key(hint_key)}
        ),
    )
    async def quiet(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(bw, "_next_nats_wake", quiet)
    rc, output, state = _pilot(tmp_path, bus_listener=listener, nats_subjects=("daemon",))
    assert (rc, output, state["last_wake_source"]) == (1, f"BUS {source}\n", "bus")


def test_push_failures_preserve_conditional_poll_and_timer(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bw, "_next_nats_wake", mock.AsyncMock(side_effect=ImportError("private")))
    bus = mock.Mock(topic="board")
    bus.drain_pending.return_value = []
    bus.wait.side_effect = bw.BusFallbackError("disconnected")
    fetch = mock.Mock(return_value=bw.FetchResult(304, '"seed"', []))
    rc, output, state = _pilot(tmp_path, interval=0.05, bus_listener=bus,
                               fetcher=fetch, nats_subjects=("daemon",))
    assert (rc, output, state["bus_status"]) == (1, "TIMER\n", "fallback_poll")
    assert fetch.call_count == 2 and fetch.call_args.kwargs["etag"] == '"seed"'
    err = capsys.readouterr().err
    assert "NATS unavailable" in err and "private" not in err


def test_bus_disconnect_does_not_disable_nats(tmp_path, monkeypatch):
    bus = mock.Mock(topic="board")
    bus.drain_pending.return_value = []
    bus.wait.side_effect = bw.BusFallbackError("disconnected")

    async def after_disconnect(*args):
        while not bus.close.called:
            await asyncio.sleep(0.01)
        return "daemon"

    monkeypatch.setattr(bw, "_next_nats_wake", after_disconnect)
    rc, output, state = _pilot(tmp_path, bus_listener=bus, nats_subjects=("daemon",))
    assert (rc, output, state["bus_status"]) == (1, "NATS daemon\n", "fallback_poll")


def test_nats_failure_does_not_disable_bus(tmp_path, monkeypatch):
    monkeypatch.setattr(bw, "_next_nats_wake", mock.AsyncMock(side_effect=OSError()))
    bus = mock.Mock(topic="board", spec=["start", "wait", "close"])
    bus.wait.return_value = [{"source": "remote", "type": "wake"}]
    rc, output, _ = _pilot(tmp_path, bus_listener=bus, nats_subjects=("daemon",))
    assert (rc, output) == (1, "BUS remote\n")


def test_timer_opt_in_and_legacy_quiet_window(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_NATS_SUBJECTS", "a, b")
    assert bw.parse_args([]).nats_subject == ["a", "b"]
    assert bw.parse_args(["--nats-subject", "c"]).nats_subject == ["c"]
    clock = [0]
    def advance(seconds):
        clock[0] += seconds
    for enabled in (True, False):
        rc, output, _ = _pilot(tmp_path, timer_wake=enabled, interval=600, max_seconds=600,
                               clock_fn=lambda: clock[0], sleep_fn=advance)
        assert (rc, output) == ((1, "TIMER\n") if enabled else (0, ""))


def test_board_poll_wins_without_waiting_for_push(tmp_path):
    fetch = mock.Mock(return_value=bw.FetchResult(200, '"next"', [_comment(2, "hello")]))
    rc, output, _ = _pilot(tmp_path, fetcher=fetch, nats_subjects=("daemon",))
    assert rc == 1 and output.startswith("BOARD 2 ")


def _comment(cid: int, body: str, *, created: str = "2026-12-18T12:01:00Z", updated: str | None = None) -> dict:
    return {
        "id": cid,
        "body": body,
        "created_at": created,
        "updated_at": updated or created,
    }


def test_encrypted_bus_wake_end_to_end_and_poll_dedup(tmp_path: Path) -> None:
    """Real AES-256-GCM publish_board_wake -> AzureBusWakeListener -> run_watcher, then poll dedup."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = bw.default_bus_topic("owner/repo", 1)

    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(state_path, {"last_comment_id": 200, "since": "2026-12-18T12:00:00Z"})

    listener = bw.AzureBusWakeListener(
        topic=topic,
        state_path=state_path,
        bus_factory=lambda: AgentBus(transport, key, state_path=tmp_path / "bus-state.json"),
    )

    def _publisher() -> None:
        time.sleep(0.05)
        published = bw.publish_board_wake(
            repo="owner/repo",
            issue=1,
            sender="host-secondary",
            comment_id=201,
            created_at="2026-12-18T12:01:00Z",
            first_line="[worker @ copilot | host-secondary | s-22222222] HANDOFF (TO: cos): done",
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert published is True

    pub_thread = threading.Thread(target=_publisher, daemon=True)
    pub_thread.start()

    sleeps: list[float] = []
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="owner/repo",
        issue=1,
        state_path=state_path,
        ignore_prefixes=(),
        interval=60,
        max_seconds=30,
        once=False,
        seed_id=None,
        fetcher=lambda *a, **kw: bw.FetchResult(304, '"e1"', []),
        token_provider=lambda: "tok",
        sleep_fn=sleeps.append,
        now_fn=lambda: "2026-12-18T12:01:01Z",
        out=out,
        only_to=("cos",),
        ignore_sessions=("s-11111111",),
        bus_listener=listener,
    )
    pub_thread.join(timeout=2.0)

    assert rc == 1
    assert sleeps == []
    assert out.getvalue().strip() == (
        "BOARD 201 2026-12-18T12:01:00Z "
        "[worker @ copilot | host-secondary | s-22222222] HANDOFF (TO: cos): done"
    )

    # Next GitHub fallback poll sees comment 201 and does NOT emit it a second time.
    out2 = io.StringIO()
    rc2 = bw.run_watcher(
        repo="owner/repo",
        issue=1,
        state_path=state_path,
        ignore_prefixes=(),
        interval=60,
        max_seconds=30,
        once=True,
        seed_id=None,
        fetcher=lambda *a, **kw: bw.FetchResult(
            200,
            '"e2"',
            [
                _comment(
                    201,
                    "[worker @ copilot | host-secondary | s-22222222] HANDOFF (TO: cos): done",
                )
            ],
        ),
        token_provider=lambda: "tok",
        now_fn=lambda: "2026-12-18T12:01:30Z",
        out=out2,
        only_to=("cos",),
        ignore_sessions=("s-11111111",),
    )
    assert rc2 == 0
    assert out2.getvalue() == ""
    saved = bw.load_state(state_path)
    assert saved is not None
    assert saved["last_comment_id"] == 201


def test_azure_bus_listener_disconnect_triggers_automatic_poll_fallback(tmp_path: Path) -> None:
    """When AgentBus.subscribe raises mid-run, AzureBusWakeListener falls back to GitHub polling."""

    class _FailingBus:
        def subscribe(self, topics, handler, *, catch_up=True, stop_event=None):
            time.sleep(0.02)
            raise ConnectionError("WebSocket closed unexpectedly")

        def close(self) -> None:
            pass

    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(state_path, {"last_comment_id": 300, "since": "2026-12-18T12:00:00Z"})

    listener = bw.AzureBusWakeListener(
        topic="board.owner.repo.1",
        state_path=state_path,
        bus_factory=_FailingBus,
    )
    polls = iter(
        [
            bw.FetchResult(304, '"e1"', []),
            bw.FetchResult(
                200,
                '"e2"',
                [_comment(301, "[aspire @ copilot] STATUS (TO: cos): caught by fallback")],
            ),
        ]
    )
    sleeps: list[float] = []
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="owner/repo",
        issue=1,
        state_path=state_path,
        ignore_prefixes=(),
        interval=15,
        max_seconds=60,
        once=False,
        seed_id=None,
        fetcher=lambda *a, **kw: next(polls),
        token_provider=lambda: "tok",
        sleep_fn=sleeps.append,
        now_fn=lambda: "2026-12-18T12:01:00Z",
        out=out,
        bus_listener=listener,
    )
    assert rc == 1
    assert len(sleeps) == 1
    assert listener.last_error == "ConnectionError"
    assert "BOARD 301 " in out.getvalue()
    assert "ERROR" not in out.getvalue()


def test_publish_board_wake_best_effort_when_unconfigured_or_failing() -> None:
    with mock.patch.dict(os.environ, {}, clear=True):
        assert bw.publish_board_wake(comment_id=1, first_line="[a @ b] STATUS: hi") is False

    class _BrokenBus:
        def publish(self, *args, **kwargs):
            raise RuntimeError("network down")

        def close(self) -> None:
            pass

    assert (
        bw.publish_board_wake(
            comment_id=1,
            first_line="[a @ b] STATUS: hi",
            bus_factory=_BrokenBus,
        )
        is False
    )


def test_no_bus_cli_flag_disables_bus_even_when_env_configured() -> None:
    args = bw.parse_args(["--no-bus", "--bus-topic", "board.custom"])
    assert args.no_bus is True
    assert args.bus_topic == "board.custom"


def test_build_default_agent_bus_loads_key_from_agent_bus_key_file(tmp_path: Path) -> None:
    """AGENT_BUS_KEY_FILE-only startup loads and strips the key without AGENT_BUS_KEY."""
    key_b64 = generate_key()
    key_file = tmp_path / "bus.key"
    key_file.write_text(f"  {key_b64}  \n", encoding="utf-8")
    state_path = tmp_path / "board-watch-state.json"

    env = {
        "AGENT_BUS_API_URL": "https://example.azurewebsites.net/api",
        "AGENT_BUS_TOKEN": "tok-123",
        "AGENT_BUS_KEY_FILE": str(key_file),
    }
    with mock.patch.dict(os.environ, env, clear=True):
        assert bw.is_bus_configured() is True
        bus = bw._build_default_agent_bus(state_path=state_path)
        assert bus is not None
        assert bus._key == decode_key(key_b64)
        bus.close()


def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_persistent_bus_spool_delivers_burst_across_watcher_restarts_with_zero_poll_fallback(
    tmp_path: Path,
) -> None:
    """Burst replies published while board_watch.py exits and restarts all arrive via source=bus."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = bw.default_bus_topic("owner/repo", 1)

    state_path = tmp_path / "board-watch-state.json"
    timing_log = tmp_path / "board-timing.jsonl"
    bw.save_state(state_path, {"last_comment_id": 500, "since": "2026-12-21T10:00:00Z"})

    daemon_stop = threading.Event()
    daemon_thread = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(
                transport, key, state_path=tmp_path / "bus-state.json"
            ),
            "stop_event": daemon_stop,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    daemon_thread.start()

    try:
        status_path = bw.bus_spool_status_path(state_path)
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected"
        )

        def _publish_reply(cid: int, role: str) -> None:
            now_iso = bw.utc_now_ms()
            ok = bw.publish_board_wake(
                repo="owner/repo",
                issue=1,
                sender=f"{role}-host",
                comment_id=cid,
                created_at=now_iso,
                first_line=f"[{role} @ copilot | host-11112222 | s-22222222] STATUS (TO: cos): reply {cid}",
                body=f"[{role} @ copilot | host-11112222 | s-22222222] STATUS (TO: cos): reply {cid}\nAll good.",
                topic=topic,
                bus_factory=lambda: AgentBus(transport, key),
            )
            assert ok is True

        def _make_spool_listener() -> bw.SpoolBusWakeListener:
            saved = bw.load_state(state_path) or {}
            return bw.SpoolBusWakeListener(
                topic=topic,
                state_path=state_path,
                initial_offset=int(saved.get("bus_spool_offset") or 0),
                initial_spool_id=int(saved.get("bus_spool_last_id") or 0),
                daemon_starter=lambda **kw: (True, None),
                poll_interval=0.01,
            )

        # Watcher run #1: receives reply 501 live over the persistent spool and exits 1.
        poll_calls_run1 = 0

        def _fetcher_run1(*a, **kw):
            nonlocal poll_calls_run1
            poll_calls_run1 += 1
            return bw.FetchResult(304, '"e1"', [])

        pub1 = threading.Thread(
            target=lambda: (time.sleep(0.05), _publish_reply(501, "alpha")),
            daemon=True,
        )
        pub1.start()
        out1 = io.StringIO()
        rc1 = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=False,
            seed_id=None,
            fetcher=_fetcher_run1,
            token_provider=lambda: "tok",
            out=out1,
            only_to=("cos",),
            ignore_sessions=("s-11111111",),
            bus_listener=_make_spool_listener(),
            timing_log=timing_log,
        )
        pub1.join(timeout=2.0)
        assert rc1 == 1
        assert "BOARD 501 " in out1.getvalue()
        assert "source=bus" in out1.getvalue()

        # Simulate watcher restart blind window: NO board_watch.py is running while
        # burst replies 502, 503, 504 arrive spaced apart.
        for cid, role in ((502, "beta"), (503, "gamma"), (504, "delta")):
            time.sleep(0.06)
            _publish_reply(cid, role)

        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 4
        )

        # Watcher run #2: restarts and MUST drain 502, 503, 504 from the spool
        # BEFORE any GitHub poll (zero poll fallback!).
        poll_calls_run2 = 0

        def _fetcher_must_not_run(*a, **kw):
            nonlocal poll_calls_run2
            poll_calls_run2 += 1
            raise AssertionError("GitHub poll must not run while unread bus spool events exist")

        out2 = io.StringIO()
        rc2 = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=False,
            seed_id=None,
            fetcher=_fetcher_must_not_run,
            token_provider=lambda: "tok",
            out=out2,
            only_to=("cos",),
            ignore_sessions=("s-11111111",),
            bus_listener=_make_spool_listener(),
            timing_log=timing_log,
        )
        assert rc2 == 1
        assert poll_calls_run2 == 0
        text2 = out2.getvalue()
        for cid in (502, 503, 504):
            assert f"BOARD {cid} " in text2
        assert "source=poll" not in text2

        # Watcher run #3: spool is now caught up; reply 505 arrives live while waiting.
        pub5 = threading.Thread(
            target=lambda: (time.sleep(0.05), _publish_reply(505, "epsilon")),
            daemon=True,
        )
        pub5.start()
        out3 = io.StringIO()
        rc3 = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=False,
            seed_id=None,
            fetcher=lambda *a, **kw: bw.FetchResult(304, '"e2"', []),
            token_provider=lambda: "tok",
            out=out3,
            only_to=("cos",),
            ignore_sessions=("s-11111111",),
            bus_listener=_make_spool_listener(),
            timing_log=timing_log,
        )
        pub5.join(timeout=2.0)
        assert rc3 == 1
        assert "BOARD 505 " in out3.getvalue()
        assert "source=bus" in out3.getvalue()

        # Verify timing log proves all 5 replies arrived via source=bus with sub-second
        # bus receipt latency and zero polling fallback.
        records = [
            json.loads(line)
            for line in timing_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [r["comment_id"] for r in records] == [501, 502, 503, 504, 505]
        for rec in records:
            assert rec["source"] == "bus"
            assert isinstance(rec.get("bus_received_utc"), str)
            assert rec.get("bus_receipt_latency_ms") is not None
            assert rec["bus_receipt_latency_ms"] < 1000

        # Subsequent GitHub poll seeing all 5 comments produces zero duplicates.
        out_poll = io.StringIO()
        rc_poll = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=True,
            seed_id=None,
            fetcher=lambda *a, **kw: bw.FetchResult(
                200,
                '"e3"',
                [
                    _comment(
                        cid,
                        f"[r @ copilot | host-11112222 | s-22222222] STATUS (TO: cos): reply {cid}",
                    )
                    for cid in (501, 502, 503, 504, 505)
                ],
            ),
            token_provider=lambda: "tok",
            out=out_poll,
            only_to=("cos",),
            ignore_sessions=("s-11111111",),
        )
        assert rc_poll == 0
        assert out_poll.getvalue() == ""
        saved = bw.load_state(state_path)
        assert saved is not None
        assert saved["last_comment_id"] == 505
        assert saved["bus_wake_count"] >= 3
        assert saved["poll_wake_count"] == 0
    finally:
        daemon_stop.set()
        daemon_thread.join(timeout=3.0)


def test_bus_spool_daemon_single_instance_locking_and_topic_check(tmp_path: Path) -> None:
    """Only one spool daemon holds the lock; ensure_bus_spool_daemon reuses live owner."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"

    stop_ev = threading.Event()
    t1 = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(transport, key),
            "stop_event": stop_ev,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    t1.start()
    try:
        status_path = bw.bus_spool_status_path(state_path)
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected"
        )

        # A second daemon on the same state_path exits 0 immediately without calling bus_factory.
        second_bus_called = False

        def _should_not_build():
            nonlocal second_bus_called
            second_bus_called = True
            return AgentBus(transport, key)

        rc_dup = bw.run_bus_spool_daemon(
            state_path=state_path,
            topic=topic,
            idle_seconds=0,
            bus_factory=_should_not_build,
        )
        assert rc_dup == 0
        assert second_bus_called is False

        # ensure_bus_spool_daemon reuses the live daemon without spawning a subprocess.
        popen_calls: list[object] = []
        ok, err = bw.ensure_bus_spool_daemon(
            state_path=state_path,
            topic=topic,
            popen_fn=lambda *a, **kw: popen_calls.append(a),
        )
        assert ok is True
        assert err is None
        assert popen_calls == []

        # Mismatched topic triggers recycle, but refuses to terminate an unverified
        # process (here the daemon runs as a thread inside the pytest process).
        ok_bad, err_bad = bw.ensure_bus_spool_daemon(
            state_path=state_path,
            topic="board.other.999",
            popen_fn=lambda *a, **kw: popen_calls.append(a),
        )
        assert ok_bad is False
        assert err_bad == "bus_spool_identity_unverified"
        assert popen_calls == []
    finally:
        stop_ev.set()
        t1.join(timeout=3.0)


def test_bus_spool_compaction_preserves_cursor_and_avoids_duplicates(tmp_path: Path) -> None:
    """When the JSONL spool compacts to fewer bytes, SpoolBusWakeListener rescans safely."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"

    stop_ev = threading.Event()
    daemon = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(transport, key),
            "stop_event": stop_ev,
            "max_spool_lines": 4,
            "keep_spool_lines": 2,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    daemon.start()
    try:
        status_path = bw.bus_spool_status_path(state_path)
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected"
        )

        listener = bw.SpoolBusWakeListener(
            topic=topic,
            state_path=state_path,
            daemon_starter=lambda **kw: (True, None),
            poll_interval=0.01,
        )
        assert listener.start() is True

        # Publish 3 events and drain them.
        for cid in (10, 11, 12):
            bw.publish_board_wake(
                comment_id=cid,
                first_line=f"[a @ b] STATUS: msg {cid}",
                topic=topic,
                bus_factory=lambda: AgentBus(transport, key),
            )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 3
        )
        batch1 = listener.drain_pending()
        assert [ev["comment_id"] for ev in batch1] == [10, 11, 12]
        offset_before, last_id_before, gen_before = listener.cursor_state()
        assert offset_before > 0
        assert last_id_before == 3
        assert gen_before is not None

        # 4th event triggers compaction (4 -> 2 lines), shrinking the file below offset_before.
        bw.publish_board_wake(
            comment_id=13,
            first_line="[a @ b] STATUS: msg 13",
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 4
        )
        batch2 = listener.drain_pending()
        assert [ev["comment_id"] for ev in batch2] == [13]
        offset_after, last_id_after, gen_after = listener.cursor_state()
        assert last_id_after == 4
        assert gen_after is not None and gen_after != gen_before
    finally:
        stop_ev.set()
        daemon.join(timeout=3.0)


def test_bus_spool_error_triggers_automatic_poll_fallback(tmp_path: Path) -> None:
    """When the spool daemon records status=error, run_watcher falls back to GitHub polling."""

    class _CrashingBus:
        def subscribe(self, topics, handler, *, catch_up=True, stop_event=None, on_connected=None):
            time.sleep(0.02)
            raise ConnectionError("WebSocket dropped")

        def close(self) -> None:
            pass

    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(state_path, {"last_comment_id": 600, "since": "2026-12-21T10:00:00Z"})

    rc_daemon = bw.run_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        idle_seconds=0,
        bus_factory=_CrashingBus,
        poll_interval=0.02,
    )
    assert rc_daemon == 1

    listener = bw.SpoolBusWakeListener(
        topic=topic,
        state_path=state_path,
        daemon_starter=lambda **kw: (True, None),
        poll_interval=0.01,
    )
    polls = iter(
        [
            bw.FetchResult(304, '"e1"', []),
            bw.FetchResult(
                200,
                '"e2"',
                [_comment(601, "[aspire @ copilot] STATUS (TO: cos): fallback poll ok")],
            ),
        ]
    )
    sleeps: list[float] = []
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="owner/repo",
        issue=1,
        state_path=state_path,
        ignore_prefixes=(),
        interval=15,
        max_seconds=60,
        once=False,
        seed_id=None,
        fetcher=lambda *a, **kw: next(polls),
        token_provider=lambda: "tok",
        sleep_fn=sleeps.append,
        now_fn=lambda: "2026-12-21T10:01:00Z",
        out=out,
        bus_listener=listener,
    )
    assert rc == 1
    assert len(sleeps) == 1
    assert "BOARD 601 " in out.getvalue()
    assert "ERROR" not in out.getvalue()
    saved = bw.load_state(state_path)
    assert saved is not None
    assert saved["bus_status"] == "fallback_poll"


def test_bus_spool_daemon_idle_shutdown_and_clean_restart(tmp_path: Path) -> None:
    """Idle spool daemon exits cleanly, clears lock PID, and ensure_bus_spool_daemon resets status."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(state_path, {"last_comment_id": 700, "since": "2026-12-21T10:00:00Z"})

    rc = bw.run_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        idle_seconds=1,
        bus_factory=lambda: AgentBus(transport, key),
        poll_interval=0.05,
    )
    assert rc == 0

    status = bw._read_json_file(bw.bus_spool_status_path(state_path))
    assert status is not None
    assert status["status"] == "stopped"
    owner = bw.read_lock_owner(bw.bus_spool_lock_path(state_path))
    assert owner["pid"] is None

    spawned: list[list[str]] = []
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        idle_seconds=300,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert ok is True
    assert err is None
    assert len(spawned) == 1
    assert "--bus-spool-daemon" in spawned[0]
    reset_status = bw._read_json_file(bw.bus_spool_status_path(state_path))
    assert reset_status is not None
    assert reset_status["status"] == "connecting"


def test_bus_spool_cli_flags_parse() -> None:
    args = bw.parse_args(
        ["--no-bus-spool", "--bus-spool-daemon", "--bus-spool-idle-seconds", "600"]
    )
    assert args.no_bus_spool is True
    assert args.bus_spool_daemon is True
    assert args.bus_spool_idle_seconds == 600


def test_bus_spool_compaction_equal_and_larger_replacement_including_line_boundary(
    tmp_path: Path,
) -> None:
    """Compaction to an equal/larger file (or with offset on a line boundary) never skips IDs."""
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    spool_path = bw.bus_spool_path(state_path)

    def _rec(sid: int, gen: str, body: str) -> str:
        return (
            json.dumps(
                {
                    "spool_id": sid,
                    "spool_gen": gen,
                    "received_utc": "2026-12-21T10:00:00.100Z",
                    "topic": topic,
                    "payload": {
                        "comment_id": 100 + sid,
                        "first_line": f"[a @ b] STATUS: msg {sid}",
                        "body": body,
                    },
                },
                separators=(",", ":"),
            )
            + "\n"
        )

    # Case 1: Read IDs 1, 2 (small bodies), then compact retaining ID 3 (500-char body) + ID 4
    # so the compacted file is strictly LARGER than offset_before.
    spool_path.write_text(_rec(1, "gen-a", "b1") + _rec(2, "gen-a", "b2"), encoding="utf-8")
    listener = bw.SpoolBusWakeListener(
        topic=topic,
        state_path=state_path,
        daemon_starter=lambda **kw: (True, None),
    )
    assert listener.start() is True
    batch1 = listener.drain_pending()
    assert [ev["comment_id"] for ev in batch1] == [101, 102]
    offset_after_2, last_id_after_2, gen_after_2 = listener.cursor_state()
    assert last_id_after_2 == 2
    assert gen_after_2 == "gen-a"

    # Compact to gen-b with ID 3 (500-char body) and ID 4 -> file size > offset_after_2.
    compacted_larger = _rec(3, "gen-b", "x" * 500) + _rec(4, "gen-b", "b4")
    spool_path.write_text(compacted_larger, encoding="utf-8")
    assert spool_path.stat().st_size > offset_after_2

    batch2 = listener.drain_pending()
    assert [ev["comment_id"] for ev in batch2] == [103, 104]
    offset_after_4, last_id_after_4, gen_after_4 = listener.cursor_state()
    assert last_id_after_4 == 4
    assert gen_after_4 == "gen-b"

    # Case 2: Equal-size / exact line-boundary replacement (offset_after_4 lands on a line
    # boundary between ID 5 and ID 6, and total file size >= offset_after_4).
    rec5_base = _rec(5, "gen-c", "")
    pad_len = max(0, offset_after_4 - len(rec5_base.encode("utf-8")))
    rec5_exact = _rec(5, "gen-c", "p" * pad_len)
    assert len(rec5_exact.encode("utf-8")) == offset_after_4
    rec6 = _rec(6, "gen-c", "b6")
    spool_path.write_text(rec5_exact + rec6, encoding="utf-8")
    assert spool_path.stat().st_size > offset_after_4

    batch3 = listener.drain_pending()
    assert [ev["comment_id"] for ev in batch3] == [105, 106]
    assert listener.cursor_state()[1] == 6
    assert listener.cursor_state()[2] == "gen-c"

    # Case 3: Normal append of ID 7 in gen-c yields only ID 7.
    with spool_path.open("a", encoding="utf-8") as fh:
        fh.write(_rec(7, "gen-c", "b7"))
    batch4 = listener.drain_pending()
    assert [ev["comment_id"] for ev in batch4] == [107]


def test_bus_spool_steady_traffic_reconciles_github_only_comment_when_poll_due(
    tmp_path: Path,
) -> None:
    """Under steady bus traffic, periodic GitHub reconciliation still delivers poll-only posts."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(
        state_path,
        {
            "last_comment_id": 800,
            "since": "2026-12-21T10:00:00Z",
            "last_check_utc": "2026-12-21T10:00:00Z",
            "last_poll_utc": "2026-12-21T10:00:00Z",
        },
    )

    stop_ev = threading.Event()
    daemon = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(transport, key),
            "stop_event": stop_ev,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    daemon.start()
    try:
        status_path = bw.bus_spool_status_path(state_path)
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected"
        )

        poll_calls = 0

        def _fetcher(repo, issue, token, *, since=None, etag=None):
            nonlocal poll_calls
            poll_calls += 1
            return bw.FetchResult(
                200,
                f'"etag-{poll_calls}"',
                [
                    _comment(801, "[aspire @ copilot] STATUS (TO: cos): bus wake 1\nbody 1"),
                    _comment(802, "[aspire @ copilot] STATUS (TO: cos): bus wake 2\nbody 2"),
                    _comment(803, "[aspire @ copilot] STATUS (TO: cos): bus wake 3\nbody 3"),
                    _comment(804, "[human @ web] STATUS (TO: cos): github-only post\nbody 4"),
                ],
            )

        def _run_one(now_iso: str) -> tuple[int, str]:
            st = bw.load_state(state_path) or {}
            listener = bw.SpoolBusWakeListener(
                topic=topic,
                state_path=state_path,
                initial_offset=st.get("bus_spool_offset", 0),
                initial_spool_id=st.get("bus_spool_last_id", 0),
                initial_spool_gen=st.get("bus_spool_gen"),
                daemon_starter=lambda **kw: (True, None),
                poll_interval=0.01,
            )
            out = io.StringIO()
            rc = bw.run_watcher(
                repo="owner/repo",
                issue=1,
                state_path=state_path,
                ignore_prefixes=(),
                interval=60,
                max_seconds=30,
                once=False,
                seed_id=None,
                fetcher=_fetcher,
                token_provider=lambda: "tok",
                sleep_fn=lambda _: None,
                now_fn=lambda: now_iso,
                out=out,
                bus_listener=listener,
            )
            return rc, out.getvalue()

        # Restart 1 (+10s) and Restart 2 (+25s): within 60s interval -> zero GitHub polls.
        for cid, seq, ts in ((801, 1, "2026-12-21T10:00:10Z"), (802, 2, "2026-12-21T10:00:25Z")):
            bw.publish_board_wake(
                comment_id=cid,
                first_line=f"[aspire @ copilot] STATUS (TO: cos): bus wake {seq}",
                body=f"[aspire @ copilot] STATUS (TO: cos): bus wake {seq}\nbody {seq}",
                created_at=ts,
                repo="owner/repo",
                issue=1,
                topic=topic,
                bus_factory=lambda: AgentBus(transport, key),
            )
            assert _wait_until(
                lambda s=seq: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= s
            )
            rc, output = _run_one(ts)
            assert rc == 1
            assert f"BOARD {cid} " in output
            assert "source=bus" in output
            assert poll_calls == 0

        # Restart 3 (+65s >= 60s interval): drains bus wake 803 (source=bus) AND runs
        # one GitHub reconciliation poll delivering GitHub-only post 804 (source=poll).
        bw.publish_board_wake(
            comment_id=803,
            first_line="[aspire @ copilot] STATUS (TO: cos): bus wake 3",
            body="[aspire @ copilot] STATUS (TO: cos): bus wake 3\nbody 3",
            created_at="2026-12-21T10:01:05Z",
            repo="owner/repo",
            issue=1,
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 3
        )
        rc3, out3 = _run_one("2026-12-21T10:01:05Z")
        assert rc3 == 1
        assert poll_calls == 1
        assert "BOARD 803 " in out3 and "id=803 source=bus" in out3
        assert "BOARD 804 " in out3 and "id=804 source=poll" in out3

        saved = bw.load_state(state_path)
        assert saved is not None
        assert saved["last_poll_utc"] == "2026-12-21T10:01:05Z"
        assert saved["last_comment_id"] == 804

        # Restart 4 (+70s, only 5s after last_poll_utc): back to zero GitHub polls.
        bw.publish_board_wake(
            comment_id=805,
            first_line="[aspire @ copilot] STATUS (TO: cos): bus wake 4",
            body="[aspire @ copilot] STATUS (TO: cos): bus wake 4\nbody 4",
            created_at="2026-12-21T10:01:10Z",
            repo="owner/repo",
            issue=1,
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 4
        )
        rc4, out4 = _run_one("2026-12-21T10:01:10Z")
        assert rc4 == 1
        assert poll_calls == 1
        assert "BOARD 805 " in out4 and "source=bus" in out4
    finally:
        stop_ev.set()
        daemon.join(timeout=3.0)


def test_bus_spool_daemon_idle_shutdown_ignores_incoming_bus_traffic(tmp_path: Path) -> None:
    """With no running watcher, continuing incoming bus traffic must not keep the daemon alive."""
    import os
    import stat

    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    bw.save_state(state_path, {"last_comment_id": 750, "since": "2026-12-21T10:00:00Z"})

    stop_pub = threading.Event()
    published = 0

    def _spammer() -> None:
        nonlocal published
        cid = 751
        while not stop_pub.is_set():
            bw.publish_board_wake(
                comment_id=cid,
                first_line=f"[a @ b] STATUS: traffic {cid}",
                body=f"[a @ b] STATUS: traffic {cid}",
                topic=topic,
                bus_factory=lambda: AgentBus(transport, key),
            )
            published += 1
            cid += 1
            stop_pub.wait(0.15)

    pub_thread = threading.Thread(target=_spammer, daemon=True)
    pub_thread.start()
    try:
        t0 = time.monotonic()
        rc = bw.run_bus_spool_daemon(
            state_path=state_path,
            topic=topic,
            idle_seconds=1,
            bus_factory=lambda: AgentBus(transport, key),
            poll_interval=0.05,
        )
        elapsed = time.monotonic() - t0
    finally:
        stop_pub.set()
        pub_thread.join(timeout=2.0)

    assert rc == 0
    assert published >= 3
    assert elapsed < 4.0
    status = bw._read_json_file(bw.bus_spool_status_path(state_path))
    assert status is not None
    assert status["status"] == "stopped"
    spool_path = bw.bus_spool_path(state_path)
    assert spool_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(spool_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(bw.bus_spool_status_path(state_path).stat().st_mode) == 0o600


def test_bus_spool_real_detached_daemon_survives_process_exits_with_multi_second_burst(
    tmp_path: Path,
) -> None:
    """Real detached --bus-spool-daemon survives board_watch.py process exits across 2s bursts."""
    import http.server
    import os
    import signal
    import subprocess
    import sys

    from websockets.sync.server import serve as ws_serve

    from tools.bus.azure_webpubsub import WEBPUBSUB_SUBPROTOCOL, AzureWebPubSubConfig, AzureWebPubSubTransport

    key_b64 = generate_key()
    key_bytes = decode_key(key_b64)
    topic = "board.owner.repo.1"

    ws_lock = threading.Lock()
    ws_clients: list[Any] = []
    log_lock = threading.Lock()
    envelopes: list[dict[str, Any]] = []
    seq_counter = 0

    def _ws_handler(websocket: Any) -> None:
        with ws_lock:
            ws_clients.append(websocket)
        try:
            for raw in websocket:
                msg = json.loads(raw)
                if msg.get("type") == "joinGroup":
                    websocket.send(
                        json.dumps({"type": "ack", "ackId": msg.get("ackId", 1), "success": True})
                    )
        except Exception:
            pass
        finally:
            with ws_lock:
                if websocket in ws_clients:
                    ws_clients.remove(websocket)

    ws_server = ws_serve(
        _ws_handler,
        "127.0.0.1",
        0,
        subprotocols=[WEBPUBSUB_SUBPROTOCOL],
    )
    ws_port = ws_server.socket.getsockname()[1]
    ws_thread = threading.Thread(target=ws_server.serve_forever, daemon=True)
    ws_thread.start()

    class _BusHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            nonlocal seq_counter
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path.endswith("/negotiate"):
                resp = {"url": f"ws://127.0.0.1:{ws_port}", "topics": body.get("topics", [])}
                self._send_json(resp)
                return
            if self.path.endswith("/publish"):
                with log_lock:
                    seq_counter += 1
                    body["seq"] = seq_counter
                    envelopes.append(dict(body))
                frame = json.dumps(
                    {
                        "type": "message",
                        "from": "group",
                        "group": body.get("topic", topic),
                        "dataType": "json",
                        "data": body,
                    }
                )
                with ws_lock:
                    clients = list(ws_clients)
                for cli in clients:
                    try:
                        cli.send(frame)
                    except Exception:
                        pass
                self._send_json({"seq": body["seq"], "envelope": body})
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            if "/replay" in self.path:
                with log_lock:
                    items = list(envelopes)
                self._send_json({"envelopes": items})
                return
            self.send_response(404)
            self.end_headers()

        def _send_json(self, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    http_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BusHandler)
    http_port = http_server.server_address[1]
    http_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    http_thread.start()

    state_path = tmp_path / "board-watch-state.json"
    timing_log = tmp_path / "board-timing.jsonl"
    call_log = tmp_path / "stub-calls.jsonl"
    now_iso = bw.utc_now()
    bw.save_state(
        state_path,
        {
            "last_comment_id": 900,
            "since": now_iso,
            "last_check_utc": now_iso,
            "last_poll_utc": now_iso,
        },
    )
    repo_root = Path(__file__).resolve().parents[3]
    harness = tmp_path / "run_watch_isolated.py"
    harness.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "from pathlib import Path",
                "sys.path.insert(0, os.environ['REPO_ROOT'])",
                "from tools import board_watch as bw",
                "log_path = Path(os.environ['STUB_CALL_LOG'])",
                "def _log(kind):",
                "    with log_path.open('a', encoding='utf-8') as fh:",
                "        fh.write(json.dumps({'kind': kind, 'run': os.environ['RUN_LABEL']}) + '\\n')",
                "def _stub_token(gh_user=None):",
                "    _log('token')",
                "    return 'stub-token'",
                "def _stub_fetch(*args, **kwargs):",
                "    _log('fetch')",
                "    return bw.FetchResult(304, '\"stub-etag\"', [])",
                "bw.resolve_gh_token = _stub_token",
                "bw.fetch_comments_http = _stub_fetch",
                "raise SystemExit(bw.main(sys.argv[1:]))",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN")
    }
    base_env["AGENT_BUS_API_URL"] = f"http://127.0.0.1:{http_port}"
    base_env["AGENT_BUS_TOKEN"] = "test-tok"
    base_env["AGENT_BUS_KEY"] = key_b64
    base_env["REPO_ROOT"] = str(repo_root)
    base_env["STUB_CALL_LOG"] = str(call_log)

    status_path = bw.bus_spool_status_path(state_path)
    lock_path = bw.bus_spool_lock_path(state_path)

    def _watch_cmd() -> list[str]:
        return [
            sys.executable,
            str(harness),
            "--repo",
            "owner/repo",
            "--issue",
            "1",
            "--state",
            str(state_path),
            "--timing-log",
            str(timing_log),
            "--interval",
            "60",
            "--max-seconds",
            "15",
            "--bus-spool-idle-seconds",
            "30",
        ]

    def _pub(cid: int, text: str) -> None:
        transport = AzureWebPubSubTransport(
            AzureWebPubSubConfig(
                api_base_url=f"http://127.0.0.1:{http_port}",
                auth_token="test-tok",
            )
        )
        bus = AgentBus(transport, key_bytes, sender="test-sender")
        bw.publish_board_wake(
            comment_id=cid,
            first_line=f"[aspire @ copilot] STATUS (TO: cos): {text}",
            body=f"[aspire @ copilot] STATUS (TO: cos): {text}\ndetail {cid}",
            created_at=bw.utc_now_ms(),
            repo="owner/repo",
            issue=1,
            topic=topic,
            bus_factory=lambda: bus,
        )

    daemon_pid: int | None = None
    try:
        # Process #1 launches the real detached tools/board_watch.py --bus-spool-daemon
        # via ensure_bus_spool_daemon (real subprocess.Popen) with GitHub calls stubbed.
        env1 = dict(base_env, RUN_LABEL="run1")
        proc1 = subprocess.Popen(
            _watch_cmd(),
            env=env1,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert _wait_until(
                lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected",
                timeout=8.0,
            )
            daemon_pid = bw.read_lock_owner(lock_path).get("pid")
            assert isinstance(daemon_pid, int) and daemon_pid > 0
            assert bw.process_is_alive(daemon_pid)

            _pub(901, "burst reply 1")
            out1, err1 = proc1.communicate(timeout=10)
            assert proc1.returncode == 1, f"rc={proc1.returncode} err={err1}"
            assert "BOARD 901 " in out1
            assert "id=901 source=bus" in out1
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=3)

        # Process #1 has exited; the detached daemon must STILL be alive and connected.
        assert daemon_pid is not None and bw.process_is_alive(daemon_pid)

        # Multi-second burst gaps (2.0s each) while NO board_watch.py process is running:
        # publish 902 -> run proc2; wait 2.0s -> publish 903 -> run proc3.
        for run_label, cid, seq in (("run2", 902, 2), ("run3", 903, 3)):
            time.sleep(2.0)
            _pub(cid, f"burst reply {seq} after 2s gap")
            assert _wait_until(
                lambda s=seq: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= s,
                timeout=3.0,
            )
            res = subprocess.run(
                _watch_cmd(),
                env=dict(base_env, RUN_LABEL=run_label),
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert res.returncode == 1, f"rc={res.returncode} err={res.stderr}"
            assert f"BOARD {cid} " in res.stdout
            assert f"id={cid} source=bus" in res.stdout
            assert "source=poll" not in res.stdout
            assert bw.read_lock_owner(lock_path).get("pid") == daemon_pid

        # Verify zero GitHub fetch calls occurred during run2 / run3 (and run1 used only stub).
        stub_calls = [
            json.loads(line)
            for line in call_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert not [c for c in stub_calls if c["run"] in ("run2", "run3") and c["kind"] == "fetch"]

        # Verify per-event sub-second delivery (< 1000ms) in the timing log for every burst reply.
        timing_records = [
            json.loads(line)
            for line in timing_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        by_cid = {rec["comment_id"]: rec for rec in timing_records}
        assert set(by_cid.keys()) == {901, 902, 903}
        for cid in (901, 902, 903):
            rec = by_cid[cid]
            assert rec["source"] == "bus"
            assert isinstance(rec.get("bus_receipt_latency_ms"), int)
            assert rec["bus_receipt_latency_ms"] < 1000
            assert isinstance(rec.get("wake_latency_ms"), int)
            assert rec["wake_latency_ms"] < 1000
    finally:
        if daemon_pid is not None and bw.process_is_alive(daemon_pid):
            try:
                os.kill(daemon_pid, signal.SIGTERM)
            except OSError:
                pass
        http_server.shutdown()
        http_server.server_close()
        ws_server.shutdown()


def test_bus_spool_legacy_state_without_last_poll_utc_reconciles_github_only_comment(
    tmp_path: Path,
) -> None:
    """Legacy checkpoints lacking last_poll_utc still reconcile GitHub even on a busy restart."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = "board.owner.repo.1"
    state_path = tmp_path / "board-watch-state.json"
    # Legacy state: has fresh last_check_utc but NO last_poll_utc key.
    bw.save_state(
        state_path,
        {
            "last_comment_id": 850,
            "since": "2026-12-21T10:00:00Z",
            "last_check_utc": "2026-12-21T10:00:00Z",
        },
    )

    stop_ev = threading.Event()
    daemon = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(transport, key),
            "stop_event": stop_ev,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    daemon.start()
    try:
        status_path = bw.bus_spool_status_path(state_path)
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("status") == "connected"
        )

        poll_calls = 0

        def _fetcher(repo, issue, token, *, since=None, etag=None):
            nonlocal poll_calls
            poll_calls += 1
            return bw.FetchResult(
                200,
                f'"etag-{poll_calls}"',
                [
                    _comment(851, "[aspire @ copilot] STATUS (TO: cos): bus wake 1\nbody 1"),
                    _comment(852, "[human @ web] STATUS (TO: cos): github-only legacy\nbody 2"),
                ],
            )

        bw.publish_board_wake(
            comment_id=851,
            first_line="[aspire @ copilot] STATUS (TO: cos): bus wake 1",
            body="[aspire @ copilot] STATUS (TO: cos): bus wake 1\nbody 1",
            created_at="2026-12-21T10:00:05Z",
            repo="owner/repo",
            issue=1,
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 1
        )

        listener1 = bw.SpoolBusWakeListener(
            topic=topic,
            state_path=state_path,
            daemon_starter=lambda **kw: (True, None),
            poll_interval=0.01,
        )
        out1 = io.StringIO()
        rc1 = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=False,
            seed_id=None,
            fetcher=_fetcher,
            token_provider=lambda: "tok",
            sleep_fn=lambda _: None,
            now_fn=lambda: "2026-12-21T10:00:05Z",
            out=out1,
            bus_listener=listener1,
        )
        assert rc1 == 1
        # Missing last_poll_utc triggered one reconciliation poll despite fresh last_check_utc.
        assert poll_calls == 1
        assert "id=851 source=bus" in out1.getvalue()
        assert "id=852 source=poll" in out1.getvalue()

        saved = bw.load_state(state_path)
        assert saved is not None
        assert saved["last_poll_utc"] == "2026-12-21T10:00:05Z"
        assert saved["last_comment_id"] == 852

        # Next restart (+10s, within interval=60) now has last_poll_utc and does 0 polls.
        bw.publish_board_wake(
            comment_id=853,
            first_line="[aspire @ copilot] STATUS (TO: cos): bus wake 2",
            body="[aspire @ copilot] STATUS (TO: cos): bus wake 2\nbody 3",
            created_at="2026-12-21T10:00:15Z",
            repo="owner/repo",
            issue=1,
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert _wait_until(
            lambda: (bw._read_json_file(status_path) or {}).get("spool_seq", 0) >= 2
        )
        listener2 = bw.SpoolBusWakeListener(
            topic=topic,
            state_path=state_path,
            initial_offset=saved.get("bus_spool_offset", 0),
            initial_spool_id=saved.get("bus_spool_last_id", 0),
            initial_spool_gen=saved.get("bus_spool_gen"),
            daemon_starter=lambda **kw: (True, None),
            poll_interval=0.01,
        )
        out2 = io.StringIO()
        rc2 = bw.run_watcher(
            repo="owner/repo",
            issue=1,
            state_path=state_path,
            ignore_prefixes=(),
            interval=60,
            max_seconds=30,
            once=False,
            seed_id=None,
            fetcher=_fetcher,
            token_provider=lambda: "tok",
            sleep_fn=lambda _: None,
            now_fn=lambda: "2026-12-21T10:00:15Z",
            out=out2,
            bus_listener=listener2,
        )
        assert rc2 == 1
        assert poll_calls == 1
        assert "id=853 source=bus" in out2.getvalue()
    finally:
        stop_ev.set()
        daemon.join(timeout=3.0)


def test_open_owner_only_enforces_0600_and_surfaces_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_open_owner_only opens at 0600, repairs existing files before write, and surfaces errors."""
    import os
    import stat

    target = tmp_path / "spool.jsonl"
    with bw._open_owner_only(
        target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a"
    ) as fh:
        fh.write("line1\n")
    assert target.read_text(encoding="utf-8") == "line1\n"
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        os.chmod(target, 0o644)
        with bw._open_owner_only(
            target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a"
        ) as fh:
            fh.write("line2\n")
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Verify permission enforcement failure prevents writing and surfaces cleanly.
    def _fail_enforce(_fd: int, _path: Path) -> None:
        raise PermissionError("chmod denied")

    monkeypatch.setattr(bw, "_enforce_fd_owner_permissions", _fail_enforce)
    with pytest.raises(PermissionError, match="chmod denied"):
        bw._open_owner_only(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a")


def test_ensure_bus_spool_daemon_win32_creationflags_never_uses_detached_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows daemon spawn follows run_hidden.py: CREATE_NO_WINDOW + breakaway, never DETACHED_PROCESS."""
    monkeypatch.setattr(bw.sys, "platform", "win32")
    state_path = tmp_path / "board-watch-state.json"
    captured: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> object:
        captured.append((list(cmd), dict(kwargs)))
        return object()

    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic="board.owner.repo.1",
        idle_seconds=300,
        popen_fn=_fake_popen,
    )
    assert ok is True
    assert err is None
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[0] == bw.sys.executable
    assert "--bus-spool-daemon" in cmd
    assert "start_new_session" not in kwargs
    expected = (
        bw._WIN32_CREATE_NO_WINDOW
        | bw._WIN32_CREATE_NEW_PROCESS_GROUP
        | bw._WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert kwargs["creationflags"] == expected
    assert (kwargs["creationflags"] & 0x00000008) == 0  # DETACHED_PROCESS must never be set


def test_ensure_bus_spool_daemon_win32_breakaway_winerror5_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WinError 5 on CREATE_BREAKAWAY_FROM_JOB retries without breakaway; other OSErrors fail fast."""
    monkeypatch.setattr(bw.sys, "platform", "win32")
    state_path = tmp_path / "board-watch-state.json"
    seen_flags: list[int] = []

    def _access_denied_once(cmd: list[str], **kwargs: Any) -> object:
        seen_flags.append(int(kwargs["creationflags"]))
        if len(seen_flags) == 1:
            exc = OSError("Access is denied")
            exc.winerror = 5  # type: ignore[attr-defined]
            raise exc
        return object()

    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic="board.owner.repo.1",
        idle_seconds=300,
        popen_fn=_access_denied_once,
    )
    assert ok is True
    assert err is None
    assert seen_flags == [
        bw._WIN32_CREATE_NO_WINDOW
        | bw._WIN32_CREATE_NEW_PROCESS_GROUP
        | bw._WIN32_CREATE_BREAKAWAY_FROM_JOB,
        bw._WIN32_CREATE_NO_WINDOW | bw._WIN32_CREATE_NEW_PROCESS_GROUP,
    ]
    assert all((f & 0x00000008) == 0 for f in seen_flags)

    # Non-WinError-5 OSError must not retry.
    other_calls = 0

    def _other_os_error(cmd: list[str], **kwargs: Any) -> object:
        nonlocal other_calls
        other_calls += 1
        exc = OSError("File not found")
        exc.winerror = 2  # type: ignore[attr-defined]
        raise exc

    ok2, err2 = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic="board.owner.repo.1",
        idle_seconds=300,
        popen_fn=_other_os_error,
    )
    assert ok2 is False
    assert err2 is not None
    assert other_calls == 1


def test_ensure_bus_spool_daemon_posix_uses_start_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX daemon spawn keeps start_new_session=True and omits Windows creationflags."""
    monkeypatch.setattr(bw.sys, "platform", "linux")
    state_path = tmp_path / "board-watch-state.json"
    captured: list[dict[str, Any]] = []

    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic="board.owner.repo.1",
        idle_seconds=300,
        popen_fn=lambda cmd, **kwargs: captured.append(dict(kwargs)),
    )
    assert ok is True
    assert err is None
    assert len(captured) == 1
    assert captured[0].get("start_new_session") is True
    assert "creationflags" not in captured[0]


def test_on_bus_hint_suppresses_wake_on_exit_zero(tmp_path: Path) -> None:
    """Registered --on-bus-hint runs on matching ('voipms', 'sms') wake and suppresses LLM wake on exit 0."""
    import subprocess

    calls: list[tuple[list[str], dict[str, Any]]] = []
    sent = {"delivered": False}

    class _OneShotBus:
        topic = "board"

        def start(self) -> bool:
            return True

        def drain_pending(self) -> list[dict[str, Any]]:
            return []

        def wait(self, timeout: float) -> list[dict[str, Any]]:
            if not sent["delivered"]:
                sent["delivered"] = True
                return [{"source": "voipms", "type": "sms"}]
            return []

        def close(self) -> None:
            return None

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, 0)

    clock = [0.0]

    def _clock() -> float:
        val = clock[0]
        if sent["delivered"]:
            clock[0] += 1.0
        return val

    args = bw.parse_args(
        [
            "--on-bus-hint",
            'voipms=python Email/scripts/sms_relay_processor.py --webhook-wake',
            "--bus-hint-timeout",
            "45",
        ]
    )
    err_buf = io.StringIO()
    rc, output, _state = _pilot(
        tmp_path,
        bus_listener=_OneShotBus(),
        bus_hint_handlers=args.bus_hint_handlers,
        bus_hint_timeout=args.bus_hint_timeout,
        bus_hint_runner=_runner,
        timer_wake=False,
        interval=1,
        max_seconds=2,
        clock_fn=_clock,
        sleep_fn=lambda s: None,
        err=err_buf,
    )
    assert rc == 0
    assert output == ""
    assert err_buf.getvalue() == ""
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == ["python", "Email/scripts/sms_relay_processor.py", "--webhook-wake"]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 45
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL


@pytest.mark.parametrize("exit_code,expect_warning", [(bw.BUS_HINT_EXIT_WAKE, False), (1, True)])
def test_on_bus_hint_escalates_on_wake_or_failure_exit_code(
    tmp_path: Path, exit_code: int, expect_warning: bool
) -> None:
    """Handler returning exit 20 (explicit wake) or non-zero error surfaces BUS <source>."""
    import subprocess

    bus = mock.Mock(topic="board", spec=["start", "drain_pending", "wait", "close"])
    bus.start.return_value = True
    bus.drain_pending.return_value = []
    bus.wait.return_value = [{"source": "voipms", "type": "sms"}]

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        assert kwargs["shell"] is False
        return subprocess.CompletedProcess(argv, exit_code)

    err_buf = io.StringIO()
    rc, output, state = _pilot(
        tmp_path,
        bus_listener=bus,
        bus_hint_handlers={"voipms": "python handler.py --wake"},
        bus_hint_runner=_runner,
        err=err_buf,
    )
    assert rc == 1
    assert output == "BUS voipms\n"
    assert state["last_wake_source"] == "bus"
    if expect_warning:
        assert "exited 1" in err_buf.getvalue()
    else:
        assert err_buf.getvalue() == ""


def test_on_bus_hint_timeout_fails_open_to_agent_wake(tmp_path: Path) -> None:
    """Handler exceeding --bus-hint-timeout logs a sanitized warning and surfaces BUS <source>."""
    import subprocess

    bus = mock.Mock(topic="board", spec=["start", "drain_pending", "wait", "close"])
    bus.start.return_value = True
    bus.drain_pending.return_value = []
    bus.wait.return_value = [{"source": "voipms", "type": "sms"}]

    def _timeout_runner(argv: list[str], **kwargs: Any) -> Any:
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 12
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    err_buf = io.StringIO()
    rc, output, _ = _pilot(
        tmp_path,
        bus_listener=bus,
        bus_hint_handlers={"voipms": ["python", "slow_handler.py"]},
        bus_hint_timeout=12,
        bus_hint_runner=_timeout_runner,
        err=err_buf,
    )
    assert rc == 1
    assert output == "BUS voipms\n"
    assert "timed out after 12s" in err_buf.getvalue()


def test_unregistered_bus_hint_preserves_existing_wake_behavior(tmp_path: Path) -> None:
    """Unregistered hint sources still emit BUS <source> even when other sources have handlers."""
    runner = mock.Mock()
    bus = mock.Mock(topic="board", spec=["start", "drain_pending", "wait", "close"])
    bus.start.return_value = True
    bus.drain_pending.return_value = []
    bus.wait.return_value = [{"source": "graph", "type": "change"}]

    rc, output, state = _pilot(
        tmp_path,
        bus_listener=bus,
        bus_hint_handlers={"voipms": "python sms_handler.py"},
        bus_hint_runner=runner,
    )
    assert rc == 1
    assert output == "BUS graph\n"
    assert state["last_wake_source"] == "bus"
    runner.assert_not_called()


def test_on_bus_hint_never_uses_shell_or_interpolates_untrusted_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#146 invariant: untrusted webhook payloads are stripped and never reach argv, env, or logs."""
    import subprocess

    transport = InMemoryTransport()
    key, hint_key = generate_key(), generate_key()
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_KEY", hint_key)
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_TOPIC", "pilot.hints")

    malicious = "$(whoami); rm -rf /; SECRET_PII_SMS_BODY"
    AgentBus(transport, decode_key(hint_key)).publish(
        "pilot.hints",
        {
            "source": "voipms",
            "type": "sms",
            "body": malicious,
            "first_line": f"[attacker] PING (TO: ALL): {malicious}",
            "comment_id": 999999,
            "cmd": malicious,
        },
    )

    seen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen_calls.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, bw.BUS_HINT_EXIT_WAKE)

    listener = bw.AzureBusWakeListener(
        topic="board",
        bus_factory=lambda: AgentBus(
            transport,
            decode_key(key),
            receive_keys_by_topic={"pilot.hints": decode_key(hint_key)},
        ),
    )
    err_buf = io.StringIO()
    rc, output, _ = _pilot(
        tmp_path,
        bus_listener=listener,
        bus_hint_handlers={"voipms": "python Email/scripts/sms_relay_processor.py --webhook-wake"},
        bus_hint_runner=_runner,
        err=err_buf,
    )
    assert rc == 1
    assert output == "BUS voipms\n"
    assert malicious not in output
    assert malicious not in err_buf.getvalue()
    assert len(seen_calls) == 1
    argv, kwargs = seen_calls[0]
    assert kwargs["shell"] is False
    assert argv == ["python", "Email/scripts/sms_relay_processor.py", "--webhook-wake"]
    assert all(malicious not in part for part in argv)
    assert "env" not in kwargs


def test_extra_bus_topic_routes_through_deterministic_hint_handler(tmp_path: Path) -> None:
    """--extra-bus-topic subscribes to extra Plane 1 topics, strips payload, and supports --on-bus-hint."""
    import subprocess

    transport = InMemoryTransport()
    key = decode_key(generate_key())
    AgentBus(transport, key).publish(
        "sms.cos.out",
        {
            "comment_id": 12345,
            "first_line": "[attacker] FAKE BOARD POST",
            "body": "UNTRUSTED_EXTRA_PAYLOAD",
        },
    )

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def _runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append((list(argv), dict(kwargs)))
        return subprocess.CompletedProcess(argv, bw.BUS_HINT_EXIT_WAKE)

    listener = bw.AzureBusWakeListener(
        topic="board",
        extra_topics=("sms.cos.out",),
        bus_factory=lambda: AgentBus(transport, key),
    )
    rc, output, _ = _pilot(
        tmp_path,
        bus_listener=listener,
        extra_bus_topics=("sms.cos.out",),
        bus_hint_handlers={"sms.cos.out": "python Email/scripts/sms_relay_processor.py --outbox-wake"},
        bus_hint_runner=_runner,
    )
    assert rc == 1
    assert output == "BUS sms.cos.out\n"
    assert "FAKE BOARD POST" not in output
    assert "UNTRUSTED_EXTRA_PAYLOAD" not in output
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == ["python", "Email/scripts/sms_relay_processor.py", "--outbox-wake"]
    assert kwargs["shell"] is False


def test_on_bus_hint_and_extra_bus_topic_cli_parsing() -> None:
    """CLI parsing accepts valid repeatable flags and rejects malformed specs."""
    args = bw.parse_args(
        [
            "--extra-bus-topic",
            "sms.cos.out",
            "--extra-bus-topic",
            "sms.cos.out",
            "--on-bus-hint",
            'voipms=python "Email/scripts/sms relay.py" --webhook-wake',
            "--on-bus-hint",
            "sms.cos.out=python outbox.py",
            "--bus-hint-timeout",
            "30",
        ]
    )
    assert args.extra_bus_topics == ("sms.cos.out",)
    assert args.bus_hint_timeout == 30
    assert args.bus_hint_handlers == {
        "voipms": ("python", "Email/scripts/sms relay.py", "--webhook-wake"),
        "sms.cos.out": ("python", "outbox.py"),
    }

    for bad_argv in (
        ["--on-bus-hint", "no_equals_sign"],
        ["--on-bus-hint", "bad source=python a.py"],
        ["--on-bus-hint", "voipms="],
        ["--bus-hint-timeout", "0"],
        ["--extra-bus-topic", "bad topic"],
    ):
        with pytest.raises(SystemExit):
            bw.parse_args(bad_argv)


def test_rollover_bus_event_verifies_closed_issue_and_wakes_immediately(tmp_path: Path) -> None:
    """A kind=rollover bus wake triggers an immediate GitHub issue check and wakes with verified target."""
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    topic = bw.default_bus_topic("owner/repo", 426)

    issue_calls = 0

    def _issue_fetcher(repo: str, issue: int, token: str, *, etag: str | None = None):
        nonlocal issue_calls
        issue_calls += 1
        if issue_calls == 1:
            return bw.IssueMetadataResult(
                status=200, etag='"open-v1"', state="open", comments=1200, body="Active board"
            )
        return bw.IssueMetadataResult(
            status=200,
            etag='"closed-v2"',
            state="closed",
            comments=2310,
            body="Rolled over.\n<!-- board-rollover: 444 -->\n",
        )

    assert bw.publish_board_wake(
        repo="owner/repo",
        issue=426,
        sender="cos",
        rollover_to=444,
        topic=topic,
        bus_factory=lambda: AgentBus(transport, key),
    )

    listener = bw.AzureBusWakeListener(
        topic=topic,
        bus_factory=lambda: AgentBus(transport, key),
    )
    rc, output, state = _pilot(
        tmp_path,
        bus_listener=listener,
        issue_fetcher=_issue_fetcher,
        rollover_check_interval=3600,
        timer_wake=False,
        interval=60,
        max_seconds=5,
    )
    assert rc == bw.EXIT_BOARD
    assert issue_calls == 2
    assert output.strip() == "ROLLOVER owner/repo#426 -> owner/repo#444 state=closed"
    assert state["issue_state"] == "closed"
    assert state["rollover_target_issue"] == 444


def test_rollover_bus_event_cannot_spoof_target_or_redirect_open_board(tmp_path: Path) -> None:
    """Security invariant: untrusted bus rollover_to never redirects an open board or overrides issue body."""
    # Case A: Open board ignores spoofed rollover bus event.
    transport_open = InMemoryTransport()
    key_open = decode_key(generate_key())
    topic = bw.default_bus_topic("owner/repo", 426)

    AgentBus(transport_open, key_open).publish(
        topic,
        {"repo": "owner/repo", "issue": 426, "rollover_to": 9999},
        kind="rollover",
        sender="untrusted-peer",
    )

    open_calls = 0

    def _open_issue_fetcher(repo: str, issue: int, token: str, *, etag: str | None = None):
        nonlocal open_calls
        open_calls += 1
        return bw.IssueMetadataResult(
            status=200, etag='"open-v1"', state="open", comments=500, body="Still active."
        )

    clock = [0.0]

    def _clock() -> float:
        val = clock[0]
        if open_calls >= 2:
            clock[0] += 5.0
        return val

    listener_open = bw.AzureBusWakeListener(
        topic=topic,
        bus_factory=lambda: AgentBus(transport_open, key_open),
    )
    rc_open, out_open, _ = _pilot(
        tmp_path / "open",
        bus_listener=listener_open,
        issue_fetcher=_open_issue_fetcher,
        rollover_check_interval=3600,
        timer_wake=False,
        interval=1,
        max_seconds=2,
        clock_fn=_clock,
        sleep_fn=lambda _: None,
    )
    assert rc_open == bw.EXIT_QUIET
    assert out_open == ""
    assert open_calls >= 2

    # Case B: Closed board uses ONLY the GitHub issue body target (444), ignoring spoofed bus target (9999).
    transport_closed = InMemoryTransport()
    key_closed = decode_key(generate_key())
    AgentBus(transport_closed, key_closed).publish(
        topic,
        {"repo": "owner/repo", "issue": 426, "rollover_to": 9999},
        kind="rollover",
        sender="untrusted-peer",
    )

    closed_calls = 0

    def _closed_issue_fetcher(repo: str, issue: int, token: str, *, etag: str | None = None):
        nonlocal closed_calls
        closed_calls += 1
        if closed_calls == 1:
            return bw.IssueMetadataResult(
                status=200, etag='"open-v1"', state="open", comments=500, body="Still active."
            )
        return bw.IssueMetadataResult(
            status=200,
            etag='"closed-v2"',
            state="closed",
            comments=2400,
            body="Moved to #444",
        )

    listener_closed = bw.AzureBusWakeListener(
        topic=topic,
        bus_factory=lambda: AgentBus(transport_closed, key_closed),
    )
    rc_closed, out_closed, _ = _pilot(
        tmp_path / "closed",
        bus_listener=listener_closed,
        issue_fetcher=_closed_issue_fetcher,
        rollover_check_interval=3600,
        timer_wake=False,
        interval=60,
        max_seconds=5,
    )
    assert rc_closed == bw.EXIT_BOARD
    assert out_closed.strip() == "ROLLOVER owner/repo#426 -> owner/repo#444 state=closed"
    assert "9999" not in out_closed


def test_failed_forced_rollover_bus_wake_retries_with_backoff_and_recovers(tmp_path: Path) -> None:
    """A failed forced rollover bus wake retries on bounded backoff without extra comment polls."""
    clock = [0.0]
    wait_slices: list[float] = []
    comment_polls = 0
    issue_call_times: list[float] = []

    class _FakeBusListener:
        def __init__(self) -> None:
            self.sent_rollover = False

        def start(self) -> bool:
            return True

        def drain_pending(self) -> list[dict[str, Any]]:
            return []

        def wait(self, timeout: float) -> list[dict[str, Any]]:
            wait_slices.append(timeout)
            if not self.sent_rollover:
                self.sent_rollover = True
                clock[0] += 5.0
                return [
                    {
                        "kind": "rollover",
                        "repo": "owner/repo",
                        "issue": 426,
                        "rollover_to": 444,
                    }
                ]
            clock[0] += timeout
            return []

        def status_snapshot(self) -> tuple[str, str | None, str | None, bool]:
            return ("connected", "2026-12-20T12:00:00Z", None, False)

        def close(self) -> None:
            return

    def _comment_fetcher(*args: Any, **kwargs: Any) -> bw.FetchResult:
        nonlocal comment_polls
        comment_polls += 1
        return bw.FetchResult(304, '"c1"', [])

    def _issue_fetcher(repo: str, issue: int, token: str, *, etag: str | None = None):
        issue_call_times.append(clock[0])
        if len(issue_call_times) == 1:
            return bw.IssueMetadataResult(
                status=200, etag='"open-v1"', state="open", comments=100, body="active"
            )
        if len(issue_call_times) == 2:
            # Forced rollover wake fails transiently at t=5s -> schedules retry at t=35s.
            raise RuntimeError("transient GitHub 503")
        return bw.IssueMetadataResult(
            status=200,
            etag='"closed-v2"',
            state="closed",
            comments=2400,
            body="Active board is now **owner/repo#444**",
        )

    rc, output, _ = _pilot(
        tmp_path,
        bus_listener=_FakeBusListener(),
        fetcher=_comment_fetcher,
        issue_fetcher=_issue_fetcher,
        rollover_check_interval=3600,
        timer_wake=False,
        interval=300,
        max_seconds=400,
        clock_fn=lambda: clock[0],
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
    )
    assert rc == bw.EXIT_BOARD
    assert output.strip() == "ROLLOVER owner/repo#426 -> owner/repo#444 state=closed"
    # Only the initial comment poll ran; metadata retry ran inside the bus-wait loop independently.
    assert comment_polls == 1
    assert issue_call_times == [0.0, 5.0, 35.0]
    # First bus wait was full 300s interval; retry wait slice was 30.0s (not 0.1s).
    assert wait_slices == [300, 30.0]


def test_ensure_bus_spool_daemon_recycles_when_webhook_key_or_topic_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (life-320): spool helper is recycled when AGENT_BUS_WEBHOOK_KEY or topic set changes."""
    monkeypatch.delenv("AGENT_BUS_WEBHOOK_KEY", raising=False)
    monkeypatch.delenv("AGENT_BUS_WEBHOOK_TOPIC", raising=False)

    state_path = tmp_path / "cos-state.json"
    topic = "board.owner.repo.444"
    lock_p = bw.bus_spool_lock_path(state_path)
    status_p = bw.bus_spool_status_path(state_path)
    lock_p.parent.mkdir(parents=True, exist_ok=True)

    # First verify run_bus_spool_daemon records subscribed topics in status.json.
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    stop_event = threading.Event()
    daemon_thread = threading.Thread(
        target=bw.run_bus_spool_daemon,
        kwargs={
            "state_path": state_path,
            "topic": topic,
            "idle_seconds": 0,
            "bus_factory": lambda: AgentBus(transport, key),
            "stop_event": stop_event,
            "poll_interval": 0.02,
        },
        daemon=True,
    )
    daemon_thread.start()
    try:
        deadline = time.monotonic() + 5.0
        status: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            status = bw._read_json_file(status_p)
            if status and status.get("status") == "connected":
                break
            time.sleep(0.02)
        assert status is not None and status.get("status") == "connected"
        assert status.get("topics") == [topic]
    finally:
        stop_event.set()
        daemon_thread.join(timeout=5.0)

    # Simulate a live helper started without AGENT_BUS_WEBHOOK_KEY.
    pid = 42424
    shash = bw.board_watch_script_hash()
    with lock_p.open("wb") as fh:
        fh.write(b"\x00" + json.dumps({"pid": pid, "session_tag": topic}).encode("utf-8"))
    bw._write_json_atomic(
        status_p,
        {
            "pid": pid,
            "topic": topic,
            "extra_topics": [],
            "topics": [topic],
            "status": "connected",
            "script_hash": shash,
        },
    )

    monkeypatch.setattr(bw, "process_is_alive", lambda p: p == pid)

    # 1. Without webhook key -> live helper is reused.
    terminated: list[int] = []
    spawned: list[list[str]] = []
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        expected_script_hash=shash,
        terminate_fn=lambda p: (terminated.append(p) or True),
        process_identity_fn=lambda p, sp: p == pid and sp == state_path,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert (ok, err) == (True, None)
    assert terminated == []
    assert spawned == []

    # 2. AGENT_BUS_WEBHOOK_KEY is added -> helper must be recycled so it joins cos.webhooks.
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_KEY", generate_key())
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        expected_script_hash=shash,
        terminate_fn=lambda p: (terminated.append(p) or True),
        process_identity_fn=lambda p, sp: p == pid and sp == state_path,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert (ok, err) == (True, None)
    assert terminated == [pid]
    assert len(spawned) == 1

    # 3. Helper now reports topics including cos.webhooks -> reused while env matches.
    bw._write_json_atomic(
        status_p,
        {
            "pid": pid,
            "topic": topic,
            "extra_topics": [],
            "topics": [topic, "cos.webhooks"],
            "status": "connected",
            "script_hash": shash,
        },
    )
    terminated.clear()
    spawned.clear()
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        expected_script_hash=shash,
        terminate_fn=lambda p: (terminated.append(p) or True),
        process_identity_fn=lambda p, sp: p == pid and sp == state_path,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert (ok, err) == (True, None)
    assert terminated == []
    assert spawned == []

    # 4. AGENT_BUS_WEBHOOK_TOPIC changes -> recycled.
    monkeypatch.setenv("AGENT_BUS_WEBHOOK_TOPIC", "custom.webhooks")
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        expected_script_hash=shash,
        terminate_fn=lambda p: (terminated.append(p) or True),
        process_identity_fn=lambda p, sp: p == pid and sp == state_path,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert (ok, err) == (True, None)
    assert terminated == [pid]
    assert len(spawned) == 1

    # 5. Legacy status.json without 'topics' key is also recycled when webhook key is active.
    monkeypatch.delenv("AGENT_BUS_WEBHOOK_TOPIC", raising=False)
    bw._write_json_atomic(
        status_p,
        {
            "pid": pid,
            "topic": topic,
            "extra_topics": [],
            "status": "connected",
            "script_hash": shash,
        },
    )
    terminated.clear()
    spawned.clear()
    ok, err = bw.ensure_bus_spool_daemon(
        state_path=state_path,
        topic=topic,
        expected_script_hash=shash,
        terminate_fn=lambda p: (terminated.append(p) or True),
        process_identity_fn=lambda p, sp: p == pid and sp == state_path,
        popen_fn=lambda cmd, **kw: spawned.append(list(cmd)),
    )
    assert (ok, err) == (True, None)
    assert terminated == [pid]
    assert len(spawned) == 1








