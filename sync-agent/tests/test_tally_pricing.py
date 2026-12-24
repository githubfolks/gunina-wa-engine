"""Selling prices come from Tally's dated standard price list (STANDARDPRICELIST.LIST)."""

from datetime import date

from agent.tally_xml import build_export_stock_items_xml, parse_stock_items_xml


def _stock(price_lists: str) -> str:
    return (
        "<ENVELOPE><BODY><DATA><COLLECTION>"
        '<STOCKITEM NAME="Desi Ghee 1L"><PARTNO>GHEE-1L</PARTNO><BASEUNITS>Nos</BASEUNITS>'
        f"<CLOSINGBALANCE>40 Nos</CLOSINGBALANCE>{price_lists}</STOCKITEM>"
        "</COLLECTION></DATA></BODY></ENVELOPE>"
    )


def _rate(day: str, rate: str) -> str:
    return f"<STANDARDPRICELIST.LIST><DATE>{day}</DATE><RATE>{rate}</RATE></STANDARDPRICELIST.LIST>"


TODAY = date(2026, 6, 15)


def test_export_request_fetches_the_standard_price_list() -> None:
    assert "STANDARDPRICELIST" in build_export_stock_items_xml("Co")


def test_latest_rate_in_force_is_used_and_future_revisions_are_ignored() -> None:
    xml = _stock(
        _rate("20250401", "550.00/Nos")
        + _rate("20260401", "1,250.00/Nos")  # current: from 1 Apr 2026
        + _rate("20260701", "1,300.00/Nos")  # announced for July, not yet in force
    )
    [item] = parse_stock_items_xml(xml, today=TODAY)
    assert item["base_price"] == "1250.00"


def test_rate_order_in_the_export_does_not_matter() -> None:
    xml = _stock(_rate("20260401", "620/Nos") + _rate("20250401", "600/Nos"))
    [item] = parse_stock_items_xml(xml, today=TODAY)
    assert item["base_price"] == "620"


def test_item_without_a_selling_rate_is_sent_with_price_zero() -> None:
    # Not orderable in the cloud (price 0 is refused there), but stock still syncs.
    [item] = parse_stock_items_xml(_stock(""), today=TODAY)
    assert item["base_price"] == "0"
    [future_only] = parse_stock_items_xml(_stock(_rate("20270101", "99/Nos")), today=TODAY)
    assert future_only["base_price"] == "0"
