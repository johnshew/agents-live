"""Azure Web PubSub transport (`json.webpubsub.azure.v1`) + Functions glue API client."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .envelope import EncryptedEnvelope, EnvelopeError, validate_topic
from .transport import BusTransport, EncryptedHandler, ReconnectCallback, TransportError

WEBPUBSUB_SUBPROTOCOL = "json.webpubsub.azure.v1"


@dataclass(frozen=True)
class AzureWebPubSubConfig:
    """Configuration for the Azure Web PubSub + Functions glue API transport."""

    api_base_url: str
    auth_token: str
    auth_mode: str = "bearer"  # "bearer" or "hmac"
    request_timeout: float = 15.0
    reconnect_base_delay: float = 1.0
    reconnect_max_delay: float = 30.0
    max_reconnect_attempts: int | None = None
    ssl_context: ssl.SSLContext | None = None

    def __post_init__(self) -> None:
        if not self.api_base_url or not self.api_base_url.startswith(("https://", "http://")):
            raise ValueError("api_base_url must start with https:// or http://")
        if not self.auth_token:
            raise ValueError("auth_token must be non-empty")
        if self.auth_mode not in ("bearer", "hmac"):
            raise ValueError("auth_mode must be 'bearer' or 'hmac'")

    @classmethod
    def from_env(cls) -> AzureWebPubSubConfig:
        api_url = os.environ.get("AGENT_BUS_API_URL", "").strip().rstrip("/")
        token = os.environ.get("AGENT_BUS_TOKEN", "").strip()
        mode = os.environ.get("AGENT_BUS_AUTH_MODE", "bearer").strip().lower()
        return cls(api_base_url=api_url, auth_token=token, auth_mode=mode)


@dataclass(frozen=True)
class NegotiateResult:
    url: str
    topics: tuple[str, ...]
    expires_at: str | None = None


def sign_hmac_request(
    secret: str,
    method: str,
    path_and_query: str,
    body: bytes,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Compute HMAC-SHA256 authentication headers for the glue API."""
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{path_and_query}\n{ts}\n{body_hash}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {
        "X-Bus-Timestamp": ts,
        "X-Bus-Signature": sig,
    }


def _default_ws_factory(url: str, subprotocols: Sequence[str]):
    try:
        from websockets.sync.client import connect
    except ImportError as exc:
        raise TransportError(
            "The 'websockets' package is required for live WebSocket subscriptions. "
            "Install it with: pip install websockets (or uv run --with websockets)"
        ) from exc
    return connect(url, subprotocols=list(subprotocols))


class AzureWebPubSubTransport(BusTransport):
    """Plane 1 transport backed by Azure Web PubSub + Cosmos DB + Functions glue API."""

    def __init__(
        self,
        config: AzureWebPubSubConfig,
        *,
        http_opener: Callable[[urllib.request.Request, float], Any] | None = None,
        ws_factory: Callable[[str, Sequence[str]], Any] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._config = config
        self._base_url = config.api_base_url.rstrip("/")
        self._http_opener = http_opener
        self._ws_factory = ws_factory or _default_ws_factory
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._ack_counter = 0
        self._active_ws: Any = None
        self._ws_lock = threading.Lock()

    def _auth_headers(self, method: str, path_and_query: str, body: bytes) -> dict[str, str]:
        if self._config.auth_mode == "hmac":
            return sign_hmac_request(self._config.auth_token, method, path_and_query, body)
        return {"Authorization": f"Bearer {self._config.auth_token}"}

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        qs = f"?{urllib.parse.urlencode(query)}" if query else ""
        full_url = f"{self._base_url}{path}{qs}"
        parsed = urllib.parse.urlsplit(full_url)
        path_and_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        body = (
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            if payload is not None
            else b""
        )
        headers = {
            "Accept": "application/json",
            "User-Agent": "agent-standards-bus/1.0",
            **self._auth_headers(method, path_and_query, body),
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            full_url,
            data=body if method != "GET" else None,
            headers=headers,
            method=method,
        )
        try:
            if self._http_opener is not None:
                resp = self._http_opener(req, self._config.request_timeout)
            else:
                resp = urllib.request.urlopen(
                    req,
                    timeout=self._config.request_timeout,
                    context=self._config.ssl_context,
                )
            with resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            raise TransportError(f"HTTP {exc.code} from {method} {path}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise TransportError(f"Network error calling {method} {path}: {exc}") from exc

        try:
            parsed_body = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid JSON from {method} {path}") from exc
        if not isinstance(parsed_body, dict):
            raise TransportError(f"Expected JSON object from {method} {path}")
        return parsed_body

    def negotiate(self, topics: Sequence[str]) -> NegotiateResult:
        normalized = tuple(validate_topic(t) for t in topics)
        if not normalized:
            raise ValueError("negotiate requires at least one topic")
        data = self._http_json("POST", "/negotiate", payload={"topics": list(normalized)})
        url = data.get("url")
        if not isinstance(url, str) or not url.startswith(("wss://", "ws://")):
            raise TransportError("Negotiate response missing valid WebSocket 'url'")
        return NegotiateResult(
            url=url,
            topics=tuple(data.get("topics", normalized)),
            expires_at=data.get("expires_at"),
        )

    def publish(self, topic: str, envelope: EncryptedEnvelope) -> EncryptedEnvelope:
        validate_topic(topic)
        if envelope.topic != topic:
            raise EnvelopeError(
                f"Envelope topic {envelope.topic!r} does not match publish topic {topic!r}"
            )
        data = self._http_json("POST", "/publish", payload=envelope.to_dict())
        seq = data.get("seq")
        if isinstance(seq, int):
            return envelope.with_seq(seq)
        env_data = data.get("envelope")
        if isinstance(env_data, dict):
            return EncryptedEnvelope.from_dict(env_data)
        raise TransportError("Publish response missing 'seq' or 'envelope'")

    def replay(
        self,
        topic: str,
        since_seq: int = 0,
        *,
        limit: int = 100,
    ) -> list[EncryptedEnvelope]:
        validate_topic(topic)
        data = self._http_json(
            "GET",
            "/replay",
            query={"topic": topic, "since_seq": max(0, int(since_seq)), "limit": int(limit)},
        )
        items = data.get("envelopes", [])
        if not isinstance(items, list):
            raise TransportError("Replay response 'envelopes' must be a list")
        return [EncryptedEnvelope.from_dict(item) for item in items]

    def _next_ack_id(self) -> int:
        self._ack_counter += 1
        return self._ack_counter

    @staticmethod
    def parse_webpubsub_frame(raw_frame: str | bytes) -> EncryptedEnvelope | None:
        """Parse a `json.webpubsub.azure.v1` frame; return EncryptedEnvelope for group messages."""
        if isinstance(raw_frame, bytes):
            raw_frame = raw_frame.decode("utf-8")
        frame = json.loads(raw_frame)
        if not isinstance(frame, dict):
            return None
        if frame.get("type") != "message":
            return None
        payload = frame.get("data")
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return None
        return EncryptedEnvelope.from_dict(payload)

    def _backoff_seconds(self, attempt: int) -> float:
        base = min(
            self._config.reconnect_base_delay * (2 ** max(0, attempt - 1)),
            self._config.reconnect_max_delay,
        )
        jitter = self._jitter(0.0, min(base * 0.25, 1.0))
        return base + jitter

    def subscribe(
        self,
        topics: Sequence[str],
        handler: EncryptedHandler,
        *,
        stop_event: threading.Event | None = None,
        on_connected: ReconnectCallback | None = None,
    ) -> None:
        normalized = [validate_topic(t) for t in topics]
        if not normalized:
            raise ValueError("subscribe requires at least one topic")

        attempt = 0
        while stop_event is None or not stop_event.is_set():
            try:
                neg = self.negotiate(normalized)
                ws = self._ws_factory(neg.url, [WEBPUBSUB_SUBPROTOCOL])
                with self._ws_lock:
                    self._active_ws = ws
                try:
                    for topic in normalized:
                        join_cmd = {
                            "type": "joinGroup",
                            "group": topic,
                            "ackId": self._next_ack_id(),
                        }
                        ws.send(json.dumps(join_cmd, separators=(",", ":")))

                    attempt = 0
                    if on_connected is not None:
                        on_connected()

                    while stop_event is None or not stop_event.is_set():
                        try:
                            raw = ws.recv(timeout=1.0)
                        except TimeoutError:
                            continue
                        except TypeError:
                            raw = ws.recv()
                        if raw is None:
                            break
                        envelope = self.parse_webpubsub_frame(raw)
                        if envelope is not None:
                            handler(envelope)
                finally:
                    with self._ws_lock:
                        if self._active_ws is ws:
                            self._active_ws = None
                    try:
                        ws.close()
                    except Exception:
                        pass
            except Exception:
                if stop_event is not None and stop_event.is_set():
                    break
                attempt += 1
                if (
                    self._config.max_reconnect_attempts is not None
                    and attempt > self._config.max_reconnect_attempts
                ):
                    raise
                delay = self._backoff_seconds(attempt)
                if stop_event is not None:
                    stop_event.wait(delay)
                else:
                    self._sleep(delay)

    def close(self) -> None:
        with self._ws_lock:
            ws = self._active_ws
            self._active_ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
