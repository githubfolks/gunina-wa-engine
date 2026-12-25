"""The fake TallyPrime server, driven over real HTTP by the agent's own Tally client."""

import threading
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent.cloud_client import CloudSyncClient
from agent.offline_queue import OfflineQueueStore
from agent.runner import run_sync_cycle
from agent.tally_xml import TallyResponseLostError, TallyXMLClient, TallyXMLError
from devtools import tally_capture
from devtools.fake_tally import (
    SAMPLE_DATA_DIR,
    FakeTally,
    FakeTallyState,
    main,
    make_server,
)
from tests.test_sync_agent_regressions import FakeCloud

COMPANY = "Demo Traders"


def _order(ref: str = "GWA-0001", **overrides: Any) -> dict[str, Any]:
    item = {
        "sku": "GHEE-1L",
        "tally_item_name": "Desi Ghee 1L",
        "quantity": "4",
        "unit": "Nos",
        "unit_price": "645.00",
        "line_total": "2580.00",
    }
    item.update(overrides.pop("item", {}))
    order = {
        "order_reference": ref,
        "order_date": f"{date.today().isoformat()}T10:00:00Z",
        "tally_ledger_name": "Sharma Kirana Store",
        "total_amount": item["line_total"],
        "items": [item],
    }
    order.update(overrides)
    return order


class Running:
    def __init__(self, tally: FakeTally, url: str) -> None:
        self.tally = tally
        self.url = url

    def client(self, company: str = COMPANY, timeout: float = 5.0) -> TallyXMLClient:
        return TallyXMLClient(tally_url=self.url, company_name=company, timeout_seconds=timeout)


def _start(tmp_path: Path, **kwargs: Any) -> tuple[Running, Any]:
    state = FakeTallyState.load(tmp_path / "state.json")
    tally = FakeTally(data_dir=kwargs.pop("data_dir", SAMPLE_DATA_DIR), state=state, **kwargs)
    server = make_server(tally, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return Running(tally, f"http://127.0.0.1:{server.server_address[1]}"), server


@pytest.fixture
def fake(tmp_path: Path) -> Iterator[Running]:
    running, server = _start(tmp_path)
    yield running
    server.shutdown()
    server.server_close()


async def test_sample_masters_are_read_by_the_agent(fake: Running) -> None:
    items = {i["tally_item_name"]: i for i in await fake.client().export_stock_items()}
    assert len(items) == 6
    assert items["Desi Ghee 1L"]["base_price"] == "645.00"  # the later dated rate applies
    assert items["Mustard Oil 15L Tin"]["base_price"] == "2450.00"
    assert "Salt & Spice Combo Box" in items
    assert items["Sugar 50Kg Bag"]["base_price"] == "0"  # no selling rate: not orderable

    customers = {c["name"]: c for c in await fake.client().export_debtors()}
    assert set(customers) == {
        "Sharma Kirana Store",
        "Gupta & Sons General Merchants",
        "Verma Provision Store",
    }  # Cash Counter Sales has no phone number
    assert customers["Sharma Kirana Store"]["whatsapp_phone"] == "919000000001"
    assert customers["Gupta & Sons General Merchants"]["ledger_balance"] == "84000.00"


async def test_sales_order_then_invoice_round_trip(fake: Running) -> None:
    result = await fake.client().create_sales_order(_order())
    assert result.created == 1 and result.last_voucher_id == "1001"
    [stored] = fake.tally.state.sales_orders
    assert stored["number"] == "GWA-0001" and stored["total"] == "2580.00"
    assert await fake.client().export_sales_invoices(7) == []

    fake.tally.invoice_order("GWA-0001", freight=Decimal("100"), discount=Decimal("80"))

    [inv] = await fake.client().export_sales_invoices(7)
    assert inv["order_references"] == ["GWA-0001"]
    assert inv["tally_ledger_name"] == "Sharma Kirana Store"
    # 2580 + 100 - 80 = 2600 taxable, + 9% CGST + 9% SGST = 3068.00
    assert inv["amount"] == "3068.00"
    assert inv["lines"] == [
        {"name": "Desi Ghee 1L", "quantity": "4 Nos", "rate": "645.00/Nos", "amount": "2580.00",
         "order_reference": "GWA-0001", "hsn": None}
    ]
    assert {c["name"]: c["amount"] for c in inv["charges"]} == {
        "Freight Charges": "100.00",
        "Discount Allowed": "-80.00",
        "CGST": "234.00",
        "SGST": "234.00",
    }
    customers = {c["name"]: c for c in await fake.client().export_debtors()}
    assert customers["Sharma Kirana Store"]["ledger_balance"] == "15568.00"  # 12500 + 3068


async def test_partial_invoice_then_cancelling_it(fake: Running) -> None:
    await fake.client().create_sales_order(_order())
    inv = fake.tally.invoice_order("GWA-0001", quantities={"Desi Ghee 1L": Decimal("1")})
    [exported] = await fake.client().export_sales_invoices(7)
    assert exported["lines"] == [
        {"name": "Desi Ghee 1L", "quantity": "1 Nos", "rate": "645.00/Nos", "amount": "645.00",
         "order_reference": "GWA-0001", "hsn": None}
    ]
    customers = {c["name"]: c for c in await fake.client().export_debtors()}
    assert customers["Sharma Kirana Store"]["ledger_balance"] == "13261.00"  # 12500 + 761

    fake.tally.cancel_invoice(inv["number"])
    assert await fake.client().export_sales_invoices(7) == []
    customers = {c["name"]: c for c in await fake.client().export_debtors()}
    assert customers["Sharma Kirana Store"]["ledger_balance"] == "12500.00"
    with pytest.raises(KeyError):
        fake.tally.invoice_order("GWA-0001", quantities={"Sugar": Decimal("1")})


async def test_invoice_export_respects_the_date_range(fake: Running) -> None:
    await fake.client().create_sales_order(_order())
    fake.tally.invoice_order("GWA-0001", on=date(2026, 1, 5))
    assert await fake.client().export_sales_invoices(7) == []


@pytest.mark.parametrize(
    ("order", "error"),
    [
        (_order(item={"tally_item_name": "Desi Ghee 5L"}), "Stock Item 'Desi Ghee 5L' does not"),
        (_order(tally_ledger_name="Unknown Party"), "Ledger 'Unknown Party' does not exist"),
        (_order(item={"unit": "PCS"}), "Unit 'PCS' does not match 'Nos'"),
    ],
)
async def test_imports_that_real_tally_would_refuse(
    fake: Running, order: dict[str, Any], error: str
) -> None:
    with pytest.raises(TallyXMLError, match=error):
        await fake.client().create_sales_order(order)
    assert fake.tally.state.sales_orders == []


async def test_unknown_godown_is_refused(tmp_path: Path) -> None:
    running, server = _start(tmp_path, godowns=("Shop Floor",))
    try:
        with pytest.raises(TallyXMLError, match="Godown 'Main Location' does not exist"):
            await running.client().create_sales_order(_order())
    finally:
        server.shutdown()
        server.server_close()


async def test_reject_mode(fake: Running) -> None:
    fake.tally.set_mode("reject")
    with pytest.raises(TallyXMLError, match="mode: reject"):
        await fake.client().create_sales_order(_order())


async def test_lost_response_leaves_the_order_in_tally(fake: Running) -> None:
    fake.tally.set_mode("lose-response")
    with pytest.raises(TallyResponseLostError):
        await fake.client().create_sales_order(_order())
    assert [o["number"] for o in fake.tally.state.sales_orders] == ["GWA-0001"]


async def test_slow_tally_times_out_as_a_lost_response(fake: Running) -> None:
    fake.tally.set_mode("slow", delay_seconds=1.0)
    with pytest.raises(TallyResponseLostError):
        await fake.client(timeout=0.2).create_sales_order(_order())


async def test_company_not_open(tmp_path: Path) -> None:
    running, server = _start(tmp_path, company=COMPANY)
    try:
        assert await running.client(company="Other Co").export_stock_items() == []
        with pytest.raises(TallyXMLError, match="Could not set 'SVCurrentCompany'"):
            await running.client(company="Other Co").create_sales_order(_order())
        assert len(await running.client().export_stock_items()) == 6
    finally:
        server.shutdown()
        server.server_close()


async def test_state_survives_a_restart(tmp_path: Path) -> None:
    running, server = _start(tmp_path)
    await running.client().create_sales_order(_order())
    server.shutdown()
    server.server_close()

    running, server = _start(tmp_path)
    try:
        running.tally.invoice_order("GWA-0001")
        assert len(await running.client().export_sales_invoices(7)) == 1
        result = await running.client().create_sales_order(_order("GWA-0002"))
        assert result.last_voucher_id == "1002"
    finally:
        server.shutdown()
        server.server_close()


async def test_full_sync_cycle_against_fake_tally(fake: Running, tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.outbound = [_order("GWA-0001")]
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    async def cycle() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(cloud.handler)) as ch:
            return await run_sync_cycle(
                tally=fake.client(),
                cloud=CloudSyncClient(
                    base_url="https://cloud/api/v1", device_token="t" * 12, http_client=ch
                ),
                queue=queue,
            )

    report = await cycle()
    assert report.inbound_catalog_synced == 6 and report.inbound_customers_synced == 3
    assert report.outbound_written == 1 and report.outbound_acked == 1
    assert cloud.acks[0]["status"] == "synced"

    fake.tally.invoice_order("GWA-0001")
    report = await cycle()
    assert report.outbound_written == 0  # never written twice
    [[inv]] = cloud.invoice_batches[-1:]
    assert inv["order_references"] == ["GWA-0001"]


def test_command_line_talks_to_a_running_server(
    fake: Running, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.tally.state.sales_orders.append(
        {
            "number": "GWA-0009",
            "date": "2026-12-24",
            "party": "Sharma Kirana Store",
            "lines": [
                {
                    "item": "Toor Dal 1Kg",
                    "qty": "10",
                    "unit": "Kg",
                    "rate": "165",
                    "amount": "1650.00",
                }
            ],
            "total": "1650.00",
        }
    )
    main(["invoice", "GWA-0009", "--url", fake.url])
    assert '"order_number": "GWA-0009"' in capsys.readouterr().out
    main(["mode", "reject", "--url", fake.url])
    assert fake.tally.state.mode == "reject"
    with pytest.raises(SystemExit, match="No Sales Order 'GWA-404'"):
        main(["invoice", "GWA-404", "--url", fake.url])


def test_capture_saves_replies_and_reports_what_the_agent_read(
    fake: Running, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "captured"
    counts = tally_capture.capture(
        tally_url=fake.url, company=COMPANY, out_dir=out, lookback_days=30
    )
    assert counts == {"stock_items.xml": 6, "debtors.xml": 3, "sales_invoices.xml": 0}
    assert (out / "stock_items.xml").read_text().count("<STOCKITEM ") == 6

    # The captured folder can feed a fake Tally in turn.
    running, server = _start(tmp_path / "second", data_dir=out)
    try:
        assert len(running.tally.stock_items()) == 6
    finally:
        server.shutdown()
        server.server_close()
