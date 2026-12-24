"""Outstanding balance and bill requests over WhatsApp (typed, spoken or from the menu)."""

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.catalog import Customer
from app.models.order import Invoice
from app.schemas.ai import AIExtractionResult, CustomerIntent
from app.services.ai_orchestrator import MENU_BALANCE, MENU_BILLS
from app.services.bot_text import t
from app.services.media_storage import LocalMediaStorage
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import CONFIRM, PLACE_GHEE
from tests.test_interactive_replies import _tap
from tests.test_workflow_regressions import _say, _seed

BALANCE_Q = AIExtractionResult(intent=CustomerIntent.BALANCE_INQUIRY, confidence=0.9)


def _bills_q(number: str | None = None) -> AIExtractionResult:
    return AIExtractionResult(
        intent=CustomerIntent.INVOICE_REQUEST, confidence=0.9, query_text=number
    )


async def _set_customer(db: AsyncSession, customer: Customer, **values: object) -> None:
    await db.execute(update(Customer).where(Customer.id == customer.id).values(**values))
    await db.commit()


# ------------------------------------------------------------ balance


async def test_balance_shows_tally_outstanding_unbilled_orders_and_when(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "bal")
    tenant, cust = s["tenant"], s["customer"]
    await _set_customer(db_session, cust, ledger_balance=Decimal("5000.00"),
                        last_synced_at=datetime(2026, 12, 24, 4, 30, tzinfo=UTC))
    await _say(db_session, tenant, cust.whatsapp_phone, PLACE_GHEE, tmp_path)
    await _say(db_session, tenant, cust.whatsapp_phone, CONFIRM, tmp_path)  # Rs.1200, unbilled

    out = await _say(db_session, tenant, cust.whatsapp_phone, BALANCE_Q, tmp_path,
                     text="kitna baaki hai")
    lines = out.reply_text.splitlines()
    assert lines[0] == t("balance_due", "en", amount="5000.00")
    assert lines[1] == t("balance_unbilled", "en", amount="1200.00")
    assert "24 Dec 2026, 10:00 AM" in lines[2]  # 04:30 UTC is 10:00 IST
    assert not out.escalated


async def test_no_dues_and_never_synced(db_session: AsyncSession, tmp_path: Path) -> None:
    s = await _seed(db_session, "bal-zero")
    tenant, cust = s["tenant"], s["customer"]

    none = await _tap(db_session, tenant, cust.whatsapp_phone, MENU_BALANCE, tmp_path)
    assert none.reply_text.splitlines()[0] == t("balance_none", "en")

    await _set_customer(db_session, cust, last_synced_at=None)
    unknown = await _tap(db_session, tenant, cust.whatsapp_phone, MENU_BALANCE, tmp_path)
    assert unknown.reply_text == t("balance_unavailable", "en") and unknown.escalated


async def test_balance_in_hinglish(db_session: AsyncSession, tmp_path: Path) -> None:
    s = await _seed(db_session, "bal-hi")
    cust = s["customer"]
    await _set_customer(db_session, cust, ledger_balance=Decimal("750.00"),
                        reply_language="hi", reply_language_source="customer")
    out = await _say(db_session, s["tenant"], cust.whatsapp_phone, BALANCE_Q, tmp_path)
    assert out.reply_text.startswith(t("balance_due", "hi", amount="750.00"))


# ------------------------------------------------------------ bills


async def _bills(db: AsyncSession, s: dict, tmp: Path) -> None:
    """Seven bills for the customer (latest with a PDF), one for someone else."""
    storage = LocalMediaStorage(tmp)
    key = await storage.put_bytes(f"{s['tenant'].id}/invoices/s-107.pdf", b"%PDF-107",
                                  "application/pdf")
    old_key = await storage.put_bytes(f"{s['tenant'].id}/invoices/s-101.pdf", b"%PDF-101",
                                      "application/pdf")
    other = Customer(tenant_id=s["tenant"].id, whatsapp_phone="919811100077", name="Other",
                     credit_limit=Decimal("0"), ledger_balance=Decimal("0"))
    db.add(other)
    await db.flush()
    for n in range(1, 8):
        db.add(Invoice(
            tenant_id=s["tenant"].id, customer_id=s["customer"].id,
            tally_voucher_no=f"S/{100 + n}", invoice_date=date(2026, 12, n),
            amount=Decimal(f"{n}000.00"),
            pdf_object_key={7: key, 1: old_key}.get(n),
        ))
    db.add(Invoice(tenant_id=s["tenant"].id, customer_id=other.id, tally_voucher_no="S/999",
                   invoice_date=date(2026, 12, 20), amount=Decimal("9.00")))
    await db.commit()


async def test_bills_list_recent_ones_and_send_the_latest_pdf(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "bills")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone

    empty = await _tap(db_session, tenant, phone, MENU_BILLS, tmp_path)
    assert empty.reply_text == t("bills_none", "en")

    await _bills(db_session, s, tmp_path)
    out = await _tap(db_session, tenant, phone, MENU_BILLS, tmp_path, wa=wa_client)
    lines = out.reply_text.splitlines()
    assert lines[0] == t("bills_header", "en")
    assert [ln.split()[2] for ln in lines[1:6]] == ["S/107", "S/106", "S/105", "S/104", "S/103"]
    assert "S/999" not in out.reply_text  # another customer's bill
    assert lines[-1] == t("bill_pdf_attached", "en", number="S/107")

    assert b"%PDF-107" in meta_api.uploads[-1]
    doc = meta_api.sent[-1]
    assert doc["type"] == "document"
    assert doc["document"] == {"id": "media.1", "filename": "Bill-S-107.pdf",
                               "caption": "Bill S/107"}


async def test_asking_for_a_bill_by_number(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "bills-number")
    tenant, phone = s["tenant"], s["customer"].whatsapp_phone
    await _bills(db_session, s, tmp_path)

    # An older bill, outside the five listed, is added to the list and its PDF sent.
    out = await _say(db_session, tenant, phone, _bills_q("s/101"), tmp_path, wa=wa_client)
    assert "Bill S/101 (01 Dec 2026): Rs.1000.00" in out.reply_text
    assert meta_api.sent[-1]["document"]["filename"] == "Bill-S-101.pdf"

    # A bill without a PDF: listed, no document.
    sent = len(meta_api.sent)
    no_pdf = await _say(db_session, tenant, phone, _bills_q("S/105"), tmp_path, wa=wa_client)
    assert no_pdf.reply_text.endswith(t("bill_pdf_missing", "en"))
    assert len(meta_api.sent) == sent + 1  # just the text

    # Someone else's bill number is "not found", never shown.
    theirs = await _say(db_session, tenant, phone, _bills_q("S/999"), tmp_path)
    assert theirs.reply_text.startswith(t("bill_not_found", "en", number="S/999"))
    assert "Rs.9.00" not in theirs.reply_text and theirs.document is None
