"""Unit tests for client-side AES-256-GCM envelope encryption."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from tools.bus.crypto import (
    CryptoError,
    DecryptionError,
    decode_key,
    decrypt_envelope,
    encrypt_envelope,
    generate_key,
    key_id,
    load_key,
)
from tools.bus.envelope import EncryptedEnvelope, Envelope, EnvelopeError


def test_generate_and_load_key_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_b64 = generate_key()
    raw = decode_key(key_b64)
    assert len(raw) == 32
    assert len(key_id(raw)) == 8

    # Env var source
    monkeypatch.setenv("AGENT_BUS_KEY", key_b64)
    assert load_key() == raw

    # File source (explicit)
    monkeypatch.delenv("AGENT_BUS_KEY", raising=False)
    monkeypatch.delenv("AGENT_BUS_KEY_FILE", raising=False)
    kf = tmp_path / "bus.key"
    kf.write_text(key_b64 + "\n", encoding="utf-8")
    assert load_key(key_file=kf) == raw

    # File source via AGENT_BUS_KEY_FILE env var (including when AGENT_BUS_KEY is blank)
    monkeypatch.setenv("AGENT_BUS_KEY", "   ")
    monkeypatch.setenv("AGENT_BUS_KEY_FILE", str(kf))
    assert load_key() == raw

    # Missing source
    monkeypatch.delenv("AGENT_BUS_KEY", raising=False)
    monkeypatch.delenv("AGENT_BUS_KEY_FILE", raising=False)
    with pytest.raises(CryptoError):
        load_key()


def test_invalid_key_lengths_rejected() -> None:
    short = base64.urlsafe_b64encode(b"too-short").decode("ascii")
    with pytest.raises(CryptoError, match="32-byte"):
        decode_key(short)


def test_aes_gcm_round_trip_and_unique_nonces() -> None:
    key = decode_key(generate_key())
    env = Envelope(
        topic="fleet.wake",
        sender="host-a",
        kind="wake",
        payload={"ref": "board#426", "action": "poll"},
    )
    enc1 = encrypt_envelope(env, key, ttl=3600)
    enc2 = encrypt_envelope(env, key, ttl=3600)

    assert enc1.nonce != enc2.nonce
    assert enc1.ciphertext != enc2.ciphertext
    assert enc1.kid == key_id(key)
    assert "board#426" not in enc1.to_json()

    dec = decrypt_envelope(enc1.with_seq(7), key)
    assert dec.id == env.id
    assert dec.topic == env.topic
    assert dec.sender == env.sender
    assert dec.payload == env.payload
    assert dec.seq == 7


def test_tampered_ciphertext_or_aad_rejected() -> None:
    key = decode_key(generate_key())
    env = Envelope(topic="fleet.wake", sender="host-a", payload={"ref": "1"})
    enc = encrypt_envelope(env, key)

    # Swap topic (AAD mismatch)
    swapped_topic = EncryptedEnvelope(
        v=enc.v,
        id=enc.id,
        topic="fleet.other",
        ts=enc.ts,
        alg=enc.alg,
        kid=enc.kid,
        nonce=enc.nonce,
        ciphertext=enc.ciphertext,
    )
    with pytest.raises(DecryptionError):
        decrypt_envelope(swapped_topic, key)

    # Flip bit in ciphertext
    ct_bytes = bytearray(base64.urlsafe_b64decode(enc.ciphertext + "==="))
    ct_bytes[0] ^= 0xFF
    tampered_ct = EncryptedEnvelope(
        v=enc.v,
        id=enc.id,
        topic=enc.topic,
        ts=enc.ts,
        alg=enc.alg,
        kid=enc.kid,
        nonce=enc.nonce,
        ciphertext=base64.urlsafe_b64encode(bytes(ct_bytes)).decode("ascii").rstrip("="),
    )
    with pytest.raises(DecryptionError):
        decrypt_envelope(tampered_ct, key)

    # Wrong key
    other_key = decode_key(generate_key())
    with pytest.raises(DecryptionError):
        decrypt_envelope(enc, other_key)


def test_key_rotation_with_keys_by_kid() -> None:
    old_key = decode_key(generate_key())
    new_key = decode_key(generate_key())
    env = Envelope(topic="fleet.coord", sender="host-a", kind="coord", payload={"seq_ref": 1})
    enc_old = encrypt_envelope(env, old_key)

    ring = {key_id(old_key): old_key, key_id(new_key): new_key}
    dec = decrypt_envelope(enc_old, new_key, keys_by_kid=ring)
    assert dec.id == env.id

    with pytest.raises(DecryptionError, match="Unknown key id"):
        decrypt_envelope(enc_old, new_key, keys_by_kid={key_id(new_key): new_key})


def test_content_free_payload_limit_enforced() -> None:
    key = decode_key(generate_key())
    env = Envelope(topic="fleet.wake", sender="host-a", payload={"blob": "x" * 5000})
    with pytest.raises(EnvelopeError, match="content-free limit"):
        encrypt_envelope(env, key)
