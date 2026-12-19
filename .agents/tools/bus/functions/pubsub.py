"""Azure Web PubSub client-token negotiation and group fanout."""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol


class PubSubFanout(Protocol):
    """Issues short-lived Web PubSub client URLs and fans out envelopes to groups."""

    def get_client_access(
        self,
        topics: Sequence[str],
        *,
        user_id: str | None = None,
        minutes_to_expire: int = 60,
    ) -> dict[str, Any]:
        """Return ``{"url": "wss://...", "topics": [...], "expires_at": "..."}``."""

    def send_to_group(self, topic: str, envelope: dict[str, Any]) -> None:
        """Broadcast an encrypted envelope JSON object to all subscribers of ``topic``."""


class InMemoryPubSubFanout:
    """In-memory test double recording negotiated tokens and group fanouts."""

    def __init__(self, base_ws_url: str = "wss://example.webpubsub.azure.com/client/hubs/agentbus") -> None:
        self.base_ws_url = base_ws_url
        self.negotiations: list[dict[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def get_client_access(
        self,
        topics: Sequence[str],
        *,
        user_id: str | None = None,
        minutes_to_expire: int = 60,
    ) -> dict[str, Any]:
        expires_at = (datetime.now(UTC) + timedelta(minutes=minutes_to_expire)).isoformat().replace(
            "+00:00", "Z"
        )
        result = {
            "url": f"{self.base_ws_url}?access_token=fake-token-{len(self.negotiations) + 1}",
            "topics": list(topics),
            "expires_at": expires_at,
        }
        self.negotiations.append({"user_id": user_id, **result})
        return result

    def send_to_group(self, topic: str, envelope: dict[str, Any]) -> None:
        self.sent.append((topic, dict(envelope)))


class AzureWebPubSubFanout:
    """Live Azure Web PubSub service client using `azure-messaging-webpubsubservice`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    def from_env(cls) -> AzureWebPubSubFanout:
        from azure.messaging.webpubsubservice import WebPubSubServiceClient

        conn_str = os.environ["WEBPUBSUB_CONNECTION_STRING"]
        hub_name = os.environ.get("BUS_HUB_NAME", "agentbus")
        client = WebPubSubServiceClient.from_connection_string(conn_str, hub=hub_name)
        return cls(client)

    def get_client_access(
        self,
        topics: Sequence[str],
        *,
        user_id: str | None = None,
        minutes_to_expire: int = 60,
    ) -> dict[str, Any]:
        # Scope client tokens strictly to join/leave the requested topic groups;
        # publishing goes through POST /publish so monotonic seq + Cosmos TTL are guaranteed.
        roles = [f"webpubsub.joinLeaveGroup.{topic}" for topic in topics]
        token_info = self._client.get_client_access_token(
            user_id=user_id,
            roles=roles,
            minutes_to_expire=minutes_to_expire,
        )
        expires_at = (datetime.now(UTC) + timedelta(minutes=minutes_to_expire)).isoformat().replace(
            "+00:00", "Z"
        )
        return {
            "url": token_info["url"],
            "topics": list(topics),
            "expires_at": expires_at,
        }

    def send_to_group(self, topic: str, envelope: dict[str, Any]) -> None:
        self._client.send_to_group(
            group=topic,
            message=envelope,
            content_type="application/json",
        )
