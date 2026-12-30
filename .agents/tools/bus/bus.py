"""High-level pluggable AgentBus with client-side AES-256-GCM and dedup/replay."""

from __future__ import annotations

import json
import socket
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .crypto import decrypt_envelope, encrypt_envelope, key_id
from .envelope import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    EncryptedEnvelope,
    Envelope,
    validate_topic,
)
from .transport import BusTransport

MessageHandler = Callable[[Envelope], None]


class _SeenTracker:
    """Bounded FIFO set for deduplicating envelopes across replay and live streams."""

    def __init__(self, max_size: int = 2048) -> None:
        self._max_size = max_size
        self._seen: OrderedDict[str, None] = OrderedDict()

    def add_if_new(self, key: str) -> bool:
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > self._max_size:
            self._seen.popitem(last=False)
        return True


class AgentBus:
    """Uniform publish / subscribe / replay interface over any BusTransport."""

    def __init__(
        self,
        transport: BusTransport,
        key: bytes,
        *,
        sender: str | None = None,
        extra_keys: Sequence[bytes] = (),
        receive_keys_by_topic: dict[str, bytes] | None = None,
        max_payload_bytes: int | None = DEFAULT_MAX_PAYLOAD_BYTES,
        state_path: Path | str | None = None,
        dedup_window: int = 2048,
    ) -> None:
        self._transport = transport
        self._key = key
        self._receive_keys = dict(receive_keys_by_topic or {})
        self._keys_by_kid: dict[str, bytes] = {key_id(key): key}
        for extra in extra_keys:
            self._keys_by_kid[key_id(extra)] = extra
        self._sender = sender or socket.gethostname() or "agent"
        self._max_payload_bytes = max_payload_bytes
        self._state_path = Path(state_path) if state_path is not None else None
        self._lock = threading.Lock()
        self._watermarks: dict[str, int] = {}
        self._seen = _SeenTracker(max_size=dedup_window)
        if self._state_path is not None:
            self._load_state()

    @property
    def watermarks(self) -> dict[str, int]:
        with self._lock:
            return dict(self._watermarks)

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("watermarks"), dict):
                for topic, seq in raw["watermarks"].items():
                    if isinstance(topic, str) and isinstance(seq, int) and seq >= 0:
                        self._watermarks[topic] = seq
        except (OSError, json.JSONDecodeError):
            pass

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"watermarks": self._watermarks}, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self._state_path)

    def _record_and_check_new(self, envelope: Envelope) -> bool:
        dedup_key = f"{envelope.topic}:{envelope.id}"
        with self._lock:
            if not self._seen.add_if_new(dedup_key):
                return False
            if envelope.seq is not None:
                prev = self._watermarks.get(envelope.topic, 0)
                if envelope.seq > prev:
                    self._watermarks[envelope.topic] = envelope.seq
                    self._save_state()
            return True

    def publish(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        *,
        kind: str = "wake",
        sender: str | None = None,
        ttl: int | None = None,
    ) -> Envelope:
        """Encrypt and publish a message to ``topic``; returns envelope with ``seq``."""
        envelope = Envelope(
            topic=validate_topic(topic),
            sender=sender or self._sender,
            kind=kind,
            payload=dict(payload) if payload is not None else {},
        )
        encrypted = encrypt_envelope(
            envelope,
            self._key,
            ttl=ttl,
            max_payload_bytes=self._max_payload_bytes,
        )
        published = self._transport.publish(topic, encrypted)
        if published.seq is not None:
            return envelope.with_seq(published.seq)
        return envelope

    def _decrypt(self, encrypted: EncryptedEnvelope) -> Envelope:
        # Ingress keys must never authorize board messages.
        if encrypted.topic in self._receive_keys:
            key = self._receive_keys[encrypted.topic]
            return decrypt_envelope(encrypted, keys_by_kid={key_id(key): key})
        return decrypt_envelope(encrypted, self._key, keys_by_kid=self._keys_by_kid)

    def replay(
        self,
        topic: str,
        since_seq: int | None = None,
        *,
        limit: int = 100,
        deduplicate: bool = True,
    ) -> list[Envelope]:
        """Fetch and decrypt missed envelopes for ``topic`` after ``since_seq``."""
        validate_topic(topic)
        if since_seq is None:
            with self._lock:
                since_seq = self._watermarks.get(topic, 0)
        raw_items = self._transport.replay(topic, since_seq=since_seq, limit=limit)
        result: list[Envelope] = []
        for enc in raw_items:
            env = self._decrypt(enc)
            if not deduplicate or self._record_and_check_new(env):
                result.append(env)
        return result

    def subscribe(
        self,
        topics: Sequence[str],
        handler: MessageHandler,
        *,
        catch_up: bool = True,
        since_seqs: dict[str, int] | None = None,
        replay_limit: int = 100,
        stop_event: threading.Event | None = None,
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        """Subscribe to topics with automatic decryption, dedup, and reconnect replay."""
        normalized = [validate_topic(t) for t in topics]
        if since_seqs:
            with self._lock:
                for topic, seq in since_seqs.items():
                    if topic in normalized and seq >= 0:
                        self._watermarks[topic] = max(self._watermarks.get(topic, 0), seq)

        def _deliver(encrypted: EncryptedEnvelope) -> None:
            env = self._decrypt(encrypted)
            if self._record_and_check_new(env):
                handler(env)

        def _on_connected() -> None:
            if on_connected is not None:
                on_connected()
            if not catch_up:
                return
            for topic in normalized:
                missed = self.replay(topic, limit=replay_limit, deduplicate=True)
                for env in missed:
                    handler(env)

        self._transport.subscribe(
            normalized,
            _deliver,
            stop_event=stop_event,
            on_connected=_on_connected,
        )

    def close(self) -> None:
        self._transport.close()
