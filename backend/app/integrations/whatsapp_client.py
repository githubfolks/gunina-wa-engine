import hashlib
import hmac
from typing import Any

import httpx

from app.core.config import get_settings


class WhatsAppAPIError(RuntimeError):
    """Raised when a Meta WhatsApp Cloud API call fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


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
        if self._external_client is not None:
            resp = await self._external_client.request(
                method, url, headers=headers, json=json_body, timeout=self.timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                resp = await client.request(method, url, headers=headers, json=json_body)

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
    ) -> tuple[bytes, str]:
        """2-step Meta media retrieval: lookup temporary URL, then download binary."""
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

        binary_resp = await self._request("GET", media_url, access_token=access_token)
        return binary_resp.content, str(mime_type)
