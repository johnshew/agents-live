"""Framework-independent HTTP handlers for the Plane 1 Azure Functions glue API."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

try:
    from .auth import BusAuthenticator
    from .pubsub import PubSubFanout
    from .store import SequenceStore
except ImportError:
    from auth import BusAuthenticator
    from pubsub import PubSubFanout
    from store import SequenceStore

TOPIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MAX_TOPICS_PER_NEGOTIATE = 32
MAX_REPLAY_LIMIT = 500
DEFAULT_REPLAY_LIMIT = 100
DEFAULT_TTL_SECONDS = 7 * 24 * 3600  # 7 days
MAX_TTL_SECONDS = 30 * 24 * 3600  # 30 days
MAX_BODY_BYTES = 16384


def _validate_topic(topic: Any) -> str | None:
    if not isinstance(topic, str) or not TOPIC_RE.match(topic):
        return None
    return topic


def _validate_encrypted_envelope(data: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(data, dict):
        return None, "request body must be a JSON object"
    if "payload" in data:
        return None, "plaintext 'payload' field is not permitted; encrypt client-side"
    required = ("id", "topic", "ts", "kid", "nonce", "ciphertext")
    for field in required:
        val = data.get(field)
        if not isinstance(val, str) or not val.strip():
            return None, f"missing or invalid required field: {field}"
    if _validate_topic(data["topic"]) is None:
        return None, "invalid topic format"
    if data.get("v", 1) != 1:
        return None, "unsupported envelope version"
    if data.get("alg", "AES-256-GCM") != "AES-256-GCM":
        return None, "unsupported encryption algorithm; expected AES-256-GCM"

    cleaned: dict[str, Any] = {
        "v": 1,
        "id": data["id"],
        "topic": data["topic"],
        "ts": data["ts"],
        "alg": "AES-256-GCM",
        "kid": data["kid"],
        "nonce": data["nonce"],
        "ciphertext": data["ciphertext"],
    }
    if "ttl" in data and data["ttl"] is not None:
        ttl = data["ttl"]
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
            return None, "ttl must be a positive integer (seconds)"
        cleaned["ttl"] = min(ttl, MAX_TTL_SECONDS)
    return cleaned, None


class BusApiHandlers:
    """Implements POST /negotiate, POST /publish, and GET /replay."""

    def __init__(
        self,
        store: SequenceStore,
        fanout: PubSubFanout,
        auth: BusAuthenticator,
        *,
        default_ttl_seconds: int = DEFAULT_TTL_SECONDS,
        token_ttl_minutes: int = 60,
    ) -> None:
        self._store = store
        self._fanout = fanout
        self._auth = auth
        self._default_ttl_seconds = default_ttl_seconds
        self._token_ttl_minutes = token_ttl_minutes

    def _check_auth(
        self,
        headers: Mapping[str, str],
        method: str,
        path_and_query: str,
        raw_body: bytes,
    ) -> tuple[str | None, tuple[int, dict[str, Any]] | None]:
        res = self._auth.authenticate(
            headers, method=method, path_and_query=path_and_query, body=raw_body
        )
        if not res.authenticated:
            return None, (401, {"error": "unauthorized", "detail": res.reason})
        return res.principal, None

    def handle_negotiate(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        path_and_query: str = "/api/negotiate",
    ) -> tuple[int, dict[str, Any]]:
        principal, err = self._check_auth(headers, "POST", path_and_query, raw_body)
        if err is not None:
            return err

        if len(raw_body) > MAX_BODY_BYTES:
            return 413, {"error": "request body too large"}
        try:
            data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, {"error": "invalid JSON body"}

        topics = data.get("topics")
        if not isinstance(topics, list) or not topics:
            return 400, {"error": "topics must be a non-empty list"}
        if len(topics) > MAX_TOPICS_PER_NEGOTIATE:
            return 400, {"error": f"at most {MAX_TOPICS_PER_NEGOTIATE} topics allowed"}

        validated: list[str] = []
        for t in topics:
            vt = _validate_topic(t)
            if vt is None:
                return 400, {"error": f"invalid topic: {t!r}"}
            if vt not in validated:
                validated.append(vt)

        access = self._fanout.get_client_access(
            validated,
            user_id=principal,
            minutes_to_expire=self._token_ttl_minutes,
        )
        return 200, access

    def handle_publish(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        path_and_query: str = "/api/publish",
    ) -> tuple[int, dict[str, Any]]:
        _principal, err = self._check_auth(headers, "POST", path_and_query, raw_body)
        if err is not None:
            return err

        if len(raw_body) > MAX_BODY_BYTES:
            return 413, {"error": "envelope exceeds maximum wire size"}
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, {"error": "invalid JSON body"}

        envelope, validation_err = _validate_encrypted_envelope(data)
        if validation_err is not None or envelope is None:
            return 400, {"error": validation_err or "invalid envelope"}

        ttl_seconds = int(envelope.get("ttl") or self._default_ttl_seconds)
        persisted = self._store.append_envelope(
            envelope["topic"],
            envelope,
            ttl_seconds=ttl_seconds,
        )
        self._fanout.send_to_group(envelope["topic"], persisted)
        return 200, {"seq": persisted["seq"], "envelope": persisted}

    def handle_replay(
        self,
        headers: Mapping[str, str],
        query_params: Mapping[str, str],
        *,
        path_and_query: str = "/api/replay",
    ) -> tuple[int, dict[str, Any]]:
        _principal, err = self._check_auth(headers, "GET", path_and_query, b"")
        if err is not None:
            return err

        topic = _validate_topic(query_params.get("topic"))
        if topic is None:
            return 400, {"error": "missing or invalid 'topic' query parameter"}

        since_raw = query_params.get("since_seq", "0")
        try:
            since_seq = int(since_raw)
            if since_seq < 0:
                raise ValueError
        except ValueError:
            return 400, {"error": "'since_seq' must be a non-negative integer"}

        limit_raw = query_params.get("limit", str(DEFAULT_REPLAY_LIMIT))
        try:
            limit = int(limit_raw)
            if limit <= 0:
                raise ValueError
        except ValueError:
            return 400, {"error": "'limit' must be a positive integer"}
        limit = min(limit, MAX_REPLAY_LIMIT)

        envelopes = self._store.query_replay(topic, since_seq=since_seq, limit=limit)
        return 200, {
            "topic": topic,
            "since_seq": since_seq,
            "envelopes": envelopes,
        }
