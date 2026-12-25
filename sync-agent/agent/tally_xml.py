import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from xml.sax.saxutils import escape

import httpx


class TallyXMLError(RuntimeError):
    """Raised when TallyPrime is unreachable or rejects an XML import."""


class TallyUnavailableError(TallyXMLError):
    """TallyPrime is not reachable (closed, company not open, network). Transient: retry later.
    Raised only when the request cannot have been processed by Tally."""


class TallyResponseLostError(TallyXMLError):
    """The request reached TallyPrime but no usable response came back (read timeout,
    dropped connection, unreadable reply). For a voucher import the outcome is UNKNOWN:
    the voucher may or may not exist, so it must not be written again automatically."""


# XML 1.0 forbids most control characters, but Tally exports often contain them (e.g. &#4;).
_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_CHAR_REF = re.compile(r"&#(x[0-9a-fA-F]+|[0-9]+);")


def _is_valid_xml_codepoint(cp: int) -> bool:
    return (
        cp in (0x9, 0xA, 0xD)
        or 0x20 <= cp <= 0xD7FF
        or 0xE000 <= cp <= 0xFFFD
        or 0x10000 <= cp <= 0x10FFFF
    )


def sanitize_tally_xml(xml_text: str) -> str:
    """Drop characters and character references that are illegal in XML 1.0."""

    def _ref(match: re.Match[str]) -> str:
        raw = match.group(1)
        cp = int(raw[1:], 16) if raw[0] in "xX" else int(raw)
        return match.group(0) if _is_valid_xml_codepoint(cp) else ""

    return _INVALID_XML_CHARS.sub("", _CHAR_REF.sub(_ref, xml_text))


def _parse_xml(xml_text: str) -> ET.Element:
    try:
        return ET.fromstring(sanitize_tally_xml(xml_text))
    except ET.ParseError as exc:
        raise TallyXMLError(f"Malformed Tally XML response: {exc}") from exc


@dataclass
class TallyImportResult:
    created: int
    altered: int
    last_voucher_id: str | None
    line_error: str | None


def _parse_decimal(raw: str | None, default: str = "0") -> Decimal:
    if not raw:
        return Decimal(default)
    match = re.search(r"-?\d+(?:\.\d+)?", raw.replace(",", ""))
    if not match:
        return Decimal(default)
    try:
        return Decimal(match.group(0))
    except InvalidOperation:
        return Decimal(default)


def build_export_stock_items_xml(company_name: str) -> str:
    company = escape(company_name)
    return (
        "<ENVELOPE>"
        "<HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        "<TYPE>Collection</TYPE><ID>List of Stock Items</ID></HEADER>"
        "<BODY><DESC><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
        "</STATICVARIABLES>"
        "<TDL><TDLMESSAGE>"
        '<COLLECTION NAME="List of Stock Items">'
        "<TYPE>Stock Item</TYPE>"
        "<FETCH>GUID,NAME,BASEUNITS,CLOSINGBALANCE,STANDARDPRICELIST,PARTNO,GSTDETAILS,HSNDETAILS</FETCH>"
        "</COLLECTION></TDLMESSAGE></TDL>"
        "</DESC></BODY></ENVELOPE>"
    )


def build_export_debtors_xml(company_name: str) -> str:
    company = escape(company_name)
    return (
        "<ENVELOPE>"
        "<HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        "<TYPE>Collection</TYPE><ID>Sundry Debtors Ledgers</ID></HEADER>"
        "<BODY><DESC><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
        "</STATICVARIABLES>"
        "<TDL><TDLMESSAGE>"
        '<COLLECTION NAME="Sundry Debtors Ledgers">'
        "<TYPE>Ledger</TYPE><CHILDOF>Sundry Debtors</CHILDOF>"
        "<FETCH>GUID,NAME,LEDGERMOBILE,LEDGERPHONE,CREDITLIMIT,CLOSINGBALANCE,"
        "PARTYGSTIN,LEDGSTREGDETAILS,ADDRESS,LEDMAILINGDETAILS,LEDSTATENAME,PINCODE</FETCH>"
        "</COLLECTION></TDLMESSAGE></TDL>"
        "</DESC></BODY></ENVELOPE>"
    )


def _parse_tally_date(raw: str | None) -> date | None:
    try:
        return datetime.strptime((raw or "").strip(), "%Y%m%d").date()
    except ValueError:
        return None


def standard_selling_rate(stock_item: ET.Element, today: date | None = None) -> Decimal:
    """The stock item's standard selling rate in force today.

    Tally keeps selling rates as a dated list (``STANDARDPRICELIST.LIST`` with ``DATE`` and
    ``RATE`` such as ``"1,250.00/Nos"``); a rate applies from its date onwards. Returns 0
    when no rate is set, which the cloud treats as "not orderable" rather than free.
    """
    on = today or date.today()
    best_date: date | None = None
    best_rate = Decimal("0")
    for entry in stock_item.findall("STANDARDPRICELIST.LIST"):
        rate_text = entry.findtext("RATE")
        if not rate_text or not rate_text.strip():
            continue
        applies_from = _parse_tally_date(entry.findtext("DATE"))
        if applies_from is not None and applies_from > on:
            continue  # future price revision, not yet in force
        # Undated entries count as the oldest rate.
        if best_date is None or (applies_from is not None and applies_from >= best_date):
            best_date = applies_from or date.min
            best_rate = abs(_parse_decimal(rate_text))
    return best_rate


def _dated_entry(
    elem: ET.Element, list_tags: tuple[str, ...], today: date | None = None
) -> ET.Element | None:
    """The entry of a dated Tally list (GST or mailing details) in force today: the latest
    APPLICABLEFROM on or before today; undated entries count as the oldest."""
    on = today or date.today()
    best: ET.Element | None = None
    best_date = date.min
    for tag in list_tags:
        for entry in elem.findall(tag):
            applies_from = _parse_tally_date(entry.findtext("APPLICABLEFROM")) or date.min
            if applies_from > on:
                continue
            if best is None or applies_from >= best_date:
                best, best_date = entry, applies_from
    return best


def _first_text(elem: ET.Element | None, *tags: str) -> str:
    if elem is None:
        return ""
    for tag in tags:
        for found in elem.iter(tag):
            if (found.text or "").strip():
                return found.text.strip()
    return ""


def stock_item_hsn(stock_item: ET.Element, today: date | None = None) -> str | None:
    """HSN code from the stock item's GST details (TallyPrime keeps a dated list:
    GSTDETAILS.LIST in older releases, HSNDETAILS.LIST from TallyPrime 3)."""
    entry = _dated_entry(stock_item, ("HSNDETAILS.LIST", "GSTDETAILS.LIST"), today)
    return _first_text(entry, "HSNCODE", "HSN") or stock_item.findtext("HSNCODE") or None


def ledger_gstin(ledger: ET.Element, today: date | None = None) -> str | None:
    entry = _dated_entry(ledger, ("LEDGSTREGDETAILS.LIST",), today)
    return _first_text(entry, "GSTIN") or (ledger.findtext("PARTYGSTIN") or "").strip() or None


def ledger_address(ledger: ET.Element, today: date | None = None) -> str | None:
    """Mailing address lines, state and PIN code (LEDMAILINGDETAILS.LIST from TallyPrime 3,
    otherwise the ledger's own ADDRESS.LIST)."""
    source = _dated_entry(ledger, ("LEDMAILINGDETAILS.LIST",), today) or ledger
    lines = [
        (a.text or "").strip()
        for block in source.findall("ADDRESS.LIST")
        for a in block.findall("ADDRESS")
        if (a.text or "").strip()
    ]
    state = _first_text(source, "STATE") or (ledger.findtext("LEDSTATENAME") or "").strip()
    pin = (source.findtext("PINCODE") or ledger.findtext("PINCODE") or "").strip()
    tail = " ".join(p for p in (state, pin) if p)
    if tail:
        lines.append(tail)
    return "\n".join(lines)[:1000] or None


def parse_stock_items_xml(xml_text: str, today: date | None = None) -> list[dict[str, Any]]:
    root = _parse_xml(xml_text)
    items: list[dict[str, Any]] = []
    for elem in root.findall(".//STOCKITEM"):
        name = (elem.attrib.get("NAME") or elem.findtext("NAME") or "").strip()
        if not name:
            continue
        sku = (elem.findtext("PARTNO") or name).strip()
        guid = (elem.findtext("GUID") or "").strip() or None
        unit = (elem.findtext("BASEUNITS") or "PCS").strip()
        stock_qty = _parse_decimal(elem.findtext("CLOSINGBALANCE"))
        base_price = standard_selling_rate(elem, today)
        hsn = stock_item_hsn(elem, today)
        items.append(
            {
                "sku": sku,
                "tally_item_guid": guid,
                "tally_item_name": name,
                "unit": unit,
                "base_price": str(base_price),
                "stock_qty": str(stock_qty),
                "is_active": True,
                **({"hsn_code": hsn} if hsn else {}),
            }
        )
    return items


def parse_debtors_xml(xml_text: str) -> list[dict[str, Any]]:
    root = _parse_xml(xml_text)
    customers: list[dict[str, Any]] = []
    for elem in root.findall(".//LEDGER"):
        name = (elem.attrib.get("NAME") or elem.findtext("NAME") or "").strip()
        phone = (
            elem.findtext("LEDGERMOBILE") or elem.findtext("LEDGERPHONE") or ""
        ).strip()
        digits = re.sub(r"\D", "", phone)
        if not name or len(digits) < 8:
            continue
        guid = (elem.findtext("GUID") or "").strip() or None
        credit_limit = abs(_parse_decimal(elem.findtext("CREDITLIMIT")))
        # In Tally, Sundry Debtors debit balance is negative; convert to positive receivable
        raw_balance = _parse_decimal(elem.findtext("CLOSINGBALANCE"))
        ledger_balance = abs(raw_balance) if raw_balance < 0 else Decimal("0.00")
        customers.append(
            {
                "whatsapp_phone": digits,
                "name": name,
                "tally_ledger_guid": guid,
                "tally_ledger_name": name,
                "credit_limit": str(credit_limit),
                "ledger_balance": str(ledger_balance),
                "gstin": ledger_gstin(elem),
                "address": ledger_address(elem),
            }
        )
    return customers


def build_export_sales_invoices_xml(company_name: str, from_date: date, to_date: date) -> str:
    """Sales vouchers (any voucher type under Sales) dated within the period, uncancelled.

    Order links come from the inventory lines' order numbers and the voucher's order list,
    which Tally fills in when the invoice is made against a Sales Order.
    """
    company = escape(company_name)
    return (
        "<ENVELOPE>"
        "<HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        "<TYPE>Collection</TYPE><ID>Gunina Sales Invoices</ID></HEADER>"
        "<BODY><DESC><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>"
        f"<SVFROMDATE>{from_date:%Y%m%d}</SVFROMDATE>"
        f"<SVTODATE>{to_date:%Y%m%d}</SVTODATE>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
        "</STATICVARIABLES>"
        "<TDL><TDLMESSAGE>"
        '<COLLECTION NAME="Gunina Sales Invoices">'
        "<TYPE>Voucher</TYPE>"
        "<FETCH>GUID,DATE,VOUCHERNUMBER,VOUCHERTYPENAME,PARTYLEDGERNAME,PARTYGSTIN,ISCANCELLED,"
        "LEDGERENTRIES,ALLLEDGERENTRIES,ALLINVENTORYENTRIES,INVOICEORDERLIST</FETCH>"
        "<FILTER>GuninaIsSalesInvoice</FILTER>"
        "</COLLECTION>"
        '<SYSTEM TYPE="Formulae" NAME="GuninaIsSalesInvoice">'
        "$$IsSales:$VoucherTypeName AND NOT $IsCancelled"
        "</SYSTEM>"
        "</TDLMESSAGE></TDL>"
        "</DESC></BODY></ENVELOPE>"
    )


def _invoice_amount(voucher: ET.Element, party: str) -> Decimal:
    """The party ledger line's amount (Tally shows the debit to the customer as negative)."""
    for tag in ("LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST"):
        for entry in voucher.findall(tag):
            is_party = (entry.findtext("ISPARTYLEDGER") or "").strip().lower() == "yes"
            name = (entry.findtext("LEDGERNAME") or "").strip()
            if is_party or (party and name == party):
                return abs(_parse_decimal(entry.findtext("AMOUNT")))
    return Decimal("0")


def _entries(voucher: ET.Element, *tags: str) -> list[ET.Element]:
    """Entries under the first of ``tags`` the voucher has (Tally may repeat the same lines
    under both the short and the ALL... tag, so only one is used)."""
    for tag in tags:
        found = voucher.findall(tag)
        if found:
            return found
    return []


def _invoice_details(voucher: ET.Element, party: str) -> dict[str, list[dict[str, Any]]]:
    """Item lines and the other ledger lines (GST, freight, discount, round-off) of a sales
    voucher, for the bill copy the cloud sends customers. Charge amounts keep Tally's sign
    on a sales voucher: positive adds to the bill, negative (e.g. a discount) reduces it."""
    lines = []
    for entry in _entries(voucher, "ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST"):
        name = (entry.findtext("STOCKITEMNAME") or "").strip()
        if not name:
            continue
        # The Sales Order this line was billed against (Tally keeps it per line, in the
        # batch allocation), so the cloud knows how much of each order has been billed.
        line_order = next(
            (
                (elem.text or "").strip()
                for elem in entry.iter("ORDERNO")
                if (elem.text or "").strip()
            ),
            None,
        )
        lines.append(
            {
                "order_reference": line_order,
                "name": name,
                "quantity": (entry.findtext("BILLEDQTY") or entry.findtext("ACTUALQTY") or "")
                .strip(),
                "rate": (entry.findtext("RATE") or "").strip(),
                "amount": str(abs(_parse_decimal(entry.findtext("AMOUNT")))),
                "hsn": _first_text(entry, "GSTHSNNAME", "HSNCODE") or None,
            }
        )
    charges = []
    for entry in _entries(voucher, "LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST"):
        name = (entry.findtext("LEDGERNAME") or "").strip()
        is_party = (entry.findtext("ISPARTYLEDGER") or "").strip().lower() == "yes"
        amount = _parse_decimal(entry.findtext("AMOUNT"))
        if not name or is_party or name == party or amount == 0:
            continue
        charges.append({"name": name, "amount": str(amount)})
    return {"lines": lines, "charges": charges}


def parse_sales_invoices_xml(xml_text: str) -> list[dict[str, Any]]:
    root = _parse_xml(xml_text)
    invoices: list[dict[str, Any]] = []
    for vch in root.findall(".//VOUCHER"):
        if (vch.findtext("ISCANCELLED") or "").strip().lower() == "yes":
            continue
        number = (vch.findtext("VOUCHERNUMBER") or "").strip()
        party = (vch.findtext("PARTYLEDGERNAME") or "").strip()
        when = _parse_tally_date(vch.findtext("DATE"))
        if not number or not party or when is None:
            continue
        refs = {
            (elem.text or "").strip()
            for elem in vch.iter()
            if elem.tag in ("ORDERNO", "BASICPURCHASEORDERNO") and (elem.text or "").strip()
        }
        invoices.append(
            {
                "tally_voucher_no": number,
                "tally_voucher_guid": (vch.findtext("GUID") or "").strip() or None,
                "invoice_date": when.isoformat(),
                "amount": str(_invoice_amount(vch, party)),
                "tally_ledger_name": party,
                "order_references": sorted(refs),
                "party_gstin": (vch.findtext("PARTYGSTIN") or "").strip() or None,
                **_invoice_details(vch, party),
            }
        )
    return invoices


def build_sales_order_xml(
    *,
    company_name: str,
    order: dict[str, Any],
    default_godown: str = "Main Location",
) -> str:
    """Build TallyPrime Sales Order import XML (v1: Sales Order only, Tally handles GST/Invoice)."""
    order_ref = escape(str(order["order_reference"]))
    party_name = escape(str(order["tally_ledger_name"]))
    company = escape(company_name)
    godown = escape(default_godown)
    total_amount = Decimal(str(order["total_amount"]))

    order_date_raw = str(order["order_date"])
    try:
        dt = datetime.fromisoformat(order_date_raw.replace("Z", "+00:00"))
        tally_date = dt.strftime("%Y%m%d")
    except ValueError:
        tally_date = datetime.now().strftime("%Y%m%d")

    inventory_blocks: list[str] = []
    for item in order["items"]:
        item_name = escape(str(item["tally_item_name"]))
        unit = escape(str(item["unit"]))
        qty = Decimal(str(item["quantity"]))
        rate = Decimal(str(item["unit_price"]))
        line_total = Decimal(str(item["line_total"]))
        qty_str = f"{qty} {unit}"
        inventory_blocks.append(
            "<ALLINVENTORYENTRIES.LIST>"
            f"<STOCKITEMNAME>{item_name}</STOCKITEMNAME>"
            "<ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>"
            f"<RATE>{rate}/{unit}</RATE>"
            f"<AMOUNT>{line_total}</AMOUNT>"
            f"<ACTUALQTY>{qty_str}</ACTUALQTY>"
            f"<BILLEDQTY>{qty_str}</BILLEDQTY>"
            "<BATCHALLOCATIONS.LIST>"
            f"<GODOWNNAME>{godown}</GODOWNNAME>"
            "<BATCHNAME>Primary Batch</BATCHNAME>"
            f"<ORDERNO>{order_ref}</ORDERNO>"
            f"<AMOUNT>{line_total}</AMOUNT>"
            f"<ACTUALQTY>{qty_str}</ACTUALQTY>"
            f"<BILLEDQTY>{qty_str}</BILLEDQTY>"
            "</BATCHALLOCATIONS.LIST>"
            "</ALLINVENTORYENTRIES.LIST>"
        )

    return (
        "<ENVELOPE>"
        "<HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>"
        "<BODY><IMPORTDATA>"
        "<REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME>"
        f"<STATICVARIABLES><SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY></STATICVARIABLES>"
        "</REQUESTDESC>"
        "<REQUESTDATA><TALLYMESSAGE xmlns:UDF=\"TallyUDF\">"
        '<VOUCHER VCHTYPE="Sales Order" ACTION="Create" OBJVIEW="Invoice Voucher View">'
        f"<DATE>{tally_date}</DATE>"
        "<VOUCHERTYPENAME>Sales Order</VOUCHERTYPENAME>"
        f"<VOUCHERNUMBER>{order_ref}</VOUCHERNUMBER>"
        f"<REFERENCE>{order_ref}</REFERENCE>"
        f"<PARTYLEDGERNAME>{party_name}</PARTYLEDGERNAME>"
        f"<PARTYNAME>{party_name}</PARTYNAME>"
        "<PERSISTEDVIEW>Invoice Voucher View</PERSISTEDVIEW>"
        "<ISINVOICE>Yes</ISINVOICE>"
        "<LEDGERENTRIES.LIST>"
        f"<LEDGERNAME>{party_name}</LEDGERNAME>"
        "<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>"
        "<ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
        f"<AMOUNT>-{total_amount}</AMOUNT>"
        "</LEDGERENTRIES.LIST>"
        + "".join(inventory_blocks)
        + "</VOUCHER></TALLYMESSAGE></REQUESTDATA>"
        "</IMPORTDATA></BODY></ENVELOPE>"
    )


def parse_tally_import_response(xml_text: str) -> TallyImportResult:
    root = _parse_xml(xml_text)
    created = int(root.findtext(".//CREATED") or "0")
    altered = int(root.findtext(".//ALTERED") or "0")
    last_vch_id = (root.findtext(".//LASTVCHID") or "").strip() or None
    line_error = (root.findtext(".//LINEERROR") or "").strip() or None
    return TallyImportResult(
        created=created,
        altered=altered,
        last_voucher_id=last_vch_id,
        line_error=line_error,
    )


class TallyXMLClient:
    def __init__(
        self,
        *,
        tally_url: str,
        company_name: str,
        default_godown: str = "Main Location",
        timeout_seconds: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
        gateway_token: str | None = None,
    ) -> None:
        self.tally_url = tally_url
        self.gateway_token = gateway_token
        self.company_name = company_name
        self.default_godown = default_godown
        self.timeout_seconds = timeout_seconds
        self._external_client = http_client

    async def _post_xml(self, xml_body: str) -> str:
        headers = {"Content-Type": "application/xml"}
        if self.gateway_token:  # Tally behind the Gunina Tally gateway
            headers["Authorization"] = f"Bearer {self.gateway_token}"
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    self.tally_url,
                    content=xml_body.encode("utf-8"),
                    headers=headers,
                    timeout=self.timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    resp = await client.post(
                        self.tally_url,
                        content=xml_body.encode("utf-8"),
                        headers=headers,
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # Connection never established: Tally cannot have processed the request.
            raise TallyUnavailableError(f"TallyPrime unreachable: {exc!r}") from exc
        except httpx.HTTPError as exc:
            raise TallyResponseLostError(f"No response from TallyPrime: {exc!r}") from exc

        if resp.status_code >= 400:
            raise TallyUnavailableError(f"TallyPrime HTTP error ({resp.status_code})")
        return resp.text

    async def export_stock_items(self) -> list[dict[str, Any]]:
        xml_resp = await self._post_xml(build_export_stock_items_xml(self.company_name))
        return parse_stock_items_xml(xml_resp)

    async def export_debtors(self) -> list[dict[str, Any]]:
        xml_resp = await self._post_xml(build_export_debtors_xml(self.company_name))
        return parse_debtors_xml(xml_resp)

    async def export_sales_invoices(
        self, lookback_days: int, today: date | None = None
    ) -> list[dict[str, Any]]:
        """Sales invoices dated in the last ``lookback_days`` days (re-sent every cycle; the
        cloud upserts them, so amendments and late order links are picked up)."""
        end = today or date.today()
        start = end - timedelta(days=lookback_days)
        xml_resp = await self._post_xml(
            build_export_sales_invoices_xml(self.company_name, start, end)
        )
        return parse_sales_invoices_xml(xml_resp)

    async def create_sales_order(self, order: dict[str, Any]) -> TallyImportResult:
        xml_body = build_sales_order_xml(
            company_name=self.company_name,
            order=order,
            default_godown=self.default_godown,
        )
        xml_resp = await self._post_xml(xml_body)
        try:
            result = parse_tally_import_response(xml_resp)
        except TallyXMLError as exc:
            # Tally answered but we cannot read whether it created the voucher.
            raise TallyResponseLostError(str(exc)) from exc
        if result.line_error or (result.created == 0 and result.altered == 0):
            raise TallyXMLError(result.line_error or "TallyPrime did not create Sales Order")
        return result
