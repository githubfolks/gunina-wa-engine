"""Sales invoices are exported from Tally with the Gunina order numbers they were made
against, so the cloud can stop counting those orders toward credit exposure."""

from datetime import date
from pathlib import Path

from agent.offline_queue import OfflineQueueStore
from agent.runner import INVOICE_CHUNK_SIZE
from agent.tally_xml import build_export_sales_invoices_xml, parse_sales_invoices_xml
from tests.test_sync_agent_regressions import FakeCloud, FakeTally, _cycle


def _voucher(
    number: str,
    *,
    guid: str = "guid-1",
    party: str = "Sharma Kirana",
    amount: str = "-1416.00",
    cancelled: str = "No",
    order_nos: tuple[str, ...] = (),
    order_list: tuple[str, ...] = (),
) -> str:
    batches = "".join(
        "<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Desi Ghee 1L</STOCKITEMNAME>"
        f"<BATCHALLOCATIONS.LIST><ORDERNO>{n}</ORDERNO></BATCHALLOCATIONS.LIST>"
        "</ALLINVENTORYENTRIES.LIST>"
        for n in order_nos
    )
    orders = "".join(
        f"<INVOICEORDERLIST.LIST><BASICPURCHASEORDERNO>{n}</BASICPURCHASEORDERNO>"
        "</INVOICEORDERLIST.LIST>"
        for n in order_list
    )
    return (
        f'<VOUCHER VCHTYPE="Sales"><GUID>{guid}</GUID><DATE>20261220</DATE>'
        f"<VOUCHERNUMBER>{number}</VOUCHERNUMBER><VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>"
        f"<PARTYLEDGERNAME>{party}</PARTYLEDGERNAME><ISCANCELLED>{cancelled}</ISCANCELLED>"
        "<LEDGERENTRIES.LIST><LEDGERNAME>Output GST</LEDGERNAME><AMOUNT>216.00</AMOUNT>"
        "</LEDGERENTRIES.LIST>"
        f"<LEDGERENTRIES.LIST><LEDGERNAME>{party}</LEDGERNAME>"
        f"<ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>{amount}</AMOUNT></LEDGERENTRIES.LIST>"
        f"{batches}{orders}</VOUCHER>"
    )


def _envelope(*vouchers: str) -> str:
    return f"<ENVELOPE><COLLECTION>{''.join(vouchers)}</COLLECTION></ENVELOPE>"


def test_export_request_asks_for_uncancelled_sales_vouchers_in_the_period() -> None:
    xml = build_export_sales_invoices_xml("Sharma & Sons", date(2026, 12, 1), date(2026, 12, 8))
    assert "<SVFROMDATE>20261201</SVFROMDATE>" in xml
    assert "<SVTODATE>20261208</SVTODATE>" in xml
    assert "Sharma &amp; Sons" in xml
    assert "$$IsSales:$VoucherTypeName AND NOT $IsCancelled" in xml
    assert "INVOICEORDERLIST" in xml and "ALLINVENTORYENTRIES" in xml


def test_invoice_is_parsed_with_party_total_and_linked_order_numbers() -> None:
    [inv] = parse_sales_invoices_xml(
        _envelope(
            _voucher(
                "SI/104",
                order_nos=("ORD-AAA111", "ORD-AAA111"),
                order_list=("ORD-BBB222",),
            )
        )
    )
    assert inv == {
        "tally_voucher_no": "SI/104",
        "tally_voucher_guid": "guid-1",
        "invoice_date": "2026-12-20",
        "amount": "1416.00",  # the party line, not the tax line
        "tally_ledger_name": "Sharma Kirana",
        "order_references": ["ORD-AAA111", "ORD-BBB222"],
        "party_gstin": None,
        "lines": [
            # Each line carries the Sales Order it was billed against.
            {"name": "Desi Ghee 1L", "quantity": "", "rate": "", "amount": "0",
             "order_reference": "ORD-AAA111", "hsn": None},
            {"name": "Desi Ghee 1L", "quantity": "", "rate": "", "amount": "0",
             "order_reference": "ORD-AAA111", "hsn": None},
        ],
        "charges": [{"name": "Output GST", "amount": "216.00"}],
    }


def test_invoice_lines_and_charges_for_the_bill_copy() -> None:
    voucher = (
        '<VOUCHER VCHTYPE="Sales"><GUID>g-9</GUID><DATE>20261207</DATE>'
        "<VOUCHERNUMBER>S/107</VOUCHERNUMBER><PARTYLEDGERNAME>Sharma Kirana</PARTYLEDGERNAME>"
        "<ISCANCELLED>No</ISCANCELLED>"
        # The same ledger lines under both tags: counted once.
        + "".join(
            f"<{tag}><LEDGERNAME>Sharma Kirana</LEDGERNAME><ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
            f"<AMOUNT>-1416.00</AMOUNT></{tag}>"
            f"<{tag}><LEDGERNAME>CGST 9%</LEDGERNAME><AMOUNT>108.00</AMOUNT></{tag}>"
            f"<{tag}><LEDGERNAME>SGST 9%</LEDGERNAME><AMOUNT>108.00</AMOUNT></{tag}>"
            f"<{tag}><LEDGERNAME>Round Off</LEDGERNAME><AMOUNT>0.00</AMOUNT></{tag}>"
            for tag in ("LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST")
        )
        + "<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Desi Ghee 1L</STOCKITEMNAME>"
        "<RATE>600.00/TIN</RATE><AMOUNT>1200.00</AMOUNT>"
        "<ACTUALQTY> 2 TIN</ACTUALQTY><BILLEDQTY> 2 TIN</BILLEDQTY>"
        "</ALLINVENTORYENTRIES.LIST></VOUCHER>"
    )
    [inv] = parse_sales_invoices_xml(_envelope(voucher))
    assert inv["lines"] == [
        {"name": "Desi Ghee 1L", "quantity": "2 TIN", "rate": "600.00/TIN", "amount": "1200.00",
         "order_reference": None, "hsn": None}  # not made against a Sales Order
    ]
    assert inv["charges"] == [
        {"name": "CGST 9%", "amount": "108.00"}, {"name": "SGST 9%", "amount": "108.00"},
    ]


def test_cancelled_and_incomplete_vouchers_are_skipped() -> None:
    invoices = parse_sales_invoices_xml(
        _envelope(
            _voucher("SI/1", cancelled="Yes"),
            _voucher("", guid="g2"),
            _voucher("SI/3", guid="g3", party=""),
            _voucher("SI/4", guid="g4"),
        )
    )
    assert [i["tally_voucher_no"] for i in invoices] == ["SI/4"]


def test_invoice_without_order_link_still_syncs() -> None:
    [inv] = parse_sales_invoices_xml(_envelope(_voucher("SI/9")))
    assert inv["order_references"] == []


async def test_cycle_sends_invoices_after_customers_in_batches(tmp_path: Path) -> None:
    tally, cloud = FakeTally(), FakeCloud()
    tally.debtors_xml = (
        '<ENVELOPE><COLLECTION><LEDGER NAME="Sharma Kirana">'
        "<LEDGERMOBILE>9811100001</LEDGERMOBILE></LEDGER></COLLECTION></ENVELOPE>"
    )
    tally.invoices_xml = _envelope(
        *(_voucher(f"SI/{i}", guid=f"g{i}") for i in range(INVOICE_CHUNK_SIZE * 2 + 5))
    )
    report = await _cycle(tally, cloud, OfflineQueueStore(tmp_path / "q.sqlite3"))

    assert report.inbound_invoices_synced == INVOICE_CHUNK_SIZE * 2 + 5
    assert [len(b) for b in cloud.invoice_batches] == [100, 100, 5]
    # Customers first, so each invoice's customer already exists in the cloud.
    assert cloud.pushed.index("customers") < cloud.pushed.index("invoices")
