"""Unit tests for the Azure Functions glue API handlers (negotiate, publish, replay)."""

from __future__ import annotations

import hmac
import json
import time
import uuid

import pytest

from tools.bus.azure_webpubsub import sign_hmac_request
from tools.bus.crypto import decode_key, decrypt_envelope, encrypt_envelope, generate_key
from tools.bus.envelope import EncryptedEnvelope, Envelope
from tools.bus.functions.auth import BusAuthenticator
from tools.bus.functions.handlers import BusApiHandlers
from tools.bus.functions.pubsub import InMemoryPubSubFanout
from tools.bus.functions.store import InMemorySequenceStore


def _make_stack(tokens=("tok-1", "tok-2"), now: float = 1_700_000_000.0):
    clock_box = [now]
    store = InMemorySequenceStore(clock=lambda: clock_box[0])
    fanout = InMemoryPubSubFanout()
    auth = BusAuthenticator(list(tokens), clock=lambda: clock_box[0])
    handlers = BusApiHandlers(store, fanout, auth, default_ttl_seconds=3600)
    return handlers, store, fanout, clock_box


@pytest.mark.parametrize("source,kind", [("voipms", "sms"), ("graph", "change"), ("github", "change")])
def test_webhooks_authenticate_and_only_publish_generated_hints(monkeypatch, source, kind):
    handlers, store, fanout, _ = _make_stack()
    key = generate_key()
    monkeypatch.setenv("BUS_WEBHOOK_KEY", key)
    monkeypatch.setenv("BUS_WEBHOOK_TOPIC", "pilot.hints")
    monkeypatch.setenv("BUS_VOIPMS_TOKEN", "sms-secret")
    monkeypatch.setenv("BUS_GRAPH_CLIENT_STATE", "graph-secret")
    monkeypatch.setenv("BUS_GITHUB_SECRET", "github-secret")
    body = b'{"value":[{"clientState":"graph-secret","id":"private-id","subject":"private-subject","from":"private-sender","body":"private-body"}]}'
    signature = "sha256=" + hmac.digest(b"github-secret", body, "sha256").hex()
    headers = {"X-VoIPms-Token": "sms-secret", "X-Hub-Signature-256": signature}
    bad = body.replace(b"graph-secret", b"wrong")
    assert handlers.handle_webhook(source, {}, bad, {})[0] == 401
    if source == "github":
        assert handlers.handle_webhook(source, headers, body + b" ", {})[0] == 401
    if source == "voipms":
        assert handlers.handle_webhook(source, {}, body, {"token": "wrong"})[0] == 401
    assert not fanout.sent and not store.query_replay("pilot.hints")

    status, result = handlers.handle_webhook(source, headers, body, {})
    assert (status, result) == (202, {"accepted": True})
    wire, = store.query_replay("pilot.hints")
    assert fanout.sent == [("pilot.hints", wire)]
    inner = decrypt_envelope(EncryptedEnvelope.from_dict(wire), decode_key(key))
    assert inner.payload == {"source": source, "type": kind, "id": inner.id, "ts": inner.ts}
    assert uuid.UUID(inner.id).version == 4
    for data in (wire, inner.to_dict(), result):
        assert "private-" not in json.dumps(data)
        assert "secret" not in json.dumps(data)


def test_graph_validation_plain_text_without_backends(monkeypatch):
    func = pytest.importorskip("azure.functions")
    from tools.bus.functions import function_app

    monkeypatch.setattr(function_app, "_handlers", None)
    req = func.HttpRequest(method="POST", url="https://example.org/api/webhooks/graph",
                           params={"validationToken": "a+/ b"}, body=b"")
    response = function_app.graph(req)
    assert response.status_code == 200 and response.mimetype == "text/plain"
    assert response.get_body() == b"a+/ b"
    assert function_app._handlers is None


def test_graph_mixed_or_invalid_batches_do_not_publish(monkeypatch):
    handlers, store, fanout, _ = _make_stack()
    monkeypatch.setenv("BUS_GRAPH_CLIENT_STATE", "valid")
    monkeypatch.setenv("BUS_WEBHOOK_KEY", generate_key())
    monkeypatch.setenv("BUS_WEBHOOK_TOPIC", "pilot")
    for body in (b"invalid", b"[]", b'{"value":[]}', b'{"value":null}'):
        assert handlers.handle_webhook("graph", {}, body, {})[0] == 400
    mixed = b'{"value":[{"clientState":"valid"},{"clientState":"wrong"}]}'
    assert handlers.handle_webhook("graph", {}, mixed, {})[0] == 401
    monkeypatch.delenv("BUS_GRAPH_CLIENT_STATE")
    assert handlers.handle_webhook("graph", {}, b'{"value":[{}]}', {})[0] == 503
    assert not store.query_replay("pilot") and not fanout.sent


def test_auth_bearer_and_hmac_and_rejection() -> None:
    handlers, _store, _fanout, clock = _make_stack()
    body = json.dumps({"topics": ["fleet.wake"]}).encode("utf-8")

    # Missing auth -> 401
    status, _ = handlers.handle_negotiate({}, body)
    assert status == 401

    # Wrong bearer -> 401
    status, _ = handlers.handle_negotiate({"Authorization": "Bearer wrong"}, body)
    assert status == 401

    # Valid bearer -> 200
    status, resp = handlers.handle_negotiate({"Authorization": "Bearer tok-1"}, body)
    assert status == 200
    assert resp["url"].startswith("wss://")
    assert resp["topics"] == ["fleet.wake"]

    # Valid HMAC -> 200
    hmac_headers = sign_hmac_request("tok-2", "POST", "/api/negotiate", body, timestamp=int(clock[0]))
    status, resp = handlers.handle_negotiate(hmac_headers, body, path_and_query="/api/negotiate")
    assert status == 200
    assert resp["topics"] == ["fleet.wake"]

    # Expired HMAC timestamp -> 401
    stale_headers = sign_hmac_request(
        "tok-2", "POST", "/api/negotiate", body, timestamp=int(clock[0]) - 600
    )
    status, resp = handlers.handle_negotiate(stale_headers, body, path_and_query="/api/negotiate")
    assert status == 401
    assert "skew" in resp["detail"]


def test_publish_monotonic_seq_ttl_fanout_and_replay() -> None:
    handlers, _store, fanout, clock = _make_stack()
    key = decode_key(generate_key())
    auth_hdr = {"Authorization": "Bearer tok-1"}

    # Publish 2 messages to topic A and 1 to topic B
    e1 = encrypt_envelope(Envelope(topic="fleet.a", sender="h1", payload={"m": 1}), key, ttl=120)
    e2 = encrypt_envelope(Envelope(topic="fleet.a", sender="h1", payload={"m": 2}), key, ttl=3600)
    e3 = encrypt_envelope(Envelope(topic="fleet.b", sender="h2", payload={"m": 3}), key)

    s1, r1 = handlers.handle_publish(auth_hdr, e1.to_json().encode("utf-8"))
    s2, r2 = handlers.handle_publish(auth_hdr, e2.to_json().encode("utf-8"))
    s3, r3 = handlers.handle_publish(auth_hdr, e3.to_json().encode("utf-8"))

    assert (s1, r1["seq"]) == (200, 1)
    assert (s2, r2["seq"]) == (200, 2)
    assert (s3, r3["seq"]) == (200, 1)

    # Verify Web PubSub fanout received all 3 encrypted envelopes with assigned seq
    assert len(fanout.sent) == 3
    assert fanout.sent[0][0] == "fleet.a" and fanout.sent[0][1]["seq"] == 1
    assert fanout.sent[1][0] == "fleet.a" and fanout.sent[1][1]["seq"] == 2
    assert fanout.sent[2][0] == "fleet.b" and fanout.sent[2][1]["seq"] == 1

    # Replay all of fleet.a
    sr, rr = handlers.handle_replay(auth_hdr, {"topic": "fleet.a", "since_seq": "0"})
    assert sr == 200
    assert [item["seq"] for item in rr["envelopes"]] == [1, 2]
    decrypted = [decrypt_envelope(EncryptedEnvelope.from_dict(item), key) for item in rr["envelopes"]]
    assert [d.payload["m"] for d in decrypted] == [1, 2]

    # Advance clock past e1's 120s TTL -> only e2 remains in replay
    clock[0] += 180
    sr2, rr2 = handlers.handle_replay(auth_hdr, {"topic": "fleet.a", "since_seq": "0"})
    assert sr2 == 200
    assert [item["seq"] for item in rr2["envelopes"]] == [2]


def test_publish_rejects_unencrypted_or_invalid_envelopes() -> None:
    handlers, _store, _fanout, _clock = _make_stack()
    auth_hdr = {"Authorization": "Bearer tok-1"}

    # Plaintext payload rejected
    bad_plaintext = json.dumps({
        "v": 1, "id": "1", "topic": "fleet.wake", "ts": "2026-12-18T00:00:00Z",
        "alg": "AES-256-GCM", "kid": "12345678", "nonce": "abc", "ciphertext": "def",
        "payload": {"secret": "nope"},
    }).encode("utf-8")
    status, resp = handlers.handle_publish(auth_hdr, bad_plaintext)
    assert status == 400
    assert "plaintext" in resp["error"]

    # Wrong algorithm rejected
    bad_alg = json.dumps({
        "v": 1, "id": "1", "topic": "fleet.wake", "ts": "2026-12-18T00:00:00Z",
        "alg": "NONE", "kid": "12345678", "nonce": "abc", "ciphertext": "def",
    }).encode("utf-8")
    status, resp = handlers.handle_publish(auth_hdr, bad_alg)
    assert status == 400
    assert "algorithm" in resp["error"]

    # Invalid topic in replay rejected
    status, _ = handlers.handle_replay(auth_hdr, {"topic": "bad/topic", "since_seq": "0"})
    assert status == 400
