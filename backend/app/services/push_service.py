import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

EXPO_MAX_MESSAGES_PER_REQUEST = 100


@dataclass
class PushResult:
    sent: int = 0
    # Tokens Expo reports as no longer registered (app uninstalled / token rotated).
    invalid_tokens: list[str] = field(default_factory=list)


class PushProvider(Protocol):
    async def send_notification(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushResult: ...


class ExpoPushAdapter:
    """Expo Push API adapter (delivers via FCM on Android and APNs on iOS)."""

    def __init__(
        self,
        *,
        push_url: str | None = None,
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.push_url = push_url or get_settings().expo_push_url
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    async def _post(self, messages: list[dict[str, Any]]) -> httpx.Response:
        if self._external_client is not None:
            return await self._external_client.post(
                self.push_url, json=messages, timeout=self.timeout_seconds
            )
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await client.post(self.push_url, json=messages)

    async def send_notification(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushResult:
        result = PushResult()
        for start in range(0, len(tokens), EXPO_MAX_MESSAGES_PER_REQUEST):
            batch = tokens[start : start + EXPO_MAX_MESSAGES_PER_REQUEST]
            messages = [
                {"to": t, "sound": "default", "title": title, "body": body, "data": data or {}}
                for t in batch
            ]
            try:
                resp = await self._post(messages)
            except httpx.HTTPError as exc:
                logger.warning("Push delivery error: %s", exc)
                continue
            if resp.status_code >= 400:
                logger.warning("Push delivery failed with HTTP %s", resp.status_code)
                continue
            tickets = (resp.json() or {}).get("data") or []
            for token, ticket in zip(batch, tickets, strict=False):
                if ticket.get("status") == "ok":
                    result.sent += 1
                elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                    result.invalid_tokens.append(token)
        return result


def get_push_provider() -> PushProvider | None:
    return ExpoPushAdapter() if get_settings().push_enabled else None
