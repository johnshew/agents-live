"""Unit tests for AzureWebPubSubTransport (HTTP, WebSocket frames, reconnect/replay dedup)."""

from __future__ import annotations

import io
import json
import threading
import urllib.request
from typing import Any

import pytest

from tools.bus.azure_webpubsub import (
    WEBPUBSUB_SUBPROTOCOL,
    AzureWebPubSubConfig,
    AzureWebPubSubTransport,
)
from tools.bus.bus import AgentBus
from tools.bus.crypto import decode_key, encrypt_envelope, generate_key
from tools.bus.envelope import Envelope


class _FakeHttpResponse:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(body).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeWebSocket:
    def __init__(self, frames: list[str | Exception]) -> None:
        self._frames = list(frames)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def recv(self, timeout: float | None = None) -> str | None:
        if not self._frames:
            return None
        nxt = self._frames.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def close(self) -> None:
        self.closed = True


def test_http_negotiate_publish_replay_bearer_and_hmac() -> None:
    key = decode_key(generate_key())
    seen_requests: list[urllib.request.Request] = []

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        seen_requests.append(req)
        if req.full_url.endswith("/negotiate"):
            return _FakeHttpResponse(
                {"url": "wss://demo.webpubsub.azure.com/client/hubs/agentbus?access_token=abc", "topics": ["fleet.wake"]}
            )
        if req.full_url.endswith("/publish"):
            body = json.loads(req.data.decode("utf-8"))
            body["seq"] = 42
            return _FakeHttpResponse({"seq": 42, "envelope": body})
        if "/replay?" in req.full_url:
            env = encrypt_envelope(Envelope(topic="fleet.wake", sender="a", payload={"r": 1}), key).with_seq(42)
            return _FakeHttpResponse({"envelopes": [env.to_dict()]})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    # Bearer mode
    t_bearer = AzureWebPubSubTransport(
        AzureWebPubSubConfig(api_base_url="https://func.example/api", auth_token="secret-1"),
        http_opener=opener,
    )
    neg = t_bearer.negotiate(["fleet.wake"])
    assert neg.url.startswith("wss://demo.webpubsub.azure.com")
    assert seen_requests[-1].headers["Authorization"] == "Bearer secret-1"

    bus = AgentBus(t_bearer, key, sender="host-a")
    pub = bus.publish("fleet.wake", {"k": "v"})
    assert pub.seq == 42
    replayed = bus.replay("fleet.wake", since_seq=0)
    assert len(replayed) == 1 and replayed[0].seq == 42

    # HMAC mode
    t_hmac = AzureWebPubSubTransport(
        AzureWebPubSubConfig(
            api_base_url="https://func.example/api",
            auth_token="secret-hmac",
            auth_mode="hmac",
        ),
        http_opener=opener,
    )
    t_hmac.negotiate(["fleet.wake"])
    hdrs = {k.lower(): v for k, v in seen_requests[-1].headers.items()}
    assert "x-bus-timestamp" in hdrs
    assert "x-bus-signature" in hdrs
    assert "authorization" not in hdrs


def test_subscribe_reconnect_replay_and_dedup() -> None:
    key = decode_key(generate_key())
    e1 = encrypt_envelope(Envelope(topic="fleet.wake", sender="a", payload={"n": 1}), key).with_seq(1)
    e2 = encrypt_envelope(Envelope(topic="fleet.wake", sender="a", payload={"n": 2}), key).with_seq(2)
    e3 = encrypt_envelope(Envelope(topic="fleet.wake", sender="a", payload={"n": 3}), key).with_seq(3)

    replay_calls = 0

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHttpResponse:
        nonlocal replay_calls
        if req.full_url.endswith("/negotiate"):
            return _FakeHttpResponse(
                {"url": "wss://demo.webpubsub.azure.com/client/hubs/agentbus?access_token=t"}
            )
        if "/replay?" in req.full_url:
            replay_calls += 1
            # First connect: replay returns e1; second connect (after drop): returns e1, e2 (overlap!)
            items = [e1.to_dict()] if replay_calls == 1 else [e1.to_dict(), e2.to_dict()]
            return _FakeHttpResponse({"envelopes": items})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    frame_e1_dup = json.dumps({"type": "message", "from": "group", "group": "fleet.wake", "dataType": "json", "data": e1.to_dict()})
    frame_ack = json.dumps({"type": "ack", "ackId": 1, "success": True})
    frame_e3 = json.dumps({"type": "message", "from": "group", "group": "fleet.wake", "dataType": "json", "data": e3.to_dict()})

    stop = threading.Event()
    ws_instances: list[_FakeWebSocket] = []

    def ws_factory(url: str, subprotocols: list[str]) -> _FakeWebSocket:
        assert subprotocols == [WEBPUBSUB_SUBPROTOCOL]
        if len(ws_instances) == 0:
            # First connection: ack, duplicate e1, then abrupt disconnect
            ws = _FakeWebSocket([frame_ack, frame_e1_dup, ConnectionResetError("dropped")])
        else:
            # Second connection: delivers e3, then stop
            ws = _FakeWebSocket([frame_ack, frame_e3])
        ws_instances.append(ws)
        return ws

    sleeps: list[float] = []
    transport = AzureWebPubSubTransport(
        AzureWebPubSubConfig(
            api_base_url="https://func.example/api",
            auth_token="tok",
            reconnect_base_delay=0.5,
            max_reconnect_attempts=3,
        ),
        http_opener=opener,
        ws_factory=ws_factory,
        sleep_fn=sleeps.append,
        jitter_fn=lambda _a, _b: 0.0,
    )
    bus = AgentBus(transport, key, sender="sub")

    delivered: list[Envelope] = []

    def on_msg(env: Envelope) -> None:
        delivered.append(env)
        if env.seq == 3:
            stop.set()

    bus.subscribe(["fleet.wake"], on_msg, catch_up=True, stop_event=stop)

    # e1 from initial replay (live dup suppressed), e2 from reconnect replay, e3 from live ws
    assert [m.payload["n"] for m in delivered] == [1, 2, 3]
    assert [m.seq for m in delivered] == [1, 2, 3]
    assert len(ws_instances) == 2
    assert ws_instances[0].sent[0]["type"] == "joinGroup"
    assert ws_instances[0].sent[0]["group"] == "fleet.wake"
    assert replay_calls == 2
