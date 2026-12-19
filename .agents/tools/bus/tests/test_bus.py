"""Unit tests for the pluggable AgentBus interface, watermarks, and dedup."""

from __future__ import annotations

import threading
from pathlib import Path

from tools.bus.bus import AgentBus
from tools.bus.crypto import decode_key, generate_key
from tools.bus.envelope import Envelope
from tools.bus.transport import InMemoryTransport


def test_publish_and_replay_with_in_memory_transport() -> None:
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    bus = AgentBus(transport, key, sender="host-a")

    e1 = bus.publish("fleet.wake", {"ref": "1"})
    e2 = bus.publish("fleet.wake", {"ref": "2"}, kind="coord")
    e3 = bus.publish("fleet.other", {"ref": "3"})

    assert e1.seq == 1
    assert e2.seq == 2
    assert e3.seq == 1

    replayed = bus.replay("fleet.wake", since_seq=0)
    assert [m.seq for m in replayed] == [1, 2]
    assert [m.payload["ref"] for m in replayed] == ["1", "2"]

    # Replay from watermark returns only newer items
    e4 = bus.publish("fleet.wake", {"ref": "4"})
    assert e4.seq == 3
    delta = bus.replay("fleet.wake")
    assert [m.seq for m in delta] == [3]


def test_subscribe_catchup_dedup_and_watermark_persistence(tmp_path: Path) -> None:
    transport = InMemoryTransport()
    key = decode_key(generate_key())
    state_file = tmp_path / "bus-state.json"

    pub = AgentBus(transport, key, sender="publisher")
    pub.publish("fleet.wake", {"step": 1})
    pub.publish("fleet.wake", {"step": 2})

    received: list[Envelope] = []
    stop = threading.Event()

    sub = AgentBus(transport, key, sender="subscriber", state_path=state_file)
    thread = threading.Thread(
        target=sub.subscribe,
        args=(["fleet.wake"], received.append),
        kwargs={"catch_up": True, "stop_event": stop},
        daemon=True,
    )
    thread.start()

    # Wait briefly for catch-up, then publish live message
    import time

    deadline = time.time() + 2.0
    while len(received) < 2 and time.time() < deadline:
        time.sleep(0.01)

    pub.publish("fleet.wake", {"step": 3})
    deadline = time.time() + 2.0
    while len(received) < 3 and time.time() < deadline:
        time.sleep(0.01)

    stop.set()
    thread.join(timeout=2.0)

    assert [m.payload["step"] for m in received] == [1, 2, 3]
    assert sub.watermarks["fleet.wake"] == 3
    assert state_file.is_file()

    # A restarted subscriber using the same state file resumes from seq=3
    pub.publish("fleet.wake", {"step": 4})
    resumed = AgentBus(transport, key, sender="subscriber", state_path=state_file)
    assert resumed.watermarks["fleet.wake"] == 3
    missed = resumed.replay("fleet.wake")
    assert [m.payload["step"] for m in missed] == [4]
