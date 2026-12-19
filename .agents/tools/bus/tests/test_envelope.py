"""Unit tests for Envelope and EncryptedEnvelope validation."""

from __future__ import annotations

import pytest

from tools.bus.envelope import EncryptedEnvelope, Envelope, EnvelopeError, validate_topic


@pytest.mark.parametrize(
    "topic",
    ["fleet.wake", "agent:coord-1", "a", "A_B.C:D-1"],
)
def test_valid_topics(topic: str) -> None:
    assert validate_topic(topic) == topic


@pytest.mark.parametrize(
    "topic",
    ["", " ", ".leading-dot", "-leading-dash", "has space", "bad/slash", "x" * 129],
)
def test_invalid_topics(topic: str) -> None:
    with pytest.raises(EnvelopeError):
        validate_topic(topic)


def test_envelope_validation_and_round_trip() -> None:
    env = Envelope(topic="fleet.wake", sender="node-1", kind="heartbeat", payload={"ok": True})
    restored = Envelope.from_dict(env.to_dict())
    assert restored == env

    with pytest.raises(EnvelopeError):
        Envelope(topic="fleet.wake", sender="node-1", kind="invalid")
    with pytest.raises(EnvelopeError):
        Envelope(topic="fleet.wake", sender="  ")
    with pytest.raises(EnvelopeError):
        Envelope(topic="fleet.wake", sender="node-1", seq=-1)


def test_encrypted_envelope_rejects_plaintext_payload() -> None:
    raw = {
        "v": 1,
        "id": "abc",
        "topic": "fleet.wake",
        "ts": "2026-12-18T00:00:00Z",
        "alg": "AES-256-GCM",
        "kid": "12345678",
        "nonce": "bm9uY2U",
        "ciphertext": "Y3Q",
        "payload": {"leak": "forbidden"},
    }
    with pytest.raises(EnvelopeError, match="plaintext"):
        EncryptedEnvelope.from_dict(raw)
