"""Bill PDFs for customers: the PDF uploaded for an invoice if there is one, otherwise a
"bill copy" generated from the item and charge lines synced from Tally.

The copy is clearly marked as a copy: it is not the GST tax invoice, which Tally issues. It
shows the distributor's address and GSTIN (set in the console), the customer's GSTIN and
address (from the bill or the Tally ledger) and each item's HSN code when Tally has one. Its
total is Tally's own bill amount, never a sum we computed. Noto Sans fonts, with Devanagari
shaped by HarfBuzz, print Hindi item and customer names correctly.
"""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from pathlib import Path
from typing import Any

from fpdf import FPDF
from fpdf.enums import XPos, YPos
from fpdf.fonts import FontFace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import CatalogItem, Customer
from app.models.order import Invoice
from app.models.tenant import Tenant
from app.services.media_storage import MediaStorage

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
_FONT = "NotoSans"
_DEVANAGARI = "NotoSansDevanagari"


@cache
def _shaping_available() -> bool:
    try:
        import uharfbuzz  # noqa: F401
    except ImportError:  # pragma: no cover - installed with the app
        return False
    return True


def _new_pdf() -> FPDF:
    pdf = FPDF(format="A4")
    pdf.add_font(_FONT, "", FONTS_DIR / "NotoSans-Regular.ttf")
    pdf.add_font(_FONT, "B", FONTS_DIR / "NotoSans-Bold.ttf")
    pdf.add_font(_FONT, "I", FONTS_DIR / "NotoSans-Italic.ttf")
    pdf.add_font(_DEVANAGARI, "", FONTS_DIR / "NotoSansDevanagari-Regular.ttf")
    pdf.add_font(_DEVANAGARI, "B", FONTS_DIR / "NotoSansDevanagari-Bold.ttf")
    # Characters Noto Sans lacks (Devanagari) come from the Devanagari font.
    pdf.set_fallback_fonts([_DEVANAGARI], exact_match=False)
    if _shaping_available():
        pdf.set_text_shaping(True)  # conjuncts and vowel signs in the right place
    return pdf


def _money(value: object) -> str:
    try:
        return f"{Decimal(str(value)):,.2f}"
    except (InvalidOperation, ValueError):
        return str(value)


def render_bill_copy(
    *,
    business_name: str,
    customer_name: str,
    bill_number: str,
    bill_date: date,
    total: Decimal,
    details: dict[str, Any],
    business_address: str | None = None,
    business_gstin: str | None = None,
    customer_address: str | None = None,
    customer_gstin: str | None = None,
    hsn_by_item: dict[str, str] | None = None,
    generated_at: datetime | None = None,
) -> bytes:
    hsn_by_item = hsn_by_item or {}
    pdf = _new_pdf()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_title(f"Bill copy {bill_number}")
    pdf.set_author(business_name)
    pdf.add_page()
    width = pdf.epw

    pdf.set_font(_FONT, "B", 16)
    pdf.cell(width * 0.65, 9, business_name)
    pdf.set_font(_FONT, "B", 12)
    pdf.cell(width * 0.35, 9, "BILL COPY", align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(_FONT, "", 9)
    if business_address:
        pdf.multi_cell(width * 0.65, 4.5, business_address, new_x=XPos.LMARGIN,
                       new_y=YPos.NEXT)
    if business_gstin:
        pdf.cell(width, 5, f"GSTIN: {business_gstin}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)

    pdf.set_font(_FONT, "", 10)
    pdf.cell(width / 2, 6, f"Bill No: {bill_number}")
    pdf.cell(width / 2, 6, f"Date: {bill_date:%d %b %Y}", align="R",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(_FONT, "B", 10)
    pdf.cell(width, 6, f"To: {customer_name}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font(_FONT, "", 9)
    if customer_address:
        pdf.multi_cell(width * 0.65, 4.5, customer_address, new_x=XPos.LMARGIN,
                       new_y=YPos.NEXT)
    if customer_gstin:
        pdf.cell(width, 5, f"GSTIN: {customer_gstin}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(4)

    lines = details.get("lines") or []
    line_hsn = [line.get("hsn") or hsn_by_item.get(str(line.get("name", ""))) or ""
                for line in lines]
    with_hsn = any(line_hsn)
    pdf.set_font(_FONT, "", 10)
    with pdf.table(
        col_widths=(42, 10, 14, 17, 17) if with_hsn else (50, 16, 17, 17),
        text_align=(
            ("LEFT", "LEFT", "RIGHT", "RIGHT", "RIGHT") if with_hsn
            else ("LEFT", "RIGHT", "RIGHT", "RIGHT")
        ),
        line_height=6,
        first_row_as_headings=True,
        headings_style=FontFace(emphasis="BOLD", fill_color=(235, 235, 235)),
    ) as table:
        table.row(["Item", "HSN", "Qty", "Rate", "Amount"] if with_hsn
                  else ["Item", "Qty", "Rate", "Amount"])
        for line, hsn in zip(lines, line_hsn, strict=True):
            cells = [str(line.get("name", "")), str(line.get("quantity", "")),
                     str(line.get("rate", "")), _money(line.get("amount", ""))]
            if with_hsn:
                cells.insert(1, hsn)
            table.row(cells)
        for charge in details.get("charges") or []:
            blanks = ["", "", ""] if with_hsn else ["", ""]
            table.row([str(charge.get("name", "")), *blanks, _money(charge.get("amount", ""))])

    pdf.ln(3)
    pdf.set_font(_FONT, "B", 12)
    pdf.cell(width, 8, f"Total: \u20b9 {_money(total)}", align="R",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(8)

    when = (generated_at or datetime.now(UTC)).strftime("%d %b %Y")
    pdf.set_font(_FONT, "I", 8)
    pdf.multi_cell(
        width, 4.5,
        f"This is a copy of bill {bill_number} for your reference, prepared on {when} from "
        "our accounts. It is not a tax invoice: the original GST tax invoice is issued from "
        "Tally. Taxes and charges are shown as booked in Tally.",
    )
    return bytes(pdf.output())


async def invoice_pdf_bytes(
    db: AsyncSession, invoice: Invoice, storage: MediaStorage
) -> bytes | None:
    """The uploaded PDF if there is one, else a generated bill copy, else None (an invoice
    synced before item lines were sent)."""
    if invoice.pdf_object_key:
        return await storage.get_bytes(invoice.pdf_object_key)
    if not invoice.details:
        return None
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == invoice.tenant_id))
    ).scalar_one()
    customer = (
        await db.execute(select(Customer).where(Customer.id == invoice.customer_id))
    ).scalar_one()
    names = {str(line.get("name", "")) for line in invoice.details.get("lines") or []}
    hsn_rows = (await db.execute(
        select(CatalogItem.tally_item_name, CatalogItem.hsn_code).where(
            CatalogItem.tenant_id == invoice.tenant_id,
            CatalogItem.tally_item_name.in_(names),
            CatalogItem.hsn_code.is_not(None),
        )
    )).all() if names else []
    return render_bill_copy(
        business_name=tenant.name,
        business_address=tenant.business_address,
        business_gstin=tenant.business_gstin,
        customer_name=customer.tally_ledger_name or customer.name,
        customer_address=customer.address,
        # The GSTIN on the bill itself if Tally sent it, else the ledger's current one.
        customer_gstin=invoice.details.get("party_gstin") or customer.gstin,
        hsn_by_item={name: hsn for name, hsn in hsn_rows},
        bill_number=invoice.tally_voucher_no,
        bill_date=invoice.invoice_date,
        total=Decimal(invoice.amount),
        details=invoice.details,
    )
