"""Envelope schemas and validation for the Plane 1 agent event bus."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

ENVELOPE_VERSION = 1
DEFAULT_ALGORITHM = "AES-256-GCM"
DEFAULT_MAX_PAYLOAD_BYTES = 4096
MAX_WIRE_ENVELOPE_BYTES = 16384
TOPIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
VALID_KINDS = frozenset({"wake", "coord", "heartbeat", "event", "rollover"})


class EnvelopeError(ValueError):
    """Raised when an envelope or topic fails validation."""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def validate_topic(topic: str) -> str:
    if not isinstance(topic, str) or not TOPIC_RE.match(topic):
        raise EnvelopeError(
            "Invalid topic: must be 1-128 chars matching ^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
        )
    return topic


def validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        allowed = ", ".join(sorted(VALID_KINDS))
        raise EnvelopeError(f"Invalid kind {kind!r}: must be one of {allowed}")
    return kind


@dataclass(frozen=True)
class Envelope:
    """Plaintext coordination/wake envelope before client-side encryption."""

    topic: str
    sender: str
    payload: dict[str, Any] = field(default_factory=dict)
    kind: str = "wake"
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ts: str = field(default_factory=utc_now_iso)
    v: int = ENVELOPE_VERSION
    seq: int | None = None

    def __post_init__(self) -> None:
        validate_topic(self.topic)
        validate_kind(self.kind)
        if not isinstance(self.sender, str) or not self.sender.strip():
            raise EnvelopeError("sender must be a non-empty string")
        if not isinstance(self.payload, dict):
            raise EnvelopeError("payload must be a JSON object (dict)")
        if not isinstance(self.id, str) or not self.id.strip():
            raise EnvelopeError("id must be a non-empty string")
        if self.v != ENVELOPE_VERSION:
            raise EnvelopeError(f"Unsupported envelope version: {self.v}")
        if self.seq is not None and (not isinstance(self.seq, int) or self.seq < 0):
            raise EnvelopeError("seq must be a non-negative integer or None")

    def validate_size(self, max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES) -> None:
        encoded = json.dumps(self.payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(encoded) > max_payload_bytes:
            raise EnvelopeError(
                f"Payload size {len(encoded)} exceeds content-free limit of {max_payload_bytes} bytes"
            )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "v": self.v,
            "id": self.id,
            "topic": self.topic,
            "kind": self.kind,
            "sender": self.sender,
            "ts": self.ts,
            "payload": self.payload,
        }
        if self.seq is not None:
            data["seq"] = self.seq
        return data

    def with_seq(self, seq: int) -> Envelope:
        return Envelope(
            v=self.v,
            id=self.id,
            topic=self.topic,
            kind=self.kind,
            sender=self.sender,
            ts=self.ts,
            payload=self.payload,
            seq=seq,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Envelope:
        if not isinstance(data, dict):
            raise EnvelopeError("Envelope data must be a dict")
        try:
            return cls(
                v=int(data.get("v", ENVELOPE_VERSION)),
                id=str(data["id"]),
                topic=str(data["topic"]),
                kind=str(data.get("kind", "wake")),
                sender=str(data["sender"]),
                ts=str(data["ts"]),
                payload=data.get("payload", {}),
                seq=data.get("seq"),
            )
        except KeyError as exc:
            raise EnvelopeError(f"Missing required envelope field: {exc.args[0]}") from exc


@dataclass(frozen=True)
class EncryptedEnvelope:
    """Wire-level encrypted envelope carried by transports and stored in Cosmos DB."""

    id: str
    topic: str
    ts: str
    kid: str
    nonce: str
    ciphertext: str
    alg: str = DEFAULT_ALGORITHM
    v: int = ENVELOPE_VERSION
    seq: int | None = None
    ttl: int | None = None

    def __post_init__(self) -> None:
        validate_topic(self.topic)
        if self.v != ENVELOPE_VERSION:
            raise EnvelopeError(f"Unsupported encrypted envelope version: {self.v}")
        if self.alg != DEFAULT_ALGORITHM:
            raise EnvelopeError(f"Unsupported encryption algorithm: {self.alg}")
        if not isinstance(self.id, str) or not self.id.strip():
            raise EnvelopeError("id must be a non-empty string")
        if not isinstance(self.kid, str) or not self.kid.strip():
            raise EnvelopeError("kid must be a non-empty string")
        if not isinstance(self.nonce, str) or not self.nonce.strip():
            raise EnvelopeError("nonce must be a non-empty base64url string")
        if not isinstance(self.ciphertext, str) or not self.ciphertext.strip():
            raise EnvelopeError("ciphertext must be a non-empty base64url string")
        if self.seq is not None and (not isinstance(self.seq, int) or self.seq < 0):
            raise EnvelopeError("seq must be a non-negative integer or None")
        if self.ttl is not None and (not isinstance(self.ttl, int) or self.ttl <= 0):
            raise EnvelopeError("ttl must be a positive integer (seconds) or None")

    def aad_bytes(self) -> bytes:
        """Canonical Associated Authenticated Data binding metadata to ciphertext."""
        aad_obj = {
            "v": self.v,
            "id": self.id,
            "topic": self.topic,
            "alg": self.alg,
            "kid": self.kid,
        }
        return json.dumps(aad_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")

    def with_seq(self, seq: int) -> EncryptedEnvelope:
        return EncryptedEnvelope(
            v=self.v,
            id=self.id,
            topic=self.topic,
            ts=self.ts,
            alg=self.alg,
            kid=self.kid,
            nonce=self.nonce,
            ciphertext=self.ciphertext,
            seq=seq,
            ttl=self.ttl,
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "v": self.v,
            "id": self.id,
            "topic": self.topic,
            "ts": self.ts,
            "alg": self.alg,
            "kid": self.kid,
            "nonce": self.nonce,
            "ciphertext": self.ciphertext,
        }
        if self.seq is not None:
            data["seq"] = self.seq
        if self.ttl is not None:
            data["ttl"] = self.ttl
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EncryptedEnvelope:
        if not isinstance(data, dict):
            raise EnvelopeError("Encrypted envelope data must be a dict")
        if "payload" in data:
            raise EnvelopeError("Encrypted envelope must not contain a plaintext 'payload' field")
        try:
            return cls(
                v=int(data.get("v", ENVELOPE_VERSION)),
                id=str(data["id"]),
                topic=str(data["topic"]),
                ts=str(data["ts"]),
                alg=str(data.get("alg", DEFAULT_ALGORITHM)),
                kid=str(data["kid"]),
                nonce=str(data["nonce"]),
                ciphertext=str(data["ciphertext"]),
                seq=data.get("seq"),
                ttl=data.get("ttl"),
            )
        except KeyError as exc:
            raise EnvelopeError(
                f"Missing required encrypted envelope field: {exc.args[0]}"
            ) from exc
