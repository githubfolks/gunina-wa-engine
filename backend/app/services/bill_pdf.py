"""Bill PDFs for customers: the PDF uploaded for an invoice if there is one, otherwise a
"bill copy" generated from the item and charge lines synced from Tally.

The copy is clearly marked as a copy: it is not the GST tax invoice (which Tally issues and
which carries details we don't sync, such as GSTINs and HSN codes). Its total is Tally's own
bill amount, never a sum we computed.
"""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from fpdf import FPDF
from fpdf.enums import XPos, YPos
from fpdf.fonts import FontFace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Customer
from app.models.order import Invoice
from app.models.tenant import Tenant
from app.services.media_storage import MediaStorage

# The built-in PDF fonts cover Latin-1 only; common symbols are spelled out, anything else
# (e.g. Devanagari item names) is replaced rather than breaking the PDF.
_REPLACEMENTS = {"\u20b9": "Rs.", "\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'",
                 "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u00a0": " "}


def _latin1(text: object) -> str:
    s = "".join(_REPLACEMENTS.get(ch, ch) for ch in str(text))
    return s.encode("latin-1", "replace").decode("latin-1")


def _money(value: object) -> str:
    try:
        return f"{Decimal(str(value)):,.2f}"
    except (InvalidOperation, ValueError):
        return _latin1(value)


def render_bill_copy(
    *,
    business_name: str,
    customer_name: str,
    bill_number: str,
    bill_date: date,
    total: Decimal,
    details: dict[str, Any],
    generated_at: datetime | None = None,
) -> bytes:
    pdf = FPDF(format="A4")
    pdf.set_compression(False)  # a few KB larger, and the text stays searchable
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_title(_latin1(f"Bill copy {bill_number}"))
    pdf.set_author(_latin1(business_name))
    pdf.add_page()
    width = pdf.epw

    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(width * 0.65, 9, _latin1(business_name))
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(width * 0.35, 9, "BILL COPY", align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)

    pdf.set_font("Helvetica", "", 10)
    pdf.cell(width / 2, 6, _latin1(f"Bill No: {bill_number}"))
    pdf.cell(width / 2, 6, f"Date: {bill_date:%d %b %Y}", align="R",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.cell(width, 6, _latin1(f"To: {customer_name}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(4)

    pdf.set_font("Helvetica", "", 10)
    with pdf.table(
        col_widths=(50, 16, 17, 17),
        text_align=("LEFT", "RIGHT", "RIGHT", "RIGHT"),
        line_height=6,
        first_row_as_headings=True,
        headings_style=FontFace(emphasis="BOLD", fill_color=(235, 235, 235)),
    ) as table:
        table.row(["Item", "Qty", "Rate", "Amount"])
        for line in details.get("lines") or []:
            table.row([
                _latin1(line.get("name", "")),
                _latin1(line.get("quantity", "")),
                _latin1(line.get("rate", "")),
                _money(line.get("amount", "")),
            ])
        for charge in details.get("charges") or []:
            table.row([_latin1(charge.get("name", "")), "", "", _money(charge.get("amount", ""))])

    pdf.ln(3)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(width, 8, f"Total: Rs. {_money(total)}", align="R",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(8)

    when = (generated_at or datetime.now(UTC)).strftime("%d %b %Y")
    pdf.set_font("Helvetica", "I", 8)
    pdf.multi_cell(
        width, 4.5,
        _latin1(
            f"This is a copy of bill {bill_number} for your reference, prepared on {when} from "
            "our accounts. It is not a tax invoice: the original GST tax "
            "invoice is issued from Tally. Taxes and charges are shown as booked in Tally."
        ),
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
    business = (
        await db.execute(select(Tenant.name).where(Tenant.id == invoice.tenant_id))
    ).scalar_one()
    customer = (
        await db.execute(select(Customer).where(Customer.id == invoice.customer_id))
    ).scalar_one()
    return render_bill_copy(
        business_name=business,
        customer_name=customer.tally_ledger_name or customer.name,
        bill_number=invoice.tally_voucher_no,
        bill_date=invoice.invoice_date,
        total=Decimal(invoice.amount),
        details=invoice.details,
    )
