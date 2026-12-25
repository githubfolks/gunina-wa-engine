"""Which Tally XML requests the gateway lets through: exactly the shapes the sync agent
sends, and nothing else.

TallyPrime's XML port runs whatever it is given: any export, any import (alter or delete
masters and vouchers) and embedded TDL, which is a programming language. Through a tunnel
that port would be reachable from the internet, so the gateway allows only:

* the agent's three exports (stock items, Sundry Debtors ledgers, sales invoices), each with
  its own collection definition, read-only FETCH fields and the one fixed filter formula;
* Sales Order imports that create vouchers, with no TDL and no other Tally object.

Anything else, including a DOCTYPE or entity declaration, is refused before it reaches
Tally. The rules follow ``sync-agent/agent/tally_xml.py``; tests check the agent's real
requests pass.
"""

import xml.etree.ElementTree as ET

MAX_REQUEST_BYTES = 2 * 1024 * 1024

# Export collection name -> (object type, FETCH fields it may read, CHILDOF, FILTER).
EXPORTS: dict[str, tuple[str, frozenset[str], str | None, str | None]] = {
    "List of Stock Items": (
        "Stock Item",
        frozenset({"GUID", "NAME", "BASEUNITS", "CLOSINGBALANCE", "STANDARDPRICELIST",
                   "PARTNO", "GSTDETAILS", "HSNDETAILS"}),
        None, None,
    ),
    "Sundry Debtors Ledgers": (
        "Ledger",
        frozenset({"GUID", "NAME", "LEDGERMOBILE", "LEDGERPHONE", "CREDITLIMIT",
                   "CLOSINGBALANCE", "PARTYGSTIN", "LEDGSTREGDETAILS", "ADDRESS",
                   "LEDMAILINGDETAILS", "LEDSTATENAME", "PINCODE"}),
        "Sundry Debtors", None,
    ),
    "Gunina Sales Invoices": (
        "Voucher",
        frozenset({"GUID", "DATE", "VOUCHERNUMBER", "VOUCHERTYPENAME", "PARTYLEDGERNAME",
                   "PARTYGSTIN", "ISCANCELLED", "LEDGERENTRIES", "ALLLEDGERENTRIES",
                   "ALLINVENTORYENTRIES", "INVOICEORDERLIST"}),
        None, "GuninaIsSalesInvoice",
    ),
}
FORMULAE = {"GuninaIsSalesInvoice": "$$IsSales:$VoucherTypeName AND NOT $IsCancelled"}
EXPORT_VARIABLES = frozenset({"SVCURRENTCOMPANY", "SVEXPORTFORMAT", "SVFROMDATE", "SVTODATE"})
EXPORT_FORMAT = "$$SysName:XML"

# Inside an imported Sales Order: Tally objects or TDL that must never appear.
FORBIDDEN_IN_IMPORT = frozenset({
    "TDL", "TDLMESSAGE", "COLLECTION", "SYSTEM", "REPORT", "FORM", "PART", "LINE", "FIELD",
    "FUNCTION", "OBJECT", "LEDGER", "GROUP", "STOCKITEM", "STOCKGROUP", "UNIT", "GODOWN",
    "VOUCHERTYPE", "COMPANY", "COSTCENTRE", "CURRENCY", "BUDGET", "ATTENDANCETYPE",
})


class Refused(ValueError):
    """The request isn't one the sync agent sends."""


def _text(elem: ET.Element | None) -> str:
    return (elem.text or "").strip() if elem is not None else ""


def _only(elem: ET.Element, allowed: set[str] | frozenset[str], where: str) -> None:
    extra = sorted({child.tag for child in elem} - set(allowed))
    if extra:
        raise Refused(f"{where}: unexpected {', '.join(extra)}")


def check_request(body: bytes) -> str:
    """"export: <collection>" or "import: Sales Order" for an allowed request; raises
    Refused otherwise."""
    if len(body) > MAX_REQUEST_BYTES:
        raise Refused("request too large")
    head = body[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in body.upper():
        raise Refused("DOCTYPE and entity declarations are not allowed")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise Refused(f"not well-formed XML ({exc})") from exc
    if root.tag != "ENVELOPE":
        raise Refused("root must be ENVELOPE")
    _only(root, {"HEADER", "BODY"}, "ENVELOPE")
    request = _text(root.find("HEADER/TALLYREQUEST"))
    if request == "Export":
        return _check_export(root)
    if request == "Import Data":
        return _check_import(root)
    raise Refused(f"TALLYREQUEST '{request}' is not allowed")


def _check_export(root: ET.Element) -> str:
    header = root.find("HEADER")
    assert header is not None
    _only(header, {"VERSION", "TALLYREQUEST", "TYPE", "ID"}, "HEADER")
    if _text(header.find("TYPE")) != "Collection":
        raise Refused("only Collection exports are allowed")
    name = _text(header.find("ID"))
    if name not in EXPORTS:
        raise Refused(f"export '{name}' is not allowed")
    obj_type, fetchable, child_of, filter_name = EXPORTS[name]

    body = root.find("BODY")
    if body is None:
        raise Refused("BODY missing")
    _only(body, {"DESC"}, "BODY")
    desc = body.find("DESC")
    if desc is None:
        raise Refused("DESC missing")
    _only(desc, {"STATICVARIABLES", "TDL"}, "DESC")
    variables = desc.find("STATICVARIABLES")
    if variables is not None:
        _only(variables, EXPORT_VARIABLES, "STATICVARIABLES")
        export_format = variables.find("SVEXPORTFORMAT")
        if export_format is not None and _text(export_format) != EXPORT_FORMAT:
            raise Refused("SVEXPORTFORMAT must be XML")
        for var in variables:
            if len(var):
                raise Refused(f"{var.tag} must be plain text")
    tdl = desc.find("TDL")
    if tdl is None:
        raise Refused("TDL collection definition missing")
    _only(tdl, {"TDLMESSAGE"}, "TDL")
    message = tdl.find("TDLMESSAGE")
    if message is None:
        raise Refused("TDLMESSAGE missing")
    _only(message, {"COLLECTION", "SYSTEM"}, "TDLMESSAGE")

    collections = message.findall("COLLECTION")
    if len(collections) != 1:
        raise Refused("exactly one COLLECTION is allowed")
    collection = collections[0]
    if dict(collection.attrib) != {"NAME": name}:
        raise Refused("COLLECTION must only be named after the export")
    _only(collection, {"TYPE", "FETCH", "CHILDOF", "FILTER"}, "COLLECTION")
    if _text(collection.find("TYPE")) != obj_type:
        raise Refused(f"'{name}' must be a {obj_type} collection")
    fetched = {f.strip() for f in _text(collection.find("FETCH")).split(",") if f.strip()}
    if not fetched or not fetched <= fetchable:
        raise Refused(f"FETCH may only read: {', '.join(sorted(fetchable))}")
    if _text(collection.find("CHILDOF")) != (child_of or ""):
        raise Refused("unexpected CHILDOF")
    if _text(collection.find("FILTER")) != (filter_name or ""):
        raise Refused("unexpected FILTER")

    systems = message.findall("SYSTEM")
    wanted = {filter_name: FORMULAE[filter_name]} if filter_name else {}
    found = {}
    for system in systems:
        if system.attrib.get("TYPE") != "Formulae" or set(system.attrib) != {"TYPE", "NAME"} \
                or len(system):
            raise Refused("only the agent's filter formula is allowed")
        found[system.attrib["NAME"]] = _text(system)
    if found != wanted:
        raise Refused("only the agent's filter formula is allowed")
    return f"export: {name}"


def _check_import(root: ET.Element) -> str:
    header = root.find("HEADER")
    assert header is not None
    _only(header, {"TALLYREQUEST"}, "HEADER")
    for elem in root.iter():
        if elem.tag in FORBIDDEN_IN_IMPORT:
            raise Refused(f"{elem.tag} is not allowed in an import")
    body = root.find("BODY")
    if body is None:
        raise Refused("BODY missing")
    _only(body, {"IMPORTDATA"}, "BODY")
    data = body.find("IMPORTDATA")
    assert data is not None
    _only(data, {"REQUESTDESC", "REQUESTDATA"}, "IMPORTDATA")
    desc = data.find("REQUESTDESC")
    if desc is None or _text(desc.find("REPORTNAME")) != "Vouchers":
        raise Refused("only voucher imports are allowed")
    _only(desc, {"REPORTNAME", "STATICVARIABLES"}, "REQUESTDESC")
    variables = desc.find("STATICVARIABLES")
    if variables is not None:
        _only(variables, {"SVCURRENTCOMPANY"}, "STATICVARIABLES")
    request_data = data.find("REQUESTDATA")
    if request_data is None:
        raise Refused("REQUESTDATA missing")
    _only(request_data, {"TALLYMESSAGE"}, "REQUESTDATA")
    vouchers = 0
    for message in request_data.findall("TALLYMESSAGE"):
        _only(message, {"VOUCHER"}, "TALLYMESSAGE")
        for voucher in message.findall("VOUCHER"):
            if voucher.attrib.get("VCHTYPE") != "Sales Order" \
                    or voucher.attrib.get("ACTION") != "Create":
                raise Refused("only creating Sales Order vouchers is allowed")
            if _text(voucher.find("VOUCHERTYPENAME")) != "Sales Order":
                raise Refused("only creating Sales Order vouchers is allowed")
            vouchers += 1
    for elem in root.iter():
        action = elem.attrib.get("ACTION")
        if action is not None and action != "Create":
            raise Refused(f"ACTION '{action}' is not allowed")
    if vouchers == 0:
        raise Refused("no Sales Order voucher")
    return "import: Sales Order"
