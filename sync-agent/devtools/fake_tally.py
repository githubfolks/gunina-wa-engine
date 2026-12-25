"""A stand-in for TallyPrime's XML server (port 9000), for testing without Tally.

It answers the sync agent's requests the way TallyPrime does:

* Exports return the XML files in a data folder (``stock_items.xml``, ``debtors.xml``,
  ``sales_invoices.xml``). Use the bundled samples, or files captured from a real Tally with
  ``devtools.tally_capture`` so the agent is tested against Tally's own formats.
* Sales Order imports are checked against those masters (party ledger, stock items, units,
  godown), stored, and answered with Tally's import response.
* Invoicing a stored Sales Order (``invoice`` command, or only some items with ``--item``)
  adds a Sales voucher made against it, as Tally does when the dealer invoices the order, and
  raises the party's balance. ``cancel-invoice`` takes it out of the export and the balance
  again, as cancelling the voucher in Tally does.

It does not run TDL: the invoice export returns every uncancelled voucher in the date range,
which is what the agent's filter asks real Tally for. Stock closing balances are not reduced.

State (stored orders, generated invoices, failure mode) is kept in a JSON file, so stopping
and restarting the server is like closing and reopening Tally.

Run ``uv run python -m devtools.fake_tally --help``. See devtools/README.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from agent.tally_xml import sanitize_tally_xml

logger = logging.getLogger("fake_tally")

SAMPLE_DATA_DIR = Path(__file__).parent / "sample_data"

# Export collection ID (as the agent sends it) -> data file.
EXPORT_FILES = {
    "List of Stock Items": "stock_items.xml",
    "Sundry Debtors Ledgers": "debtors.xml",
    "Gunina Sales Invoices": "sales_invoices.xml",
}

MODES = {
    "normal": "answer like a working TallyPrime",
    "reject": "refuse every Sales Order import with a LINEERROR",
    "lose-response": "store the Sales Order, then drop the connection without answering",
    "slow": "wait --delay seconds before answering (past the agent's timeout by default)",
    "no-company": "answer as if the company is not open in Tally",
}

TWO_PLACES = Decimal("0.01")


def _money(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _parse(xml_text: str) -> ET.Element:
    return ET.fromstring(sanitize_tally_xml(xml_text))


def _name(elem: ET.Element) -> str:
    return (elem.attrib.get("NAME") or elem.findtext("NAME") or "").strip()


def _number(raw: str | None) -> Decimal:
    match = re.search(r"-?\d+(?:\.\d+)?", (raw or "").replace(",", ""))
    return Decimal(match.group(0)) if match else Decimal("0")


def _qty_unit(raw: str | None) -> tuple[Decimal, str]:
    """``"5 Nos"`` -> (5, "Nos")."""
    text = (raw or "").strip()
    qty = _number(text)
    unit = re.sub(r"^-?[\d,.]+\s*", "", text).strip()
    return qty, unit


def _tally_date(raw: str | None) -> date | None:
    try:
        return datetime.strptime((raw or "").strip(), "%Y%m%d").date()
    except ValueError:
        return None


def import_response(*, created: int = 0, last_vch_id: int = 0, error: str | None = None) -> str:
    errors = 1 if error else 0
    line_error = f"<LINEERROR>{escape(error)}</LINEERROR>" if error else ""
    return (
        "<RESPONSE>"
        f"<CREATED>{created}</CREATED><ALTERED>0</ALTERED><DELETED>0</DELETED>"
        f"<LASTVCHID>{last_vch_id}</LASTVCHID><LASTMID>0</LASTMID><COMBINED>0</COMBINED>"
        f"<IGNORED>0</IGNORED><ERRORS>{errors}</ERRORS><CANCELLED>0</CANCELLED>"
        f"{line_error}</RESPONSE>"
    )


def no_company_response(company: str) -> str:
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA>"
        f"<LINEERROR>Could not set &apos;SVCurrentCompany&apos; to &apos;{escape(company)}"
        "&apos;</LINEERROR></DATA></BODY></ENVELOPE>"
    )


def collection_envelope(inner: str) -> str:
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER>"
        f"<BODY><DESC></DESC><DATA><COLLECTION>{inner}</COLLECTION></DATA></BODY></ENVELOPE>"
    )


@dataclass
class FakeTallyState:
    """Everything the fake Tally has been told since it was first started."""

    path: Path | None
    mode: str = "normal"
    delay_seconds: float = 30.0
    next_vch_id: int = 1001
    next_invoice_no: int = 1
    sales_orders: list[dict[str, Any]] = field(default_factory=list)
    invoices: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None) -> FakeTallyState:
        if path is None or not path.exists():
            return cls(path=path)
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(path=path, **data)

    def save(self) -> None:
        if self.path is None:
            return
        data = {k: v for k, v in self.__dict__.items() if k != "path"}
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def summary(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "delay_seconds": self.delay_seconds,
            "sales_orders": self.sales_orders,
            "invoices": self.invoices,
        }


class FakeTally:
    """Request handling, independent of HTTP so tests can drive it directly."""

    def __init__(
        self,
        *,
        data_dir: Path,
        state: FakeTallyState,
        company: str | None = None,
        godowns: tuple[str, ...] = ("Main Location",),
        gst_rate: Decimal = Decimal("18"),
    ) -> None:
        self.data_dir = data_dir
        self.state = state
        self.company = company
        self.godowns = godowns
        self.gst_rate = gst_rate
        self.lock = threading.Lock()

    # ---- data files -------------------------------------------------------------------

    def _read(self, filename: str) -> str | None:
        path = self.data_dir / filename
        return path.read_text(encoding="utf-8-sig") if path.exists() else None

    def stock_items(self) -> dict[str, str]:
        """Stock item name -> base unit."""
        text = self._read("stock_items.xml")
        if not text:
            return {}
        return {
            _name(e): (e.findtext("BASEUNITS") or "").strip()
            for e in _parse(text).iter("STOCKITEM")
            if _name(e)
        }

    def debtor_names(self) -> set[str]:
        text = self._read("debtors.xml")
        if not text:
            return set()
        return {_name(e) for e in _parse(text).iter("LEDGER") if _name(e)}

    # ---- Tally XML requests -----------------------------------------------------------

    def handle_xml(self, body: str) -> str:
        try:
            root = _parse(body)
        except ET.ParseError as exc:
            return import_response(error=f"Unable to read the XML request: {exc}")
        request = (root.findtext("./HEADER/TALLYREQUEST") or "").strip().lower()
        company = (root.findtext(".//SVCURRENTCOMPANY") or "").strip()

        if self.state.mode == "no-company" or (self.company and company != self.company):
            return no_company_response(company)
        if request == "export":
            return self._export(root)
        if request == "import data":
            return self._import(root)
        return import_response(error=f"Unknown TALLYREQUEST '{request}'")

    def _export(self, root: ET.Element) -> str:
        collection_id = (root.findtext("./HEADER/ID") or "").strip()
        filename = EXPORT_FILES.get(collection_id)
        if filename is None:
            return collection_envelope("")
        if filename == "debtors.xml":
            return self._export_debtors()
        if filename == "sales_invoices.xml":
            from_date = _tally_date(root.findtext(".//SVFROMDATE")) or date.min
            to_date = _tally_date(root.findtext(".//SVTODATE")) or date.max
            return self._export_invoices(from_date, to_date)
        return self._read(filename) or collection_envelope("")

    def _export_debtors(self) -> str:
        text = self._read("debtors.xml")
        if not text:
            return collection_envelope("")
        billed: dict[str, Decimal] = {}
        for inv in self.state.invoices:
            if inv.get("cancelled"):
                continue
            billed[inv["party"]] = billed.get(inv["party"], Decimal("0")) + Decimal(inv["total"])
        if not billed:
            return text  # unchanged: keeps a captured file byte for byte
        root = _parse(text)
        for ledger in root.iter("LEDGER"):
            extra = billed.get(_name(ledger))
            if not extra:
                continue
            balance = ledger.find("CLOSINGBALANCE")
            if balance is None:
                balance = ET.SubElement(ledger, "CLOSINGBALANCE")
            # Sundry Debtors balances are negative when the customer owes money.
            balance.text = str(_money(_number(balance.text) - extra))
        return ET.tostring(root, encoding="unicode")

    def _export_invoices(self, from_date: date, to_date: date) -> str:
        vouchers: list[str] = []
        text = self._read("sales_invoices.xml")
        if text:
            for vch in _parse(text).iter("VOUCHER"):
                when = _tally_date(vch.findtext("DATE"))
                cancelled = (vch.findtext("ISCANCELLED") or "").strip().lower() == "yes"
                if cancelled or (when is not None and not from_date <= when <= to_date):
                    continue
                vouchers.append(ET.tostring(vch, encoding="unicode"))
        for inv in self.state.invoices:
            when = date.fromisoformat(inv["date"])
            if not inv.get("cancelled") and from_date <= when <= to_date:
                vouchers.append(invoice_voucher_xml(inv))
        return collection_envelope("".join(vouchers))

    def _import(self, root: ET.Element) -> str:
        vch = root.find(".//VOUCHER")
        if vch is None:
            return import_response(error="No VOUCHER in the import request")
        vch_type = (vch.attrib.get("VCHTYPE") or vch.findtext("VOUCHERTYPENAME") or "").strip()
        if vch_type != "Sales Order":
            return import_response(error=f"Voucher Type '{vch_type}' does not exist!")
        if self.state.mode == "reject":
            return import_response(error="Rejected by fake Tally (mode: reject)")

        order, error = self._read_sales_order(vch)
        if error:
            logger.warning("Sales Order import refused: %s", error)
            return import_response(error=error)
        assert order is not None
        with self.lock:
            if any(o["number"] == order["number"] for o in self.state.sales_orders):
                # Real Tally accepts a repeated voucher number too: that is how duplicates
                # happen, and why the agent never re-sends an order it may have written.
                logger.warning("Duplicate Sales Order number %s created", order["number"])
            order["vch_id"] = self.state.next_vch_id
            self.state.next_vch_id += 1
            self.state.sales_orders.append(order)
            self.state.save()
        logger.info(
            "Sales Order %s created for %s (%s lines, Rs %s)",
            order["number"],
            order["party"],
            len(order["lines"]),
            order["total"],
        )
        return import_response(created=1, last_vch_id=order["vch_id"])

    def _read_sales_order(self, vch: ET.Element) -> tuple[dict[str, Any] | None, str | None]:
        party = (vch.findtext("PARTYLEDGERNAME") or "").strip()
        debtors = self.debtor_names()
        if debtors and party not in debtors:
            return None, f"Ledger '{party}' does not exist!"
        items = self.stock_items()
        lines = []
        for entry in vch.findall("ALLINVENTORYENTRIES.LIST"):
            item = (entry.findtext("STOCKITEMNAME") or "").strip()
            if items and item not in items:
                return None, f"Stock Item '{item}' does not exist!"
            qty, unit = _qty_unit(entry.findtext("BILLEDQTY") or entry.findtext("ACTUALQTY"))
            base_unit = items.get(item, "")
            if base_unit and unit != base_unit:
                return None, f"Unit '{unit}' does not match '{base_unit}' for Stock Item '{item}'"
            for godown in entry.iter("GODOWNNAME"):
                if (godown.text or "").strip() not in self.godowns:
                    return None, f"Godown '{(godown.text or '').strip()}' does not exist!"
            lines.append(
                {
                    "item": item,
                    "qty": str(qty),
                    "unit": unit,
                    "rate": str(_number(entry.findtext("RATE"))),
                    "amount": str(_money(abs(_number(entry.findtext("AMOUNT"))))),
                }
            )
        if not lines:
            return None, "Sales Order has no stock items"
        number = (vch.findtext("VOUCHERNUMBER") or "").strip()
        when = _tally_date(vch.findtext("DATE")) or date.today()
        total = sum((Decimal(line["amount"]) for line in lines), Decimal("0"))
        return {
            "number": number,
            "date": when.isoformat(),
            "party": party,
            "lines": lines,
            "total": str(_money(total)),
        }, None

    # ---- developer commands -----------------------------------------------------------

    def invoice_order(
        self,
        order_number: str,
        *,
        freight: Decimal = Decimal("0"),
        discount: Decimal = Decimal("0"),
        on: date | None = None,
        quantities: dict[str, Decimal] | None = None,
    ) -> dict[str, Any]:
        """Make a Sales invoice against a stored Sales Order, as the dealer would in Tally.

        ``quantities`` (item name -> quantity) bills only part of the order.
        """
        with self.lock:
            orders = [o for o in self.state.sales_orders if o["number"] == order_number]
            if not orders:
                raise KeyError(f"No Sales Order {order_number!r} in fake Tally")
            order = orders[-1]
            lines = order["lines"]
            if quantities:
                by_item = {line["item"]: line for line in order["lines"]}
                unknown = sorted(set(quantities) - set(by_item))
                if unknown:
                    raise KeyError(f"Not in Sales Order {order_number}: {', '.join(unknown)}")
                lines = [
                    {**by_item[item], "qty": str(qty),
                     "amount": str(_money(qty * Decimal(by_item[item]["rate"])))}
                    for item, qty in quantities.items()
                ]
            subtotal = sum((Decimal(line["amount"]) for line in lines), Decimal("0"))
            taxable = subtotal + freight - discount
            half_gst = _money(taxable * self.gst_rate / 200)
            before_round = taxable + 2 * half_gst
            total = before_round.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            charges = []
            if freight:
                charges.append({"ledger": "Freight Charges", "amount": str(_money(freight))})
            if discount:
                charges.append({"ledger": "Discount Allowed", "amount": str(_money(-discount))})
            if half_gst:
                charges.append({"ledger": "CGST", "amount": str(half_gst)})
                charges.append({"ledger": "SGST", "amount": str(half_gst)})
            if total != before_round:
                charges.append({"ledger": "Round Off", "amount": str(_money(total - before_round))})
            invoice = {
                "number": str(self.state.next_invoice_no),
                "guid": str(uuid.uuid4()),
                "date": (on or date.today()).isoformat(),
                "party": order["party"],
                "order_number": order["number"],
                "lines": lines,
                "charges": charges,
                "total": str(_money(total)),
            }
            self.state.next_invoice_no += 1
            self.state.invoices.append(invoice)
            self.state.save()
        logger.info(
            "Sales invoice %s made against %s (Rs %s)",
            invoice["number"],
            order_number,
            invoice["total"],
        )
        return invoice

    def cancel_invoice(self, number: str) -> dict[str, Any]:
        """Cancel an invoice, as the dealer would in Tally: it leaves the export and the
        customer's balance."""
        with self.lock:
            matches = [i for i in self.state.invoices if i["number"] == number]
            if not matches:
                raise KeyError(f"No invoice {number!r} in fake Tally")
            matches[0]["cancelled"] = True
            self.state.save()
        logger.info("Sales invoice %s cancelled", number)
        return matches[0]

    def set_mode(self, mode: str, delay_seconds: float | None = None) -> None:
        if mode not in MODES:
            raise ValueError(f"Unknown mode {mode!r}; choose from {', '.join(MODES)}")
        with self.lock:
            self.state.mode = mode
            if delay_seconds is not None:
                self.state.delay_seconds = delay_seconds
            self.state.save()
        logger.info("Mode set to %s", mode)

    def reset(self) -> None:
        with self.lock:
            path = self.state.path
            self.state.__dict__.update(FakeTallyState(path=path).__dict__)
            self.state.save()
        logger.info("State reset")


def invoice_voucher_xml(inv: dict[str, Any]) -> str:
    """A Sales voucher made against a Sales Order, in TallyPrime's export layout."""
    party = escape(inv["party"])
    order_no = escape(inv["order_number"])
    ledgers = [
        "<LEDGERENTRIES.LIST>"
        f"<LEDGERNAME>{party}</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>"
        f"<ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-{inv['total']}</AMOUNT>"
        "</LEDGERENTRIES.LIST>"
    ]
    for charge in inv["charges"]:
        ledgers.append(
            "<LEDGERENTRIES.LIST>"
            f"<LEDGERNAME>{escape(charge['ledger'])}</LEDGERNAME>"
            "<ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><ISPARTYLEDGER>No</ISPARTYLEDGER>"
            f"<AMOUNT>{charge['amount']}</AMOUNT></LEDGERENTRIES.LIST>"
        )
    lines = []
    for line in inv["lines"]:
        unit = escape(line["unit"])
        qty = f"{line['qty']} {unit}"
        lines.append(
            "<ALLINVENTORYENTRIES.LIST>"
            f"<STOCKITEMNAME>{escape(line['item'])}</STOCKITEMNAME>"
            "<ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>"
            f"<RATE>{line['rate']}/{unit}</RATE><AMOUNT>{line['amount']}</AMOUNT>"
            f"<ACTUALQTY> {qty}</ACTUALQTY><BILLEDQTY> {qty}</BILLEDQTY>"
            "<BATCHALLOCATIONS.LIST><GODOWNNAME>Main Location</GODOWNNAME>"
            f"<ORDERNO>{order_no}</ORDERNO><AMOUNT>{line['amount']}</AMOUNT>"
            "</BATCHALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>"
        )
    return (
        f'<VOUCHER VCHTYPE="Sales" ACTION="Create" OBJVIEW="Invoice Voucher View">'
        f"<GUID>{inv['guid']}</GUID><DATE>{inv['date'].replace('-', '')}</DATE>"
        f"<VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>"
        f"<VOUCHERNUMBER>{escape(inv['number'])}</VOUCHERNUMBER>"
        f"<PARTYLEDGERNAME>{party}</PARTYLEDGERNAME><ISCANCELLED>No</ISCANCELLED>"
        f"<INVOICEORDERLIST.LIST><BASICPURCHASEORDERNO>{order_no}</BASICPURCHASEORDERNO>"
        "</INVOICEORDERLIST.LIST>" + "".join(ledgers) + "".join(lines) + "</VOUCHER>"
    )


# ---- HTTP server --------------------------------------------------------------------


def make_handler(tally: FakeTally) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeTally/1.0"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.debug("%s %s", self.address_string(), format % args)

        def _send(self, status: int, body: str, content_type: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status: int, payload: Any) -> None:
            self._send(status, json.dumps(payload, indent=2), "application/json")

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/_fake/state":
                self._json(200, tally.state.summary())
            else:
                self._send(200, "<RESPONSE>TallyPrime Server is Running</RESPONSE>", "text/xml")

        def do_POST(self) -> None:  # noqa: N802
            if self.path.startswith("/_fake/"):
                self._control(self.path.rstrip("/"))
                return
            body = self._body().decode("utf-8", errors="replace")
            if tally.state.mode == "slow":
                time.sleep(tally.state.delay_seconds)
            reply = tally.handle_xml(body)
            if tally.state.mode == "lose-response" and "<TALLYREQUEST>Import" in body:
                logger.warning("Dropping the response to an import (mode: lose-response)")
                self.close_connection = True
                return
            self._send(200, reply, "text/xml; charset=utf-8")

        def _control(self, path: str) -> None:
            try:
                args = json.loads(self._body() or b"{}")
                if path == "/_fake/invoice":
                    invoice = tally.invoice_order(
                        args["order"],
                        freight=Decimal(str(args.get("freight", 0))),
                        discount=Decimal(str(args.get("discount", 0))),
                        on=date.fromisoformat(args["date"]) if args.get("date") else None,
                        quantities={
                            item: Decimal(str(qty))
                            for item, qty in (args.get("items") or {}).items()
                        },
                    )
                    self._json(200, invoice)
                elif path == "/_fake/cancel-invoice":
                    self._json(200, tally.cancel_invoice(str(args["number"])))
                elif path == "/_fake/mode":
                    tally.set_mode(args["mode"], args.get("delay"))
                    self._json(200, {"mode": tally.state.mode})
                elif path == "/_fake/reset":
                    tally.reset()
                    self._json(200, {"reset": True})
                else:
                    self._json(404, {"error": f"unknown command {path}"})
            except (KeyError, ValueError, InvalidOperation) as exc:
                self._json(400, {"error": str(exc)})

    return Handler


def make_server(tally: FakeTally, host: str = "127.0.0.1", port: int = 9000) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(tally))
    server.daemon_threads = True
    return server


# ---- command line -------------------------------------------------------------------


def _call(url: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url.rstrip("/") + path,
        data=data,
        method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(json.loads(exc.read()).get("error", str(exc))) from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Fake Tally is not running at {url}: {exc.reason}") from exc


COMMANDS = ("serve", "invoice", "cancel-invoice", "mode", "state", "reset")


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help")):
        argv = ["serve", *argv]  # plain `python -m devtools.fake_tally [options]` serves

    parser = argparse.ArgumentParser(
        prog="python -m devtools.fake_tally", description="Fake TallyPrime XML server."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the server (the default command)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=9000)
    serve.add_argument(
        "--data-dir", type=Path, default=SAMPLE_DATA_DIR, help="folder of Tally XML files"
    )
    serve.add_argument("--state", type=Path, default=Path("fake_tally_state.json"))
    serve.add_argument(
        "--company", help="only answer for this company name (TALLY_COMPANY_NAME); default any"
    )
    serve.add_argument("--godown", action="append", help="godown names (default Main Location)")
    serve.add_argument("--gst-rate", type=Decimal, default=Decimal("18"), help="percent on bills")
    serve.add_argument("--mode", choices=list(MODES), help="start in this mode")
    serve.add_argument("--delay", type=float, help="seconds to wait in slow mode (default 30)")
    serve.add_argument("-v", "--verbose", action="store_true")

    url_help = "the running fake Tally (default http://127.0.0.1:9000)"
    inv = sub.add_parser("invoice", help="invoice a stored Sales Order, as the dealer would")
    inv.add_argument("order", help="the order number, e.g. ORD-1A2B3C4D5E6F")
    inv.add_argument("--freight", default="0")
    inv.add_argument("--discount", default="0")
    inv.add_argument("--date", help="invoice date YYYY-MM-DD (default today)")
    inv.add_argument(
        "--item", action="append", default=[], metavar="NAME=QTY",
        help="bill only part of the order: this item and quantity (repeatable)",
    )
    cancel = sub.add_parser("cancel-invoice", help="cancel an invoice, as the dealer would")
    cancel.add_argument("number", help="the invoice number shown by `invoice` or `state`")

    mode = sub.add_parser("mode", help="change the failure mode while the server runs")
    mode.add_argument(
        "mode", choices=list(MODES), help="; ".join(f"{k}: {v}" for k, v in MODES.items())
    )
    mode.add_argument("--delay", type=float)

    state_cmd = sub.add_parser("state", help="show stored Sales Orders, invoices and mode")
    reset = sub.add_parser("reset", help="forget all Sales Orders and invoices")
    for cmd in (inv, cancel, mode, state_cmd, reset):
        cmd.add_argument("--url", default="http://127.0.0.1:9000", help=url_help)

    args = parser.parse_args(argv)
    if args.command == "invoice":
        payload: dict[str, Any] = {
            "order": args.order,
            "freight": args.freight,
            "discount": args.discount,
        }
        if args.date:
            payload["date"] = args.date
        if args.item:
            try:
                payload["items"] = dict(
                    (name.strip(), qty.strip())
                    for name, qty in (spec.rsplit("=", 1) for spec in args.item)
                )
            except ValueError:
                parser.error('--item takes NAME=QTY, e.g. --item "Desi Ghee 1L=2"')
        print(json.dumps(_call(args.url, "/_fake/invoice", payload), indent=2))
    elif args.command == "cancel-invoice":
        print(json.dumps(
            _call(args.url, "/_fake/cancel-invoice", {"number": args.number}), indent=2
        ))
    elif args.command == "mode":
        print(json.dumps(_call(args.url, "/_fake/mode", {"mode": args.mode, "delay": args.delay})))
    elif args.command == "state":
        print(json.dumps(_call(args.url, "/_fake/state"), indent=2))
    elif args.command == "reset":
        print(json.dumps(_call(args.url, "/_fake/reset", {})))
    else:
        _serve(args)


def _serve(args: argparse.Namespace) -> None:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    state = FakeTallyState.load(args.state)
    tally = FakeTally(
        data_dir=args.data_dir,
        state=state,
        company=args.company,
        godowns=tuple(args.godown or ["Main Location"]),
        gst_rate=args.gst_rate,
    )
    if args.mode:
        tally.set_mode(args.mode, args.delay)
    elif args.delay is not None:
        tally.set_mode(state.mode, args.delay)
    server = make_server(tally, args.host, args.port)
    logger.info(
        "Fake TallyPrime on http://%s:%s (data: %s, state: %s, mode: %s, %s stock items, "
        "%s debtors)",
        args.host,
        args.port,
        args.data_dir,
        args.state,
        state.mode,
        len(tally.stock_items()),
        len(tally.debtor_names()),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopped (state kept in %s)", args.state)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
