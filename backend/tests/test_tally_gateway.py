"""Tally gateway (TallyPrime Cloud Access): only the sync agent's own requests reach Tally,
and only with the route's token. The agent's real request builders are used, so the policy
can't drift from what the agent sends."""

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import httpx
import pytest

from app.tally_gateway.main import GatewayRoute, GatewaySettings, create_app, hash_token
from app.tally_gateway.policy import Refused, check_request

AGENT_DIR = Path(__file__).resolve().parents[2] / "sync-agent"
TOKEN = "gw-token-" + "x" * 40


def _agent_xml() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "gunina_agent_tally_xml", AGENT_DIR / "agent" / "tally_xml.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


agent = _agent_xml()
COMPANY = "Sharma & Sons (शर्मा) 2026-27"
ORDER = {
    "order_reference": "ORD-ABC123", "tally_ledger_name": "Gupta <General> Traders",
    "total_amount": "1290.00", "order_date": "2026-12-25T10:00:00Z",
    "items": [{"tally_item_name": "Desi Ghee 1L", "unit": "TIN", "quantity": "2",
               "unit_price": "645.00", "line_total": "1290.00"}],
}


def _agent_requests() -> dict[str, str]:
    return {
        "export: List of Stock Items": agent.build_export_stock_items_xml(COMPANY),
        "export: Sundry Debtors Ledgers": agent.build_export_debtors_xml(COMPANY),
        "export: Gunina Sales Invoices": agent.build_export_sales_invoices_xml(
            COMPANY, date(2026, 12, 18), date(2026, 12, 25)
        ),
        "import: Sales Order": agent.build_sales_order_xml(company_name=COMPANY, order=ORDER),
    }


def test_every_request_the_agent_sends_is_allowed() -> None:
    for kind, xml in _agent_requests().items():
        assert check_request(xml.encode("utf-8")) == kind


def _swap(xml: str, old: str, new: str) -> bytes:
    assert old in xml, old
    return xml.replace(old, new, 1).encode("utf-8")


STOCK = agent.build_export_stock_items_xml("Co")
INVOICES = agent.build_export_sales_invoices_xml("Co", date(2026, 12, 1), date(2026, 12, 2))
ORDER_XML = agent.build_sales_order_xml(company_name="Co", order=ORDER)


@pytest.mark.parametrize(("body", "reason"), [
    # Writes other than creating a Sales Order.
    (_swap(ORDER_XML, 'ACTION="Create"', 'ACTION="Delete"'), "only creating Sales Order"),
    (_swap(ORDER_XML, 'ACTION="Create"', 'ACTION="Alter"'), "only creating Sales Order"),
    (_swap(ORDER_XML, 'VCHTYPE="Sales Order"', 'VCHTYPE="Receipt"'), "only creating Sales"),
    (_swap(ORDER_XML, "<VOUCHER ", '<LEDGER NAME="X" ACTION="Create"></LEDGER><VOUCHER '),
     "LEDGER is not allowed"),
    (_swap(ORDER_XML, "<DATE>", '<UDF:X ACTION="Delete">1</UDF:X><DATE>'),
     "ACTION 'Delete' is not allowed"),
    (_swap(ORDER_XML, "</REQUESTDESC>", "</REQUESTDESC><TDL><TDLMESSAGE/></TDL>"),
     "TDL is not allowed"),
    (_swap(ORDER_XML, "<REPORTNAME>Vouchers</REPORTNAME>", "<REPORTNAME>All Masters"
     "</REPORTNAME>"), "only voucher imports"),
    # Exports other than the agent's, or with more TDL than it sends.
    (_swap(STOCK, "<ID>List of Stock Items</ID>", "<ID>Ledger Vouchers</ID>"),
     "export 'Ledger Vouchers' is not allowed"),
    (_swap(STOCK, "<TYPE>Collection</TYPE><ID>", "<TYPE>Data</TYPE><ID>"),
     "only Collection exports"),
    (_swap(STOCK, "PARTNO,", "PARTNO,PASSWORD,"), "FETCH may only read"),
    (_swap(STOCK, "</COLLECTION>", "<COMPUTE>X:$$SysInfo</COMPUTE></COLLECTION>"),
     "COLLECTION: unexpected COMPUTE"),
    (_swap(STOCK, "</COLLECTION>", '</COLLECTION><COLLECTION NAME="Other"><TYPE>Ledger</TYPE>'
     "</COLLECTION>"), "exactly one COLLECTION"),
    (_swap(STOCK, "</TDLMESSAGE>", '<FUNCTION NAME="F"/></TDLMESSAGE>'),
     "TDLMESSAGE: unexpected FUNCTION"),
    (_swap(STOCK, "</STATICVARIABLES>", "<SVPRINTCONFIG>x</SVPRINTCONFIG></STATICVARIABLES>"),
     "STATICVARIABLES: unexpected SVPRINTCONFIG"),
    (_swap(STOCK, "<TYPE>Stock Item</TYPE>", "<TYPE>Ledger</TYPE>"), "must be a Stock Item"),
    (_swap(INVOICES, "AND NOT $IsCancelled", "AND $$SomethingElse"),
     "only the agent's filter formula"),
    (_swap(INVOICES, "<FILTER>GuninaIsSalesInvoice</FILTER>", ""), "unexpected FILTER"),
    # Other kinds of request and unsafe XML.
    (_swap(STOCK, "<TALLYREQUEST>Export</TALLYREQUEST>", "<TALLYREQUEST>Execute"
     "</TALLYREQUEST>"), "TALLYREQUEST 'Execute' is not allowed"),
    (b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><ENVELOPE/>', "DOCTYPE"),
    (b"<ENVELOPE><HEADER>", "not well-formed"),
    (b"<FOO/>", "root must be ENVELOPE"),
    (b"<ENVELOPE>" + b" " * (2 * 1024 * 1024) + b"</ENVELOPE>", "too large"),
])
def test_anything_else_is_refused(body: bytes, reason: str) -> None:
    with pytest.raises(Refused, match=None) as exc:
        check_request(body)
    assert reason in str(exc.value)


class FakeTunnel:
    def __init__(self, reply: str = "<ENVELOPE/>") -> None:
        self.received: list[httpx.Request] = []
        self.reply = reply
        self.down = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("tunnel down")
        self.received.append(req)
        return httpx.Response(200, text=self.reply, headers={"content-type": "text/xml"})


def _gateway(tunnel: FakeTunnel) -> httpx.AsyncClient:
    settings = GatewaySettings(routes={"sharma": GatewayRoute(
        upstream="https://tally-sharma.tunnel.test",
        token_sha256=hash_token(TOKEN),
        upstream_headers={"CF-Access-Client-Id": "abc"},
    )})
    app = create_app(settings, httpx.AsyncClient(transport=httpx.MockTransport(tunnel.handler)))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gw.test")


async def test_gateway_authenticates_checks_and_forwards() -> None:
    tunnel = FakeTunnel()
    gw = _gateway(tunnel)
    auth = {"Authorization": f"Bearer {TOKEN}"}

    for headers, route in (({}, "sharma"), ({"Authorization": "Bearer wrong"}, "sharma"),
                           (auth, "other"), ({"Authorization": TOKEN}, "sharma")):
        resp = await gw.post(f"/tally/{route}", content=STOCK, headers=headers)
        assert resp.status_code == 401
    refused = await gw.post("/tally/sharma", content=_swap(ORDER_XML, 'ACTION="Create"',
                                                           'ACTION="Delete"'), headers=auth)
    assert refused.status_code == 403 and "Refused by the Tally gateway" in refused.text
    assert tunnel.received == []  # nothing reached Tally

    ok = await gw.post("/tally/sharma", content=STOCK, headers=auth)
    assert ok.status_code == 200 and ok.text == "<ENVELOPE/>"
    [sent] = tunnel.received
    assert str(sent.url) == "https://tally-sharma.tunnel.test"
    assert sent.headers["CF-Access-Client-Id"] == "abc"
    assert "authorization" not in sent.headers  # the agent's token stays at the gateway
    assert sent.content == STOCK.encode()

    tunnel.down = True
    down = await gw.post("/tally/sharma", content=STOCK, headers=auth)
    assert down.status_code == 502
    assert (await gw.get("/health")).json() == {"status": "ok"}


async def test_the_agent_works_through_the_gateway() -> None:
    stock = (
        "<ENVELOPE><STOCKITEM NAME=\"Desi Ghee 1L\"><BASEUNITS>TIN</BASEUNITS>"
        "<STANDARDPRICELIST.LIST><RATE>645.00/TIN</RATE></STANDARDPRICELIST.LIST>"
        "</STOCKITEM></ENVELOPE>"
    )
    tunnel = FakeTunnel(reply=stock)
    client = agent.TallyXMLClient(
        tally_url="https://gw.test/tally/sharma", company_name=COMPANY,
        http_client=_gateway(tunnel), gateway_token=TOKEN,
    )
    [item] = await client.export_stock_items()
    assert item["tally_item_name"] == "Desi Ghee 1L" and item["base_price"] == "645.00"

    without_token = agent.TallyXMLClient(
        tally_url="https://gw.test/tally/sharma", company_name=COMPANY,
        http_client=_gateway(tunnel),
    )
    with pytest.raises(agent.TallyUnavailableError, match="401"):
        await without_token.export_stock_items()
