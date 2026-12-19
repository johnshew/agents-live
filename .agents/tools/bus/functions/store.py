"""Cosmos DB sequence + replay log store (and in-memory test double)."""

from __future__ import annotations

import os
import threading
import time
from collections import defaultdict
from typing import Any, Protocol


class SequenceStore(Protocol):
    """Stores encrypted envelopes with monotonic per-topic sequence numbers."""

    def append_envelope(
        self,
        topic: str,
        envelope: dict[str, Any],
        *,
        ttl_seconds: int,
    ) -> dict[str, Any]:
        """Assign monotonic seq for ``topic``, persist with TTL, return enriched envelope."""

    def query_replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return persisted envelopes for ``topic`` with ``seq > since_seq`` in order."""


class InMemorySequenceStore:
    """Thread-safe in-memory SequenceStore for unit tests and local runs."""

    def __init__(self, *, clock=time.time) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._seq: dict[str, int] = defaultdict(int)
        self._items: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)

    def append_envelope(
        self,
        topic: str,
        envelope: dict[str, Any],
        *,
        ttl_seconds: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq[topic] += 1
            seq = self._seq[topic]
            stored = dict(envelope)
            stored["seq"] = seq
            stored["ttl"] = ttl_seconds
            expires_at = self._clock() + ttl_seconds
            self._items[topic].append((expires_at, stored))
            return stored

    def query_replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            valid = [
                dict(env)
                for exp, env in self._items.get(topic, ())
                if exp > now and int(env["seq"]) > since_seq
            ]
        valid.sort(key=lambda e: int(e["seq"]))
        return valid[:limit]


class CosmosSequenceStore:
    """Cosmos DB SQL API store using per-topic optimistic concurrency for monotonic seq."""

    COUNTER_ID = "_seq"
    MAX_RETRIES = 12

    def __init__(
        self,
        container: Any,
        *,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        self._container = container
        self._max_retries = max_retries

    @classmethod
    def from_env(cls) -> CosmosSequenceStore:
        from azure.cosmos import CosmosClient

        endpoint = os.environ["COSMOS_ENDPOINT"]
        key = os.environ["COSMOS_KEY"]
        database_name = os.environ.get("COSMOS_DATABASE", "agentbus")
        container_name = os.environ.get("COSMOS_CONTAINER", "envelopes")
        client = CosmosClient(endpoint, credential=key)
        container = client.get_database_client(database_name).get_container_client(container_name)
        return cls(container)

    def _next_seq(self, topic: str) -> int:
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import (
            CosmosAccessConditionFailedError,
            CosmosResourceExistsError,
            CosmosResourceNotFoundError,
        )

        for _ in range(self._max_retries):
            try:
                doc = self._container.read_item(item=self.COUNTER_ID, partition_key=topic)
                etag = doc["_etag"]
                next_val = int(doc.get("seq", 0)) + 1
                doc["seq"] = next_val
                doc["ttl"] = -1  # Never expire the sequence counter document
                self._container.replace_item(
                    item=self.COUNTER_ID,
                    body=doc,
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                return next_val
            except CosmosResourceNotFoundError:
                init_doc = {
                    "id": self.COUNTER_ID,
                    "topic": topic,
                    "seq": 1,
                    "ttl": -1,
                }
                try:
                    self._container.create_item(body=init_doc)
                    return 1
                except CosmosResourceExistsError:
                    continue
            except CosmosAccessConditionFailedError:
                continue

        raise RuntimeError(f"Exceeded {self._max_retries} optimistic-concurrency retries for {topic}")

    def append_envelope(
        self,
        topic: str,
        envelope: dict[str, Any],
        *,
        ttl_seconds: int,
    ) -> dict[str, Any]:
        seq = self._next_seq(topic)
        enriched = dict(envelope)
        enriched["seq"] = seq
        enriched["ttl"] = ttl_seconds
        doc = {
            "id": f"{seq:020d}",
            "topic": topic,
            "seq": seq,
            "ttl": ttl_seconds,
            "envelope": enriched,
        }
        self._container.create_item(body=doc)
        return enriched

    def query_replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT c.envelope FROM c "
            "WHERE c.topic = @topic AND c.id != '_seq' AND c.seq > @since_seq "
            "ORDER BY c.seq ASC OFFSET 0 LIMIT @limit"
        )
        params = [
            {"name": "@topic", "value": topic},
            {"name": "@since_seq", "value": int(since_seq)},
            {"name": "@limit", "value": int(limit)},
        ]
        items = self._container.query_items(
            query=query,
            parameters=params,
            partition_key=topic,
        )
        return [row["envelope"] for row in items if isinstance(row, dict) and "envelope" in row]
