"""Regression tests: oversized exports, poison batches, Tally downtime, failed write-back retry."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from agent.cloud_client import CloudSyncClient
from agent.offline_queue import OfflineQueueStore
from agent.runner import INBOUND_CHUNK_SIZE, run_sync_cycle
from agent.tally_xml import TallyXMLClient

CLOUD_MAX_ROWS = 1000  # matches the Cloud API's max_length on inbound batches

ORDER = {
    "order_id": "00000000-0000-0000-0000-000000000009",
    "order_reference": "ORD-RETRY0001",
    "order_date": "2026-12-23T10:00:00Z",
    "customer_name": "Mehta Stores",
    "tally_ledger_name": "Mehta Electric Stores",
    "tally_ledger_guid": None,
    "total_amount": "250.00",
    "items": [
        {
            "sku": "AMUL-500", "tally_item_name": "Amul Butter 500g", "quantity": "1",
            "unit": "BOX", "unit_price": "250.00", "line_total": "250.00",
        }
    ],
}
IMPORT_OK = (
    "<RESPONSE><CREATED>1</CREATED><ALTERED>0</ALTERED><LASTVCHID>SO-9</LASTVCHID></RESPONSE>"
)
IMPORT_REJECTED = (
    "<RESPONSE><CREATED>0</CREATED><ALTERED>0</ALTERED>"
    "<LINEERROR>Ledger 'Mehta Electric Stores' does not exist!</LINEERROR></RESPONSE>"
)


def _stock_xml(count: int) -> str:
    items = "".join(
        f'<STOCKITEM NAME="Item {i}"><PARTNO>SKU-{i}</PARTNO><BASEUNITS>PCS</BASEUNITS>'
        "<CLOSINGBALANCE>5 PCS</CLOSINGBALANCE>"
        "<STANDARDPRICELIST.LIST><DATE>20240401</DATE><RATE>10.00/PCS</RATE>"
        "</STANDARDPRICELIST.LIST>"
        "</STOCKITEM>"
        for i in range(count)
    )
    return f"<ENVELOPE><BODY><DATA><COLLECTION>{items}</COLLECTION></DATA></BODY></ENVELOPE>"


EMPTY_DEBTORS = "<ENVELOPE><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"


class FakeTally:
    def __init__(self, stock_count: int = 1) -> None:
        self.stock_count = stock_count
        self.up = True
        self.import_response = IMPORT_OK
        self.sales_order_writes = 0
        self.invoices_xml = EMPTY_DEBTORS  # an empty collection
        self.debtors_xml = EMPTY_DEBTORS

    def handler(self, req: httpx.Request) -> httpx.Response:
        if not self.up:
            raise httpx.ConnectError("Tally is not running")
        body = req.content.decode("utf-8")
        if "List of Stock Items" in body:
            return httpx.Response(200, text=_stock_xml(self.stock_count))
        if "Sundry Debtors Ledgers" in body:
            return httpx.Response(200, text=self.debtors_xml)
        if "Gunina Sales Invoices" in body:
            return httpx.Response(200, text=self.invoices_xml)
        if 'VCHTYPE="Sales Order"' in body:
            self.sales_order_writes += 1
            return httpx.Response(200, text=self.import_response)
        return httpx.Response(404)


class FakeCloud:
    def __init__(self) -> None:
        self.up = True
        self.reject_catalog = False
        self.outbound: list[dict[str, Any]] = []
        self.catalog_batch_sizes: list[int] = []
        self.acks: list[dict[str, Any]] = []
        self.ack_status = 200
        self.pushed: list[str] = []
        self.invoice_batches: list[list[dict[str, Any]]] = []
        self.complete_lists: dict[str, dict[str, Any]] = {}
        self.fail_customers = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        if not self.up:
            return httpx.Response(503, text="maintenance")
        path = req.url.path
        if path.endswith("/sync/heartbeat"):
            return httpx.Response(200, json={})
        if path.endswith("/complete"):
            kind = path.split("/")[-2]
            self.pushed.append(f"{kind}/complete")
            self.complete_lists[kind] = json.loads(req.content)
            return httpx.Response(200, json={"processed": 2, "failed": 0})
        if path.endswith("/sync/inbound/catalog"):
            items = json.loads(req.content)["items"]
            if self.reject_catalog or len(items) > CLOUD_MAX_ROWS:
                return httpx.Response(422, json={"detail": "validation error"})
            self.catalog_batch_sizes.append(len(items))
            self.pushed.append("catalog")
            return httpx.Response(200, json={"processed": len(items), "failed": 0})
        if path.endswith("/sync/inbound/customers"):
            if self.fail_customers:
                return httpx.Response(503, text="busy")
            self.pushed.append("customers")
            return httpx.Response(200, json={"processed": 1, "failed": 0})
        if path.endswith("/sync/inbound/invoices"):
            invoices = json.loads(req.content)["invoices"]
            self.pushed.append("invoices")
            self.invoice_batches.append(invoices)
            return httpx.Response(200, json={"processed": len(invoices), "failed": 0})
        if path.endswith("/sync/outbound/orders"):
            return httpx.Response(200, json=self.outbound)
        if path.endswith("/ack"):
            payload = json.loads(req.content)
            self.acks.append(payload)
            if self.ack_status != 200:
                return httpx.Response(self.ack_status, json={"detail": "rejected"})
            # Like the real API: an acked order leaves the outbound queue.
            self.outbound = []
            return httpx.Response(200, json={})
        return httpx.Response(404)


async def _cycle(tally: FakeTally, cloud: FakeCloud, queue: OfflineQueueStore):  # noqa: ANN202
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(tally.handler)) as th,
        httpx.AsyncClient(transport=httpx.MockTransport(cloud.handler)) as ch,
    ):
        return await run_sync_cycle(
            tally=TallyXMLClient(tally_url="http://tally", company_name="Co", http_client=th),
            cloud=CloudSyncClient(base_url="https://cloud/api/v1", device_token="t" * 12,
                                  http_client=ch),
            queue=queue,
        )


async def test_large_exports_are_chunked_and_unsent_snapshots_are_replaced(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(stock_count=1200), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    # Cloud down for two cycles: the queue holds one snapshot, not one per cycle.
    cloud.up = False
    await _cycle(tally, cloud, queue)
    await _cycle(tally, cloud, queue)
    batches = [b for b in queue.list_inbound_batches() if b[1] == "catalog"]
    assert len(batches) == 3  # 1200 items in chunks of 500
    assert all(len(p["items"]) <= INBOUND_CHUNK_SIZE for _, _, p in batches)

    cloud.up = True
    report = await _cycle(tally, cloud, queue)
    assert report.inbound_catalog_synced == 1200
    assert cloud.catalog_batch_sizes == [500, 500, 200]
    assert queue.list_inbound_batches() == []


async def test_permanently_rejected_batch_is_dropped_instead_of_blocking_the_queue(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(stock_count=3), FakeCloud()
    cloud.reject_catalog = True
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    report = await _cycle(tally, cloud, queue)
    assert report.inbound_batches_dropped == 1
    assert queue.list_inbound_batches() == []

    # Once the data is fixed, the next snapshot flows normally.
    cloud.reject_catalog = False
    report = await _cycle(tally, cloud, queue)
    assert report.inbound_catalog_synced == 3


async def test_tally_downtime_keeps_order_queued_without_reporting_failure(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(), FakeCloud()
    cloud.outbound = [ORDER]
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    tally.up = False
    report = await _cycle(tally, cloud, queue)
    assert report.outbound_failed == 0
    assert cloud.acks == []  # no permanent "failed" ACK just because Tally was closed

    tally.up = True
    report = await _cycle(tally, cloud, queue)
    assert report.outbound_written == 1
    assert cloud.acks == [
        {"status": "synced", "tally_voucher_id": "SO-9", "error_message": None}
    ]


async def test_failed_order_is_rewritten_after_cloud_requeue_but_synced_order_never_is(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    # Tally rejects the voucher (missing ledger) -> failure is reported to the cloud.
    tally.import_response = IMPORT_REJECTED
    cloud.outbound = [ORDER]
    await _cycle(tally, cloud, queue)
    assert [a["status"] for a in cloud.acks] == ["failed"]

    # Staff fix the ledger and requeue the order in the cloud -> agent writes it again.
    tally.import_response = IMPORT_OK
    cloud.outbound = [ORDER]
    report = await _cycle(tally, cloud, queue)
    assert report.outbound_written == 1
    assert [a["status"] for a in cloud.acks] == ["failed", "synced"]
    assert tally.sales_order_writes == 2

    # If the cloud ever re-sends an order already written to Tally, it is NOT written again.
    cloud.outbound = [ORDER]
    await _cycle(tally, cloud, queue)
    assert tally.sales_order_writes == 2


async def test_permanently_rejected_ack_is_parked_not_retried_forever(tmp_path: Path) -> None:
    tally, cloud = FakeTally(), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")
    cloud.outbound = [ORDER]
    cloud.ack_status = 409  # e.g. the order was cancelled in the cloud meanwhile

    report = await _cycle(tally, cloud, queue)
    assert report.outbound_written == 1
    assert report.outbound_ack_rejected == 1
    assert queue.list_pending_outbound() == []

    # Next cycle: no further ACK attempts and, crucially, no second Tally write.
    cloud.outbound = [ORDER]
    await _cycle(tally, cloud, queue)
    assert len(cloud.acks) == 1
    assert tally.sales_order_writes == 1


async def test_transient_ack_failure_is_retried(tmp_path: Path) -> None:
    tally, cloud = FakeTally(), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")
    cloud.outbound = [ORDER]
    cloud.ack_status = 429

    report = await _cycle(tally, cloud, queue)
    assert report.outbound_ack_rejected == 0
    cloud.ack_status = 200
    report = await _cycle(tally, cloud, queue)
    assert report.outbound_acked == 1
    assert tally.sales_order_writes == 1


DEBTORS = (
    "<ENVELOPE><BODY><DATA><COLLECTION>"
    '<LEDGER NAME="Sharma"><GUID>g1</GUID><LEDGERMOBILE>98111 00001</LEDGERMOBILE></LEDGER>'
    '<LEDGER NAME="No Guid"><LEDGERMOBILE>98111 00002</LEDGERMOBILE></LEDGER>'
    '<LEDGER NAME="No Phone"><GUID>g3</GUID></LEDGER>'
    "</COLLECTION></DATA></BODY></ENVELOPE>"
)


async def test_complete_lists_follow_the_rows_so_the_cloud_can_drop_deleted_ones(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(stock_count=1200), FakeCloud()
    tally.debtors_xml = DEBTORS
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    report = await _cycle(tally, cloud, queue)
    assert cloud.pushed == [
        "catalog", "catalog", "catalog", "catalog/complete", "customers", "customers/complete",
        "invoices/complete",  # no invoices in the window: still sent, so deletions show
    ]
    assert cloud.complete_lists["catalog"]["skus"] == [f"SKU-{i}" for i in range(1200)]
    assert cloud.complete_lists["customers"] == {
        "tally_ledger_guids": ["g1"], "whatsapp_phones": ["9811100001", "9811100002"],
    }
    assert report.inbound_deactivated == 6  # the fake cloud reports 2 per list
    assert queue.list_inbound_batches() == []


async def test_complete_list_waits_for_its_rows_and_only_the_latest_is_kept(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(stock_count=2), FakeCloud()
    tally.debtors_xml = DEBTORS
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    cloud.fail_customers = True  # rows not accepted: their list must not go ahead of them
    await _cycle(tally, cloud, queue)
    await _cycle(tally, cloud, queue)
    assert "customers/complete" not in cloud.pushed
    queued = [t for _, t, _ in queue.list_inbound_batches()]
    assert queued.count("customers_complete") == 1

    cloud.fail_customers = False
    await _cycle(tally, cloud, queue)
    assert cloud.pushed[-3:] == ["customers", "customers/complete", "invoices/complete"]


async def test_an_empty_catalog_or_customer_export_sends_no_complete_list(
    tmp_path: Path,
) -> None:
    tally, cloud = FakeTally(stock_count=0), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")
    await _cycle(tally, cloud, queue)
    assert set(cloud.complete_lists) == {"invoices"}  # an empty invoice window is normal
    assert cloud.complete_lists["invoices"]["vouchers"] == []


async def test_invoice_list_names_every_voucher_in_the_export_window(tmp_path: Path) -> None:
    tally, cloud = FakeTally(stock_count=1), FakeCloud()
    tally.invoices_xml = (
        "<ENVELOPE><COLLECTION>"
        '<VOUCHER VCHTYPE="Sales"><GUID>g-1</GUID><DATE>20261220</DATE>'
        "<VOUCHERNUMBER>S/1</VOUCHERNUMBER><PARTYLEDGERNAME>Sharma</PARTYLEDGERNAME>"
        "</VOUCHER></COLLECTION></ENVELOPE>"
    )
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")
    await _cycle(tally, cloud, queue)
    window = cloud.complete_lists["invoices"]
    assert window["vouchers"] == [{"tally_voucher_no": "S/1", "tally_voucher_guid": "g-1"}]
    start, end = date.fromisoformat(window["from_date"]), date.fromisoformat(window["to_date"])
    assert end == date.today() and (end - start).days == 7  # the default lookback
    assert cloud.pushed[-2:] == ["invoices", "invoices/complete"]
