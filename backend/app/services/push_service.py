import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

EXPO_MAX_MESSAGES_PER_REQUEST = 100
EXPO_MAX_RECEIPT_IDS_PER_REQUEST = 1000


@dataclass
class PushResult:
    sent: int = 0
    # Tokens Expo reports as no longer registered (app uninstalled / token rotated).
    invalid_tokens: list[str] = field(default_factory=list)
    # (token, ticket id) of accepted messages: their receipts may still report a dead token.
    tickets: list[tuple[str, str]] = field(default_factory=list)


class PushProvider(Protocol):
    async def send_notification(
        self,
        *,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> PushResult: ...


class ReceiptProvider(Protocol):
    async def get_receipts(self, ticket_ids: list[str]) -> dict[str, dict[str, Any]] | None:
        """Receipts by ticket id (missing ids: not ready yet). None if Expo couldn't be
        reached, so nothing is decided from a failed call."""
        ...


class ExpoPushAdapter:
    """Expo Push API adapter (delivers via FCM on Android and APNs on iOS)."""

    def __init__(
        self,
        *,
        push_url: str | None = None,
        receipts_url: str | None = None,
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.push_url = push_url or settings.expo_push_url
        self.receipts_url = receipts_url or settings.expo_receipts_url
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    async def _post(self, url: str, payload: Any) -> httpx.Response:
        if self._external_client is not None:
            return await self._external_client.post(
                url, json=payload, timeout=self.timeout_seconds
            )
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await client.post(url, json=payload)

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
                resp = await self._post(self.push_url, messages)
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
                    if ticket.get("id"):
                        result.tickets.append((token, str(ticket["id"])))
                elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                    result.invalid_tokens.append(token)
        return result

    async def get_receipts(self, ticket_ids: list[str]) -> dict[str, dict[str, Any]] | None:
        receipts: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ticket_ids), EXPO_MAX_RECEIPT_IDS_PER_REQUEST):
            batch = ticket_ids[start : start + EXPO_MAX_RECEIPT_IDS_PER_REQUEST]
            try:
                resp = await self._post(self.receipts_url, {"ids": batch})
            except httpx.HTTPError as exc:
                logger.warning("Push receipts error: %s", exc)
                return None
            if resp.status_code >= 400:
                logger.warning("Push receipts failed with HTTP %s", resp.status_code)
                return None
            data = (resp.json() or {}).get("data") or {}
            if isinstance(data, dict):
                receipts.update({k: v for k, v in data.items() if isinstance(v, dict)})
        return receipts


def get_push_provider() -> PushProvider | None:
    return ExpoPushAdapter() if get_settings().push_enabled else None


def get_receipt_provider() -> ReceiptProvider | None:
    return ExpoPushAdapter() if get_settings().push_enabled else None
