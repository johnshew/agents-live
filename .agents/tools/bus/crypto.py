"""Client-side AES-256-GCM envelope encryption for the Plane 1 agent bus."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from .envelope import (
    DEFAULT_ALGORITHM,
    DEFAULT_MAX_PAYLOAD_BYTES,
    EncryptedEnvelope,
    Envelope,
    EnvelopeError,
)

KEY_BYTES = 32
NONCE_BYTES = 12
DEFAULT_KEY_ENV = "AGENT_BUS_KEY"
DEFAULT_KEY_FILE_ENV = "AGENT_BUS_KEY_FILE"


class CryptoError(ValueError):
    """Raised on key loading, encryption, or decryption failures."""


class DecryptionError(CryptoError):
    """Raised when an encrypted envelope cannot be authenticated or decrypted."""


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise CryptoError("Base64 value must be a non-empty string")
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise CryptoError("Invalid base64 encoding") from exc


def _get_aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise CryptoError(
            "The 'cryptography' package is required for AES-256-GCM encryption. "
            "Install it with: pip install cryptography (or uv run --with cryptography)"
        ) from exc
    return AESGCM


def generate_key() -> str:
    """Generate a new 256-bit random key encoded as base64url."""
    return _b64url_encode(os.urandom(KEY_BYTES))


def decode_key(key_b64: str) -> bytes:
    """Decode a base64 or base64url 256-bit key."""
    raw = _b64url_decode(key_b64.strip())
    if len(raw) != KEY_BYTES:
        raise CryptoError(f"Expected {KEY_BYTES}-byte AES-256 key, got {len(raw)} bytes")
    return raw


def load_key(
    key_b64: str | None = None,
    *,
    env_var: str = DEFAULT_KEY_ENV,
    key_file: Path | str | None = None,
    key_file_env: str = DEFAULT_KEY_FILE_ENV,
) -> bytes:
    """Load a 256-bit key from explicit value, env var, or file."""
    candidate = key_b64.strip() if isinstance(key_b64, str) else None
    if not candidate:
        candidate = (os.environ.get(env_var) or "").strip() or None
    if not candidate:
        resolved_file: Path | str | None = key_file
        if resolved_file is None:
            resolved_file = (os.environ.get(key_file_env) or "").strip() or None
        if resolved_file is not None:
            path = Path(resolved_file)
            if not path.is_file():
                raise CryptoError(f"Key file not found: {path}")
            candidate = path.read_text(encoding="utf-8").strip()
    if not candidate:
        raise CryptoError(
            f"No bus encryption key configured (pass key_b64, set {env_var} or {key_file_env}, or provide key_file)"
        )
    return decode_key(candidate)


def key_id(key: bytes) -> str:
    """Return a non-secret 8-hex-char fingerprint for key rotation."""
    if len(key) != KEY_BYTES:
        raise CryptoError(f"Expected {KEY_BYTES}-byte key, got {len(key)} bytes")
    return hashlib.sha256(key).hexdigest()[:8]


def encrypt_envelope(
    envelope: Envelope,
    key: bytes,
    *,
    ttl: int | None = None,
    max_payload_bytes: int | None = DEFAULT_MAX_PAYLOAD_BYTES,
) -> EncryptedEnvelope:
    """Encrypt an Envelope using AES-256-GCM with metadata bound as AAD."""
    if len(key) != KEY_BYTES:
        raise CryptoError(f"Expected {KEY_BYTES}-byte AES-256 key, got {len(key)} bytes")
    if max_payload_bytes is not None:
        envelope.validate_size(max_payload_bytes)

    kid = key_id(key)
    nonce = os.urandom(NONCE_BYTES)
    plaintext = json.dumps(envelope.to_dict(), separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    stub = EncryptedEnvelope(
        v=envelope.v,
        id=envelope.id,
        topic=envelope.topic,
        ts=envelope.ts,
        alg=DEFAULT_ALGORITHM,
        kid=kid,
        nonce=_b64url_encode(nonce),
        ciphertext="placeholder",
        seq=envelope.seq,
        ttl=ttl,
    )
    aad = stub.aad_bytes()
    aesgcm = _get_aesgcm()(key)
    ct = aesgcm.encrypt(nonce, plaintext, aad)
    return EncryptedEnvelope(
        v=envelope.v,
        id=envelope.id,
        topic=envelope.topic,
        ts=envelope.ts,
        alg=DEFAULT_ALGORITHM,
        kid=kid,
        nonce=_b64url_encode(nonce),
        ciphertext=_b64url_encode(ct),
        seq=envelope.seq,
        ttl=ttl,
    )


def decrypt_envelope(
    encrypted: EncryptedEnvelope,
    key: bytes | None = None,
    *,
    keys_by_kid: dict[str, bytes] | None = None,
) -> Envelope:
    """Authenticate and decrypt an EncryptedEnvelope using AES-256-GCM."""
    selected_key: bytes | None = None
    if keys_by_kid and encrypted.kid in keys_by_kid:
        selected_key = keys_by_kid[encrypted.kid]
    elif key is not None:
        if key_id(key) != encrypted.kid and keys_by_kid is not None:
            raise DecryptionError(f"Unknown key id: {encrypted.kid}")
        selected_key = key
    else:
        raise DecryptionError(f"No decryption key available for kid={encrypted.kid!r}")

    if len(selected_key) != KEY_BYTES:
        raise DecryptionError(f"Invalid decryption key length: {len(selected_key)}")

    try:
        nonce = _b64url_decode(encrypted.nonce)
        ct = _b64url_decode(encrypted.ciphertext)
    except CryptoError as exc:
        raise DecryptionError(f"Malformed base64 in encrypted envelope: {exc}") from exc

    if len(nonce) != NONCE_BYTES:
        raise DecryptionError(f"Expected {NONCE_BYTES}-byte nonce, got {len(nonce)} bytes")

    aad = encrypted.aad_bytes()
    aesgcm = _get_aesgcm()(selected_key)
    try:
        plaintext = aesgcm.decrypt(nonce, ct, aad)
    except Exception as exc:
        raise DecryptionError("AES-256-GCM authentication or decryption failed") from exc

    try:
        data = json.loads(plaintext.decode("utf-8"))
        envelope = Envelope.from_dict(data)
    except (UnicodeDecodeError, json.JSONDecodeError, EnvelopeError) as exc:
        raise DecryptionError(f"Decrypted payload is not a valid envelope: {exc}") from exc

    if envelope.topic != encrypted.topic or envelope.id != encrypted.id:
        raise DecryptionError("Inner envelope metadata does not match outer encrypted envelope")

    if encrypted.seq is not None and envelope.seq != encrypted.seq:
        envelope = envelope.with_seq(encrypted.seq)
    return envelope
