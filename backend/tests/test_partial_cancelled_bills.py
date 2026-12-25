"""Credit exposure with partial bills (an order counts for what is still unbilled) and bills
cancelled or deleted in Tally (their orders count again)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.audit import AuditLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import ErpSyncStatus, Invoice, Order, OrderItem, OrderStatus
from app.models.tenant import Tenant, User, UserRole
from app.services.order_engine import billed_quantity, calculate_effective_exposure
from tests.test_sync_api import _seed_agent

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
SNAPSHOT = NOW - timedelta(hours=1)  # the customer's ledger balance was read then
GHEE, OIL = "Desi Ghee 1L", "Mustard Oil 15L Tin"


@pytest.mark.parametrize(("text", "qty"), [
    ("2 TIN", Decimal("2")), (" 1,200.500 Kg", Decimal("1200.500")), ("4", Decimal("4")),
    ("", None), ("TIN", None), (None, None),
])
def test_billed_quantity_reads_tallys_quantity_text(text: str | None, qty: Decimal | None) -> None:
    assert billed_quantity(text) == qty


async def _setup(db: AsyncSession, slug: str) -> tuple[Tenant, Customer, CatalogItem]:
    tenant = Tenant(name="Bills", slug=slug)
    db.add(tenant)
    await db.flush()
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919811000050", name="Sharma Kirana",
        tally_ledger_name="Sharma Kirana", credit_limit=Decimal("100000"),
        ledger_balance=Decimal("1000"), last_synced_at=SNAPSHOT,
    )
    item = CatalogItem(tenant_id=tenant.id, sku="ANY", tally_item_name="Any", unit="PCS",
                       base_price=Decimal("1"))
    db.add_all([customer, item])
    await db.flush()
    return tenant, customer, item


async def _order(
    db: AsyncSession, tenant: Tenant, customer: Customer, item: CatalogItem, ref: str,
    *lines: tuple[str, str, str], age_hours: int = 5,
) -> Order:
    """lines: (Tally item name, quantity, rate)."""
    total = sum(Decimal(q) * Decimal(r) for _, q, r in lines)
    order = Order(
        tenant_id=tenant.id, order_reference=ref, customer_id=customer.id,
        status=OrderStatus.SYNCED_TO_TALLY.value, subtotal=total, tax_amount=Decimal(0),
        total_amount=total, erp_sync_status=ErpSyncStatus.SYNCED.value,
        created_at=NOW - timedelta(hours=age_hours),
    )
    db.add(order)
    await db.flush()
    db.add_all([
        OrderItem(tenant_id=tenant.id, order_id=order.id, catalog_item_id=item.id,
                  item_name_snapshot=name, quantity=Decimal(q), unit="TIN",
                  unit_price=Decimal(r), line_total=Decimal(q) * Decimal(r))
        for name, q, r in lines
    ])
    await db.flush()
    return order


def _bill(
    tenant: Tenant, customer: Customer, no: str, refs: list[str],
    *lines: tuple[str, str, str | None], synced: datetime = NOW - timedelta(hours=2),
    cancelled: bool = False,
) -> Invoice:
    """lines: (item name, Tally quantity text, the line's own order reference or None)."""
    return Invoice(
        tenant_id=tenant.id, customer_id=customer.id, tally_voucher_no=no,
        invoice_date=NOW.date(), amount=Decimal("1"), created_at=synced,
        cancelled_at=NOW if cancelled else None,
        details={
            "lines": [{"name": n, "quantity": q, "rate": "", "amount": "1",
                       "order_reference": ref} for n, q, ref in lines],
            "charges": [], "order_references": refs,
        },
    )


async def _exposure(db: AsyncSession, tenant: Tenant, customer: Customer) -> Decimal:
    return await calculate_effective_exposure(db, tenant_id=tenant.id, customer=customer, now=NOW)


async def test_a_partial_bill_leaves_the_unbilled_part_counting(db_session: AsyncSession) -> None:
    tenant, cust, item = await _setup(db_session, "bill-partial")
    await _order(db_session, tenant, cust, item, "ORD-P",
                 (GHEE, "10", "600"), (OIL, "2", "900"))  # 7800
    assert await _exposure(db_session, tenant, cust) == Decimal("8800.00")

    # 4 of 10 ghee billed: 6 x 600 + 2 x 900 still to come.
    db_session.add(_bill(tenant, cust, "INV-1", ["ORD-P"], (GHEE, "4 TIN", "ORD-P")))
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("1000") + Decimal("5400.00")

    # The rest, billed at a different rate: quantities decide, so nothing is left.
    db_session.add(_bill(tenant, cust, "INV-2", ["ORD-P"],
                         (GHEE.upper(), "6 TIN", None), (OIL, "2 TIN", None)))
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("1000.00")


async def test_a_bill_counts_only_once_the_ledger_snapshot_includes_it(
    db_session: AsyncSession,
) -> None:
    tenant, cust, item = await _setup(db_session, "bill-later")
    await _order(db_session, tenant, cust, item, "ORD-L", (GHEE, "5", "100"))
    db_session.add(_bill(tenant, cust, "INV-L", ["ORD-L"], (GHEE, "5", None),
                         synced=SNAPSHOT + timedelta(minutes=5)))
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("1500.00")


async def test_one_bill_for_two_orders_fills_the_oldest_first(db_session: AsyncSession) -> None:
    tenant, cust, item = await _setup(db_session, "bill-two")
    await _order(db_session, tenant, cust, item, "ORD-OLD", (GHEE, "5", "100"), age_hours=9)
    await _order(db_session, tenant, cust, item, "ORD-NEW", (GHEE, "5", "100"), age_hours=4)
    db_session.add(_bill(tenant, cust, "INV-B", ["ORD-NEW", "ORD-OLD"], (GHEE, "7 TIN", None)))
    await db_session.flush()
    # ORD-OLD fully billed, ORD-NEW 2 of 5: 3 x 100 left.
    assert await _exposure(db_session, tenant, cust) == Decimal("1300.00")


async def test_unreadable_lines_and_cancelled_bills_leave_the_order_counting(
    db_session: AsyncSession,
) -> None:
    tenant, cust, item = await _setup(db_session, "bill-unsure")
    await _order(db_session, tenant, cust, item, "ORD-U", (GHEE, "5", "100"))
    db_session.add_all([
        _bill(tenant, cust, "INV-NOQTY", ["ORD-U"], (GHEE, "", None)),
        _bill(tenant, cust, "INV-OTHER", ["ORD-U"], ("Some Other Item", "5", None)),
        _bill(tenant, cust, "INV-CANC", ["ORD-U"], (GHEE, "5", None), cancelled=True),
    ])
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("1500.00")


# ------------------------------------------------------- cancelled or deleted in Tally


def _payload(no: str, guid: str, ref: str, qty: str, day: str = "2026-12-24") -> dict[str, Any]:
    return {
        "tally_voucher_no": no, "tally_voucher_guid": guid, "invoice_date": day,
        "amount": "600.00", "tally_ledger_name": "Sharma Kirana", "order_references": [ref],
        "lines": [{"name": GHEE, "quantity": qty, "rate": "100/TIN", "amount": "500",
                   "order_reference": ref}],
    }


async def test_a_bill_missing_from_tallys_window_is_cancelled_and_its_order_counts_again(
    client: AsyncClient, db_session: AsyncSession,
) -> None:
    tenant, _, token = await _seed_agent(db_session, "bill-cancel")
    headers = {"X-Sync-Agent-Token": token}
    cust = Customer(tenant_id=tenant.id, whatsapp_phone="919811000060", name="Sharma Kirana",
                    tally_ledger_name="Sharma Kirana", credit_limit=Decimal("100000"),
                    ledger_balance=Decimal("0"))
    item = CatalogItem(tenant_id=tenant.id, sku="G", tally_item_name=GHEE, unit="TIN",
                       base_price=Decimal("100"))
    db_session.add_all([cust, item])
    await db_session.commit()
    await _order(db_session, tenant, cust, item, "ORD-C", (GHEE, "5", "100"), age_hours=1)
    await db_session.commit()

    async def exposure() -> Decimal:
        cust.last_synced_at = datetime.now(UTC) + timedelta(seconds=1)  # ledger read after
        return await calculate_effective_exposure(db_session, tenant_id=tenant.id, customer=cust)

    await client.post("/api/v1/sync/inbound/invoices", headers=headers, json={"invoices": [
        _payload("INV-9", "guid-9", "ORD-C", "5 TIN"),
        _payload("INV-OLD", "guid-old", "ORD-C", "0 TIN", day="2026-11-01"),  # outside window
    ]})
    assert await exposure() == Decimal("0.00")

    # INV-9 was cancelled in Tally: the window's list no longer has it.
    window = {"from_date": "2026-12-18", "to_date": "2026-12-25"}
    resp = await client.post("/api/v1/sync/inbound/invoices/complete", headers=headers,
                             json={**window, "vouchers": []})
    assert resp.status_code == 200 and resp.json()["processed"] == 1
    assert await exposure() == Decimal("500.00")
    rows = {i.tally_voucher_no: i.cancelled_at for i in (await db_session.execute(
        select(Invoice).execution_options(populate_existing=True))).scalars()}
    assert rows["INV-9"] is not None and rows["INV-OLD"] is None  # outside: untouched
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "invoices.cancelled_in_tally")
    )).scalar_one()
    assert audit.after_state["vouchers"] == ["INV-9"]

    # Staff and customers no longer see it.
    admin = User(tenant_id=tenant.id, email="a@bills.in", phone="+919700000009",
                 full_name="Admin", password_hash="x", role=UserRole.ADMIN.value)
    db_session.add(admin)
    await db_session.commit()
    jwt = create_access_token(user_id=admin.id, tenant_id=tenant.id, role=admin.role)
    listed = await client.get("/api/v1/invoices",
                              headers={"Authorization": f"Bearer {jwt}"})
    assert [i["tally_voucher_no"] for i in listed.json()] == ["INV-OLD"]

    # Restored in Tally: the next sync brings it back.
    await client.post("/api/v1/sync/inbound/invoices", headers=headers,
                      json={"invoices": [_payload("INV-9", "guid-9", "ORD-C", "5 TIN")]})
    assert await exposure() == Decimal("0.00")
    again = await client.post("/api/v1/sync/inbound/invoices/complete", headers=headers,
                              json={**window, "vouchers": [{"tally_voucher_no": "INV-9",
                                                            "tally_voucher_guid": "guid-9"}]})
    assert again.json()["processed"] == 0


async def test_the_window_must_be_valid(client: AsyncClient, db_session: AsyncSession) -> None:
    _, _, token = await _seed_agent(db_session, "bill-window")
    for window in ({"from_date": "2026-12-25", "to_date": "2026-12-01"},
                   {"from_date": "2024-01-01", "to_date": str(date(2026, 12, 25))}):
        resp = await client.post("/api/v1/sync/inbound/invoices/complete",
                                 headers={"X-Sync-Agent-Token": token},
                                 json={**window, "vouchers": []})
        assert resp.status_code == 422
