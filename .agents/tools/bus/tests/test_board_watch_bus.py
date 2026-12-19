"""Pytest integration tests for board_watch.py + Plane 1 encrypted AgentBus."""

from __future__ import annotations

import io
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
    topic = bw.default_bus_topic("johnshew/life", 426)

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
            repo="johnshew/life",
            issue=426,
            sender="host-bce24f2e",
            comment_id=201,
            created_at="2026-12-18T12:01:00Z",
            first_line="[knav @ copilot | host-bce24f2e | s-22222222] HANDOFF (TO: cos): done",
            topic=topic,
            bus_factory=lambda: AgentBus(transport, key),
        )
        assert published is True

    pub_thread = threading.Thread(target=_publisher, daemon=True)
    pub_thread.start()

    sleeps: list[float] = []
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="johnshew/life",
        issue=426,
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
        "[knav @ copilot | host-bce24f2e | s-22222222] HANDOFF (TO: cos): done"
    )

    # Next GitHub fallback poll sees comment 201 and does NOT emit it a second time.
    out2 = io.StringIO()
    rc2 = bw.run_watcher(
        repo="johnshew/life",
        issue=426,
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
                    "[knav @ copilot | host-bce24f2e | s-22222222] HANDOFF (TO: cos): done",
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
        topic="board.johnshew.life.426",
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
        repo="johnshew/life",
        issue=426,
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

