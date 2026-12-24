"""Regression tests: malformed Tally XML and never re-sending a voucher whose outcome is unknown."""

from pathlib import Path

import httpx
import pytest

from agent.offline_queue import OfflineQueueStore
from agent.tally_xml import (
    TallyXMLError,
    parse_debtors_xml,
    parse_stock_items_xml,
    sanitize_tally_xml,
)
from tests.test_sync_agent_regressions import ORDER, FakeCloud, FakeTally, _cycle

# Real Tally exports contain control-character references that are illegal in XML 1.0.
STOCK_WITH_CONTROL_CHARS = """
<ENVELOPE><BODY><DATA><COLLECTION>
  <STOCKITEM NAME="Amul&#4; Butter 500g"><PARTNO>AMUL-500</PARTNO>
    <BASEUNITS>BOX</BASEUNITS><CLOSINGBALANCE>5 BOX</CLOSINGBALANCE>
    <STANDARDPRICELIST.LIST><DATE>20240401</DATE><RATE>250.00/BOX</RATE></STANDARDPRICELIST.LIST></STOCKITEM>
  <STOCKITEM NAME="Ghee \x01 1L &#x1F;&#233;"><PARTNO>GHEE-1L</PARTNO></STOCKITEM>
</COLLECTION></DATA></BODY></ENVELOPE>
"""


def test_tally_exports_with_illegal_xml_characters_still_parse() -> None:
    items = parse_stock_items_xml(STOCK_WITH_CONTROL_CHARS)
    assert [i["tally_item_name"] for i in items] == ["Amul Butter 500g", "Ghee  1L é"]
    assert sanitize_tally_xml("a&#9;b&#0;c&#x7;") == "a&#9;bc"  # tab kept, NUL/BEL dropped


def test_truly_malformed_export_raises_tally_error_not_parse_error() -> None:
    with pytest.raises(TallyXMLError):
        parse_debtors_xml("<ENVELOPE><LEDGER NAME='x'>")


class FlakyTally(FakeTally):
    def __init__(self) -> None:
        super().__init__()
        self.broken_stock_export = False
        self.lose_write_response = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = req.content.decode("utf-8")
        if self.broken_stock_export and "List of Stock Items" in body:
            return httpx.Response(200, text="<ENVELOPE><STOCKITEM")
        if self.lose_write_response and 'VCHTYPE="Sales Order"' in body:
            self.sales_order_writes += 1  # Tally received it...
            raise httpx.ReadTimeout("no response", request=req)  # ...but the reply is lost
        return super().handler(req)


async def test_one_failing_export_does_not_block_customers_or_outbound_orders(
    tmp_path: Path,
) -> None:
    tally, cloud = FlakyTally(), FakeCloud()
    tally.broken_stock_export = True
    cloud.outbound = [ORDER]
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    report = await _cycle(tally, cloud, queue)
    assert report.inbound_export_errors == 1
    assert report.outbound_written == 1  # write-backs still ran this cycle
    assert [a["status"] for a in cloud.acks] == ["synced"]


async def test_lost_tally_response_is_reported_for_review_and_never_resent(
    tmp_path: Path,
) -> None:
    tally, cloud = FlakyTally(), FakeCloud()
    tally.lose_write_response = True
    cloud.outbound = [ORDER]
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")

    report = await _cycle(tally, cloud, queue)
    assert report.outbound_needs_review == 1
    assert len(cloud.acks) == 1
    assert cloud.acks[0]["status"] == "failed"
    assert "Outcome unknown" in cloud.acks[0]["error_message"]

    # Later cycles (Tally healthy again) must not write the voucher a second time.
    tally.lose_write_response = False
    await _cycle(tally, cloud, queue)
    await _cycle(tally, cloud, queue)
    assert tally.sales_order_writes == 1


async def test_order_left_mid_write_by_a_crash_is_not_resent(tmp_path: Path) -> None:
    tally, cloud = FlakyTally(), FakeCloud()
    queue = OfflineQueueStore(tmp_path / "q.sqlite3")
    # Simulate a crash after mark_writing() but before the result was recorded.
    queue.upsert_outbound_order(ORDER)
    queue.mark_writing(ORDER["order_reference"])

    report = await _cycle(tally, cloud, queue)
    assert tally.sales_order_writes == 0
    assert report.outbound_needs_review == 1
    assert cloud.acks[0]["status"] == "failed"
    assert "Outcome unknown" in cloud.acks[0]["error_message"]
