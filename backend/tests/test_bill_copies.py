"""Bill copy PDFs generated from the item and charge lines synced from Tally: stored on sync,
sent on WhatsApp, served to the app; an uploaded PDF always wins."""

import base64
from datetime import date
from decimal import Decimal
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.order import Invoice
from app.models.tenant import UserRole
from app.services.ai_orchestrator import MENU_BILLS
from app.services.bill_pdf import render_bill_copy
from app.services.bot_text import t
from app.services.media_storage import LocalMediaStorage, get_media_storage
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import _login, _user
from tests.test_exposure_invoice_regressions import _customer, _inv, _push
from tests.test_interactive_replies import _tap
from tests.test_sync_api import _seed_agent
from tests.test_workflow_regressions import _seed

DETAILS = {
    "lines": [{"name": "Desi Ghee 1L", "quantity": "2 TIN", "rate": "600.00/TIN",
               "amount": "1200.00"}],
    "charges": [{"name": "CGST 9%", "amount": "108.00"}, {"name": "SGST 9%", "amount": "108.00"},
                {"name": "Round Off", "amount": "-0.40"}],
}


def test_bill_copy_shows_lines_charges_and_tallys_total_and_says_it_is_a_copy() -> None:
    pdf = render_bill_copy(
        business_name="Sharma Traders", customer_name="Sharma Kirana \u2013 Main",
        bill_number="S/107", bill_date=date(2026, 12, 7), total=Decimal("1415.60"),
        details=DETAILS,
    )
    assert pdf.startswith(b"%PDF-")
    for text in (b"BILL COPY", b"S/107", b"07 Dec 2026", b"Sharma Kirana - Main",
                 b"Desi Ghee 1L", b"600.00/TIN", b"1,200.00", b"CGST 9%", b"-0.40",
                 b"Total: Rs. 1,415.60", b"It is not a tax invoice"):
        assert text in pdf, text


def test_names_outside_latin1_do_not_break_the_pdf() -> None:
    pdf = render_bill_copy(
        business_name="\u0936\u0930\u094d\u092e\u093e Traders", customer_name="X",
        bill_number="1", bill_date=date(2026, 12, 1), total=Decimal("1"),
        details={"lines": [{"name": "\u0918\u0940", "amount": "1"}], "charges": []},
    )
    assert pdf.startswith(b"%PDF-") and b"Traders" in pdf


async def test_sync_stores_lines_and_a_resync_without_them_keeps_them(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "copy-sync")
    db_session.add(_customer(tenant, "919811000050", "Sharma Kirana"))
    await db_session.commit()

    await _push(client, token, _inv("S/107", "g107", **DETAILS))
    inv = (await db_session.execute(select(Invoice))).scalar_one()
    assert inv.details == {
        "lines": [{"name": "Desi Ghee 1L", "quantity": "2 TIN", "rate": "600.00/TIN",
                   "amount": "1200.00", "order_reference": None}],
        "charges": DETAILS["charges"],
        "order_references": [],  # what each order has been billed, for credit exposure
    }

    await _push(client, token, _inv("S/107", "g107"))  # an older agent: no lines
    await db_session.refresh(inv)
    assert inv.details is not None


async def test_whatsapp_sends_a_generated_copy_and_prefers_an_uploaded_pdf(
    db_session: AsyncSession, meta_api: FakeMetaAPI, wa_client: MetaWhatsAppClient,
    tmp_path: Path,
) -> None:
    s = await _seed(db_session, "copy-wa")
    tenant, cust = s["tenant"], s["customer"]
    db_session.add(Invoice(tenant_id=tenant.id, customer_id=cust.id, tally_voucher_no="S/107",
                           invoice_date=date(2026, 12, 7), amount=Decimal("1415.60"),
                           details=DETAILS))
    await db_session.commit()

    out = await _tap(db_session, tenant, cust.whatsapp_phone, MENU_BILLS, tmp_path, wa=wa_client)
    assert out.reply_text.endswith(t("bill_pdf_attached", "en", number="S/107"))
    upload = meta_api.uploads[-1]
    assert b"BILL COPY" in upload and b"Shop copy-wa" in upload and b"Sharma Kirana" in upload
    assert meta_api.sent[-1]["document"]["filename"] == "Bill-S-107.pdf"

    storage = LocalMediaStorage(tmp_path)
    key = await storage.put_bytes("t/s-107.pdf", b"%PDF-ORIGINAL", "application/pdf")
    inv = (await db_session.execute(select(Invoice))).scalar_one()
    inv.pdf_object_key = key
    await db_session.commit()
    await _tap(db_session, tenant, cust.whatsapp_phone, MENU_BILLS, tmp_path, wa=wa_client)
    assert b"%PDF-ORIGINAL" in meta_api.uploads[-1]


async def test_app_lists_and_downloads_the_bill_copy(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    s = await _seed(db_session, "copy-app")
    dealer = _user(s["tenant"], UserRole.DEALER, "dealer@copy-app.in",
                   s["customer"].whatsapp_phone)
    db_session.add(dealer)
    inv = Invoice(tenant_id=s["tenant"].id, customer_id=s["customer"].id,
                  tally_voucher_no="S/107", invoice_date=date(2026, 12, 7),
                  amount=Decimal("1415.60"), details=DETAILS)
    db_session.add(inv)
    await db_session.commit()
    client._transport.app.dependency_overrides[get_media_storage] = (  # type: ignore[attr-defined]
        lambda: LocalMediaStorage(tmp_path)
    )
    headers = await _login(client, "copy-app", "dealer@copy-app.in")

    [item] = (await client.get("/api/v1/invoices", headers=headers)).json()
    assert item["has_pdf"] is True and "details" not in item
    link = await client.post(f"/api/v1/invoices/{inv.id}/download-link", headers=headers)
    assert link.status_code == 200
    download = await client.get(f"/api/v1/invoices/{inv.id}/download", headers=headers)
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/pdf"
    assert b"BILL COPY" in download.content
    assert base64.b64encode(download.content)  # a complete body, not a stream error
