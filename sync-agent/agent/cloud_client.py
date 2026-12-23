from typing import Any

import httpx


class CloudSyncError(RuntimeError):
    """Raised when the Cloud Sync API is unreachable or returns an error."""


class CloudSyncClient:
    def __init__(
        self,
        *,
        base_url: str,
        device_token: str,
        timeout_seconds: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.device_token = device_token
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"X-Sync-Agent-Token": self.device_token}
        try:
            if self._external_client is not None:
                resp = await self._external_client.request(
                    method, url, headers=headers, json=json_body, timeout=self.timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            raise CloudSyncError(f"Cloud API unreachable: {exc}") from exc

        if resp.status_code >= 400:
            raise CloudSyncError(f"Cloud API error ({resp.status_code}): {resp.text}")
        return resp.json()

    async def heartbeat(self) -> dict[str, Any]:
        return await self._request("POST", "/sync/heartbeat")

    async def push_catalog(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/sync/inbound/catalog", json_body={"items": items})

    async def push_customers(self, customers: list[dict[str, Any]]) -> dict[str, Any]:
        return await self._request(
            "POST", "/sync/inbound/customers", json_body={"customers": customers}
        )

    async def pull_outbound_orders(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/sync/outbound/orders")

    async def ack_outbound_order(
        self,
        *,
        order_reference: str,
        status: str,
        tally_voucher_id: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/sync/outbound/orders/{order_reference}/ack",
            json_body={
                "status": status,
                "tally_voucher_id": tally_voucher_id,
                "error_message": error_message,
            },
        )
