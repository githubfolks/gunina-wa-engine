import json
from pathlib import Path

import httpx

from agent.cloud_client import CloudSyncClient
from agent.offline_queue import OfflineQueueStore
from agent.runner import run_sync_cycle
from agent.tally_xml import (
    TallyXMLClient,
    build_sales_order_xml,
    parse_debtors_xml,
    parse_stock_items_xml,
)

SAMPLE_STOCK_XML = """
<ENVELOPE>
  <BODY><DATA><COLLECTION>
    <STOCKITEM NAME="Amul Butter 500g">
      <GUID>guid-item-1</GUID>
      <PARTNO>AMUL-500</PARTNO>
      <BASEUNITS>BOX</BASEUNITS>
      <CLOSINGBALANCE>45 BOX</CLOSINGBALANCE>
      <STANDARDPRICELIST.LIST><DATE>20240401</DATE><RATE>250.00/BOX</RATE></STANDARDPRICELIST.LIST>
    </STOCKITEM>
  </COLLECTION></DATA></BODY>
</ENVELOPE>
"""

SAMPLE_DEBTORS_XML = """
<ENVELOPE>
  <BODY><DATA><COLLECTION>
    <LEDGER NAME="Mehta Electric Stores">
      <GUID>guid-led-1</GUID>
      <LEDGERMOBILE>+91 98111-12222</LEDGERMOBILE>
      <CREDITLIMIT>50000.00</CREDITLIMIT>
      <CLOSINGBALANCE>-12500.00</CLOSINGBALANCE>
    </LEDGER>
  </COLLECTION></DATA></BODY>
</ENVELOPE>
"""

SAMPLE_IMPORT_OK_XML = """
<RESPONSE>
  <CREATED>1</CREATED>
  <ALTERED>0</ALTERED>
  <LASTVCHID>SO-TALLY-4041</LASTVCHID>
</RESPONSE>
"""


def test_parse_tally_exports_and_build_sales_order_xml() -> None:
    items = parse_stock_items_xml(SAMPLE_STOCK_XML)
    assert len(items) == 1
    assert items[0]["sku"] == "AMUL-500"
    assert items[0]["stock_qty"] == "45"
    assert items[0]["base_price"] == "250.00"

    debtors = parse_debtors_xml(SAMPLE_DEBTORS_XML)
    assert len(debtors) == 1
    assert debtors[0]["whatsapp_phone"] == "919811112222"
    assert debtors[0]["credit_limit"] == "50000.00"
    assert debtors[0]["ledger_balance"] == "12500.00"

    xml = build_sales_order_xml(
        company_name="Sharma Distributors",
        order={
            "order_reference": "ORD-ABC123456789",
            "order_date": "2026-12-23T10:00:00Z",
            "tally_ledger_name": "Mehta Electric Stores",
            "total_amount": "2500.00",
            "items": [
                {
                    "sku": "AMUL-500",
                    "tally_item_name": "Amul Butter 500g",
                    "quantity": "10",
                    "unit": "BOX",
                    "unit_price": "250.00",
                    "line_total": "2500.00",
                }
            ],
        },
    )
    assert 'VCHTYPE="Sales Order"' in xml
    assert "<REFERENCE>ORD-ABC123456789</REFERENCE>" in xml
    assert "<AMOUNT>-2500.00</AMOUNT>" in xml


async def test_offline_queue_prevents_duplicate_tally_vouchers_on_ack_retry(
    tmp_path: Path,
) -> None:
    tally_write_calls = 0
    cloud_ack_should_fail = True
    acked_vouchers: list[str] = []

    def _tally_handler(req: httpx.Request) -> httpx.Response:
        nonlocal tally_write_calls
        body = req.content.decode("utf-8")
        if "List of Stock Items" in body:
            return httpx.Response(200, text=SAMPLE_STOCK_XML)
        if "Gunina Sales Invoices" in body:
            return httpx.Response(200, text="<ENVELOPE><COLLECTION></COLLECTION></ENVELOPE>")
        if "Sundry Debtors Ledgers" in body:
            return httpx.Response(200, text=SAMPLE_DEBTORS_XML)
        if 'VCHTYPE="Sales Order"' in body:
            tally_write_calls += 1
            return httpx.Response(200, text=SAMPLE_IMPORT_OK_XML)
        return httpx.Response(404)

    def _cloud_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["X-Sync-Agent-Token"] == "gwa_agent_test_token"
        if req.url.path.endswith("/sync/heartbeat"):
            return httpx.Response(200, json={"ok": True})
        if req.url.path.endswith("/sync/inbound/catalog"):
            return httpx.Response(200, json={"processed": 1, "failed": 0})
        if req.url.path.endswith("/sync/inbound/customers"):
            return httpx.Response(200, json={"processed": 1, "failed": 0})
        if req.url.path.endswith("/sync/outbound/orders"):
            return httpx.Response(
                200,
                json=[
                    {
                        "order_id": "00000000-0000-0000-0000-000000000001",
                        "order_reference": "ORD-IDEMPOTENT1",
                        "order_date": "2026-12-23T10:00:00Z",
                        "customer_name": "Mehta Stores",
                        "tally_ledger_name": "Mehta Electric Stores",
                        "tally_ledger_guid": "guid-led-1",
                        "total_amount": "2500.00",
                        "items": [
                            {
                                "sku": "AMUL-500",
                                "tally_item_name": "Amul Butter 500g",
                                "quantity": "10",
                                "unit": "BOX",
                                "unit_price": "250.00",
                                "line_total": "2500.00",
                            }
                        ],
                    }
                ],
            )
        if req.url.path.endswith("/sync/outbound/orders/ORD-IDEMPOTENT1/ack"):
            if cloud_ack_should_fail:
                return httpx.Response(503, text="Temporary internet drop")
            payload = json.loads(req.content.decode("utf-8"))
            acked_vouchers.append(payload["tally_voucher_id"])
            return httpx.Response(200, json={"order_reference": "ORD-IDEMPOTENT1"})
        return httpx.Response(404)

    queue = OfflineQueueStore(tmp_path / "agent.sqlite3")
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(_tally_handler)) as tally_http,
        httpx.AsyncClient(transport=httpx.MockTransport(_cloud_handler)) as cloud_http,
    ):
        tally = TallyXMLClient(
            tally_url="http://127.0.0.1:9000",
            company_name="Sharma Distributors",
            http_client=tally_http,
        )
        cloud = CloudSyncClient(
            base_url="https://cloud.example.com/api/v1",
            device_token="gwa_agent_test_token",
            http_client=cloud_http,
        )

        # Cycle 1: Tally creates Sales Order, but Cloud ACK fails (503)
        r1 = await run_sync_cycle(tally=tally, cloud=cloud, queue=queue)
        assert r1.outbound_written == 1
        assert r1.outbound_acked == 0
        assert tally_write_calls == 1

        # Cycle 2: Internet recovers -> Cloud ACK succeeds WITHOUT re-writing Tally!
        cloud_ack_should_fail = False
        r2 = await run_sync_cycle(tally=tally, cloud=cloud, queue=queue)
        assert r2.outbound_written == 0
        assert r2.outbound_acked == 1
        assert tally_write_calls == 1  # Strictly zero duplicate vouchers in TallyPrime!
        assert acked_vouchers == ["SO-TALLY-4041"]
