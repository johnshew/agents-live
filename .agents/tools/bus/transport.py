"""Pluggable transport interface and in-memory reference transport."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Sequence

from .envelope import EncryptedEnvelope, validate_topic

EncryptedHandler = Callable[[EncryptedEnvelope], None]
ReconnectCallback = Callable[[], None]


class TransportError(RuntimeError):
    """Raised when a bus transport operation fails."""


class BusTransport(ABC):
    """Pluggable transport contract for Plane 1 agent bus implementations.

    All transports carry already-encrypted ``EncryptedEnvelope`` instances so
    that no transport implementation ever needs to be trusted with plaintext.
    """

    @abstractmethod
    def publish(self, topic: str, envelope: EncryptedEnvelope) -> EncryptedEnvelope:
        """Publish an encrypted envelope and return it with assigned ``seq``."""

    @abstractmethod
    def subscribe(
        self,
        topics: Sequence[str],
        handler: EncryptedHandler,
        *,
        stop_event: threading.Event | None = None,
        on_connected: ReconnectCallback | None = None,
    ) -> None:
        """Subscribe to one or more topics, invoking ``handler`` per message.

        Implementations should invoke ``on_connected`` after each (re)connect
        and group join so callers can run replay catch-up without missing events.
        """

    @abstractmethod
    def replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[EncryptedEnvelope]:
        """Return ordered envelopes with ``seq > since_seq`` for a topic."""

    def close(self) -> None:
        """Release any underlying resources."""


class InMemoryTransport(BusTransport):
    """Thread-safe in-memory transport for unit tests and local prototyping."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq: dict[str, int] = defaultdict(int)
        self._log: dict[str, list[EncryptedEnvelope]] = defaultdict(list)
        self._subscribers: dict[str, list[EncryptedHandler]] = defaultdict(list)

    def publish(self, topic: str, envelope: EncryptedEnvelope) -> EncryptedEnvelope:
        validate_topic(topic)
        with self._lock:
            self._seq[topic] += 1
            assigned = envelope.with_seq(self._seq[topic])
            self._log[topic].append(assigned)
            handlers = list(self._subscribers.get(topic, ()))
        for handler in handlers:
            handler(assigned)
        return assigned

    def subscribe(
        self,
        topics: Sequence[str],
        handler: EncryptedHandler,
        *,
        stop_event: threading.Event | None = None,
        on_connected: ReconnectCallback | None = None,
    ) -> None:
        normalized = [validate_topic(t) for t in topics]
        with self._lock:
            for topic in normalized:
                self._subscribers[topic].append(handler)
        try:
            if on_connected is not None:
                on_connected()
            if stop_event is not None:
                stop_event.wait()
        finally:
            if stop_event is not None:
                with self._lock:
                    for topic in normalized:
                        if handler in self._subscribers[topic]:
                            self._subscribers[topic].remove(handler)

    def replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[EncryptedEnvelope]:
        validate_topic(topic)
        with self._lock:
            items = [env for env in self._log.get(topic, ()) if (env.seq or 0) > since_seq]
        return items[:limit]
