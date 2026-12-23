import logging
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)


class PushProvider(Protocol):
    async def send_notification(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> int: ...


class ExpoPushAdapter:
    """Expo Push API adapter (works with FCM on Android and APNs on iOS)."""

    def __init__(
        self,
        *,
        push_url: str = "https://exp.host/--/api/v2/push/send",
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.push_url = push_url
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    async def send_notification(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> int:
        if not tokens:
            return 0
        messages: list[dict[str, Any]] = [
            {"to": token, "sound": "default", "title": title, "body": body, "data": data or {}}
            for token in tokens
        ]
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    self.push_url, json=messages, timeout=self.timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.post(self.push_url, json=messages)
            if resp.status_code >= 400:
                logger.warning("Push delivery failed with HTTP %s", resp.status_code)
                return 0
            return len(tokens)
        except httpx.HTTPError as exc:
            logger.warning("Push delivery error: %s", exc)
            return 0
