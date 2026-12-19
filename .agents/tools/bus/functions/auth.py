"""Authentication helpers (Bearer token & HMAC-SHA256) for the Functions glue API."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_HMAC_SKEW_SECONDS = 300


@dataclass(frozen=True)
class AuthResult:
    authenticated: bool
    principal: str = ""
    reason: str = ""


class BusAuthenticator:
    """Validates Bearer tokens or HMAC-SHA256 signed requests."""

    def __init__(
        self,
        tokens: list[str] | tuple[str, ...],
        *,
        hmac_skew_seconds: int = DEFAULT_HMAC_SKEW_SECONDS,
        clock=time.time,
    ) -> None:
        self._tokens = tuple(t.strip() for t in tokens if t and t.strip())
        self._hmac_skew_seconds = hmac_skew_seconds
        self._clock = clock

    @classmethod
    def from_env(cls) -> BusAuthenticator:
        raw = os.environ.get("BUS_AUTH_TOKENS") or os.environ.get("BUS_AUTH_TOKEN") or ""
        tokens = [part.strip() for part in raw.split(",") if part.strip()]
        return cls(tokens)

    def authenticate(
        self,
        headers: Mapping[str, str],
        *,
        method: str,
        path_and_query: str,
        body: bytes,
    ) -> AuthResult:
        if not self._tokens:
            return AuthResult(False, reason="server auth tokens not configured")

        lowered = {k.lower(): v for k, v in headers.items()}

        # 1. Bearer token auth
        auth_header = lowered.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            presented = auth_header[7:].strip()
            for idx, expected in enumerate(self._tokens):
                if hmac.compare_digest(presented, expected):
                    return AuthResult(True, principal=f"token-{idx}")
            return AuthResult(False, reason="invalid bearer token")

        # 2. HMAC-SHA256 request signature auth
        ts_raw = lowered.get("x-bus-timestamp", "").strip()
        sig_raw = lowered.get("x-bus-signature", "").strip().lower()
        if ts_raw and sig_raw:
            try:
                ts_val = int(ts_raw)
            except ValueError:
                return AuthResult(False, reason="invalid X-Bus-Timestamp")
            now = int(self._clock())
            if abs(now - ts_val) > self._hmac_skew_seconds:
                return AuthResult(False, reason="timestamp outside allowed skew window")

            body_hash = hashlib.sha256(body).hexdigest()
            canonical = f"{method.upper()}\n{path_and_query}\n{ts_raw}\n{body_hash}".encode("utf-8")
            for idx, secret in enumerate(self._tokens):
                expected_sig = hmac.new(
                    secret.encode("utf-8"), canonical, hashlib.sha256
                ).hexdigest()
                if hmac.compare_digest(sig_raw, expected_sig):
                    return AuthResult(True, principal=f"hmac-{idx}")
            return AuthResult(False, reason="invalid HMAC signature")

        return AuthResult(False, reason="missing Authorization or HMAC headers")
