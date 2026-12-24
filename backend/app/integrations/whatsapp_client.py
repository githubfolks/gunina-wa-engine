import hashlib
import hmac
from typing import Any

import httpx

from app.core.config import get_settings


class WhatsAppAPIError(RuntimeError):
    """Raised when a Meta WhatsApp Cloud API call fails."""

    def __init__(
        self, message: str, status_code: int | None = None, *, transient: bool | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        # Worth retrying later: network failure, rate limit or a Meta server error.
        self.transient = (
            transient
            if transient is not None
            else status_code is not None and (status_code == 429 or status_code >= 500)
        )


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str,
) -> bool:
    """Validate Meta X-Hub-Signature-256 header against raw request bytes."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected_digest = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    expected_header = f"sha256={expected_digest}"
    return hmac.compare_digest(expected_header, signature_header)


class MetaWhatsAppClient:
    """Direct Meta WhatsApp Cloud API client (no third-party BSP)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_version: str | None = None,
        timeout_seconds: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.meta_graph_api_base_url).rstrip("/")
        self.api_version = api_version or settings.meta_graph_api_version
        self.timeout_seconds = timeout_seconds or settings.meta_http_timeout_seconds
        self._external_client = http_client

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{self.api_version}/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        access_token: str,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            if self._external_client is not None:
                resp = await self._external_client.request(
                    method, url, headers=headers, json=json_body, timeout=self.timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            raise WhatsAppAPIError(f"Meta Cloud API unreachable: {exc!r}", transient=True) from exc

        if resp.status_code >= 400:
            raise WhatsAppAPIError(
                f"Meta Cloud API error ({resp.status_code})",
                status_code=resp.status_code,
            )
        return resp

    async def send_text_message(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        to_phone: str,
        body: str,
    ) -> dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def send_reply_buttons(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        to_phone: str,
        body: str,
        buttons: list[tuple[str, str]],
    ) -> dict[str, Any]:
        """Send up to 3 quick-reply buttons, each an ``(id, title)`` pair. Meta limits: body
        1024 characters, title 20, id 256. Only allowed inside the 24h reply window."""
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": bid, "title": title}}
                        for bid, title in buttons
                    ]
                },
            },
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def send_list_message(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        to_phone: str,
        body: str,
        button_label: str,
        rows: list[tuple[str, str, str]],
    ) -> dict[str, Any]:
        """Send a single-section list of up to 10 ``(id, title, description)`` rows behind a
        button. Meta limits: body 4096 characters, button label 20, row title 24,
        description 72. Only allowed inside the 24h reply window."""
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": body},
                "action": {
                    "button": button_label,
                    "sections": [
                        {
                            "rows": [
                                {"id": rid, "title": title, "description": desc}
                                for rid, title, desc in rows
                            ]
                        }
                    ],
                },
            },
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def upload_media(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        data: bytes,
        mime_type: str,
        filename: str,
    ) -> str:
        """Upload a file to Meta and return its media id (valid for 30 days)."""
        url = self._url(f"{phone_number_id}/media")
        headers = {"Authorization": f"Bearer {access_token}"}
        files = {"file": (filename, data, mime_type)}
        form = {"messaging_product": "whatsapp", "type": mime_type}
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    url, headers=headers, data=form, files=files, timeout=self.timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.post(url, headers=headers, data=form, files=files)
        except httpx.HTTPError as exc:
            raise WhatsAppAPIError(f"Meta Cloud API unreachable: {exc!r}", transient=True) from exc
        if resp.status_code >= 400:
            raise WhatsAppAPIError(
                f"Meta Cloud API error ({resp.status_code})", status_code=resp.status_code
            )
        media_id = resp.json().get("id")
        if not media_id:
            raise WhatsAppAPIError("Meta media upload response missing id")
        return str(media_id)

    async def send_document(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        to_phone: str,
        media_id: str,
        filename: str,
        caption: str | None = None,
    ) -> dict[str, Any]:
        document: dict[str, Any] = {"id": media_id, "filename": filename}
        if caption:
            document["caption"] = caption
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "document",
            "document": document,
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def send_template_message(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        to_phone: str,
        template_name: str,
        language_code: str = "en",
        components: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        template: dict[str, Any] = {
            "name": template_name,
            "language": {"code": language_code},
        }
        if components:
            template["components"] = components

        payload = {
            "messaging_product": "whatsapp",
            "to": to_phone,
            "type": "template",
            "template": template,
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def mark_as_read(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        message_id: str,
    ) -> dict[str, Any]:
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        resp = await self._request(
            "POST",
            self._url(f"{phone_number_id}/messages"),
            access_token=access_token,
            json_body=payload,
        )
        return resp.json()

    async def download_media(
        self,
        *,
        access_token: str,
        media_id: str,
        max_bytes: int | None = None,
    ) -> tuple[bytes, str]:
        """2-step Meta media retrieval: lookup temporary URL, then download binary.

        The download is streamed and aborted once it passes ``max_bytes`` (default
        ``media_max_download_bytes``), so a huge upload cannot exhaust worker memory.
        """
        limit = max_bytes or get_settings().media_max_download_bytes
        meta_resp = await self._request(
            "GET",
            self._url(media_id),
            access_token=access_token,
        )
        meta_json = meta_resp.json()
        media_url = meta_json.get("url")
        mime_type = meta_json.get("mime_type", "application/octet-stream")
        if not media_url:
            raise WhatsAppAPIError("Meta media lookup response missing temporary URL")
        declared = meta_json.get("file_size")
        if isinstance(declared, int | str) and str(declared).isdigit() and int(declared) > limit:
            raise WhatsAppAPIError(f"Media is {declared} bytes, over the {limit}-byte limit")

        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            if self._external_client is not None:
                data = await self._stream_capped(self._external_client, media_url, headers, limit)
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    data = await self._stream_capped(client, media_url, headers, limit)
        except httpx.HTTPError as exc:
            raise WhatsAppAPIError(f"Media download failed: {exc!r}", transient=True) from exc
        return data, str(mime_type)

    async def _stream_capped(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str], limit: int
    ) -> bytes:
        async with client.stream("GET", url, headers=headers, timeout=self.timeout_seconds) as resp:
            if resp.status_code >= 400:
                raise WhatsAppAPIError(
                    f"Meta Cloud API error ({resp.status_code})", status_code=resp.status_code
                )
            chunks: list[bytes] = []
            received = 0
            async for chunk in resp.aiter_bytes():
                received += len(chunk)
                if received > limit:
                    raise WhatsAppAPIError(f"Media download exceeded the {limit}-byte limit")
                chunks.append(chunk)
        return b"".join(chunks)


def get_whatsapp_client() -> MetaWhatsAppClient:
    """FastAPI dependency (overridden in tests)."""
    return MetaWhatsAppClient()
