"""Credit exposure counts each live order until Tally's ledger includes it, and Tally sales
invoices sync (without a PDF) and link back to the orders they were made against."""

import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.catalog import Customer
from app.models.order import ErpSyncStatus, Invoice, Order, OrderStatus
from app.models.tenant import Tenant, UserRole
from app.services.media_storage import LocalMediaStorage, get_media_storage
from app.services.order_engine import calculate_effective_exposure
from tests.test_critical_regressions import _login, _user
from tests.test_sync_api import _seed_agent

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _customer(tenant: Tenant, phone: str, ledger: str | None = None, **kw: Any) -> Customer:
    return Customer(
        tenant_id=tenant.id, whatsapp_phone=phone, name=ledger or phone,
        tally_ledger_name=ledger, credit_limit=Decimal("100000"),
        ledger_balance=kw.pop("ledger_balance", Decimal("0")), **kw,
    )


def _order(
    tenant: Tenant,
    customer: Customer,
    ref: str,
    amount: str,
    *,
    status: OrderStatus = OrderStatus.CONFIRMED,
    erp: ErpSyncStatus = ErpSyncStatus.SYNCED,
    age_days: int = 1,
    invoiced_at: datetime | None = None,
) -> Order:
    return Order(
        tenant_id=tenant.id, order_reference=ref, customer_id=customer.id,
        status=status.value, subtotal=Decimal(amount), tax_amount=Decimal("0"),
        total_amount=Decimal(amount), erp_sync_status=erp.value,
        created_at=NOW - timedelta(days=age_days), invoiced_at=invoiced_at,
    )


async def _exposure(db: AsyncSession, tenant: Tenant, customer: Customer) -> Decimal:
    return await calculate_effective_exposure(db, tenant_id=tenant.id, customer=customer, now=NOW)


# ---------------------------------------------------------------- exposure rule


async def test_invoiced_order_stops_counting_only_once_the_ledger_snapshot_includes_it(
    db_session: AsyncSession,
) -> None:
    tenant = Tenant(name="Exp", slug="exp-ledger")
    db_session.add(tenant)
    await db_session.flush()
    cust = _customer(tenant, "919811000001", "Kirana", ledger_balance=Decimal("1000"),
                     last_synced_at=NOW - timedelta(hours=2))
    db_session.add(cust)
    await db_session.flush()
    invoiced_before_snapshot = _order(tenant, cust, "ORD-A", "300")
    invoiced_after_snapshot = _order(tenant, cust, "ORD-B", "200")
    not_invoiced = _order(tenant, cust, "ORD-C", "50")
    db_session.add_all([invoiced_before_snapshot, invoiced_after_snapshot, not_invoiced])
    await db_session.flush()
    # Invoices synced before lines were sent: each takes its whole order out of the count.
    db_session.add_all([
        Invoice(tenant_id=tenant.id, customer_id=cust.id, order_id=order.id,
                tally_voucher_no=f"INV-{order.order_reference}", invoice_date=NOW.date(),
                amount=order.total_amount, created_at=synced)
        for order, synced in ((invoiced_before_snapshot, NOW - timedelta(hours=3)),
                              (invoiced_after_snapshot, NOW - timedelta(hours=1)))
    ])
    await db_session.flush()

    # ORD-A is inside the 1000 balance already; ORD-B's invoice is newer than the balance.
    assert await _exposure(db_session, tenant, cust) == Decimal("1250.00")

    # A customer never synced from Tally has no ledger snapshot: every order counts.
    cust.last_synced_at = None
    assert await _exposure(db_session, tenant, cust) == Decimal("1550.00")


async def test_age_cutoff_applies_only_to_orders_already_in_tally(
    db_session: AsyncSession,
) -> None:
    tenant = Tenant(name="Exp", slug="exp-age", exposure_max_days=10)
    db_session.add(tenant)
    await db_session.flush()
    cust = _customer(tenant, "919811000002", "Old Mart")
    db_session.add(cust)
    await db_session.flush()
    db_session.add_all([
        _order(tenant, cust, "ORD-OLD-SYNCED", "400", age_days=11),
        _order(tenant, cust, "ORD-NEW-SYNCED", "40", age_days=9),
        # Never reached Tally (failed write-back): must count however old it is.
        _order(tenant, cust, "ORD-OLD-FAILED", "4", erp=ErpSyncStatus.FAILED, age_days=60),
        _order(tenant, cust, "ORD-OLD-HELD", "1", status=OrderStatus.PENDING_APPROVAL,
               erp=ErpSyncStatus.NOT_READY, age_days=60),
    ])
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("45.00")


async def test_orders_written_to_tally_still_count(db_session: AsyncSession) -> None:
    tenant = Tenant(name="Exp", slug="exp-synced")
    db_session.add(tenant)
    await db_session.flush()
    cust = _customer(tenant, "919811000003")
    db_session.add(cust)
    await db_session.flush()
    db_session.add_all([
        _order(tenant, cust, "ORD-IN-TALLY", "700", status=OrderStatus.SYNCED_TO_TALLY),
        _order(tenant, cust, "ORD-CANCELLED", "9", status=OrderStatus.CANCELLED),
    ])
    await db_session.flush()
    assert await _exposure(db_session, tenant, cust) == Decimal("700.00")


# ---------------------------------------------------------------- invoice sync


async def _push(client: AsyncClient, token: str, *invoices: dict[str, Any]) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/sync/inbound/invoices",
        headers={"X-Sync-Agent-Token": token},
        json={"invoices": list(invoices)},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _inv(no: str, guid: str | None, ledger: str | None = "Sharma Kirana", **kw: Any) -> dict:
    body = {"tally_voucher_no": no, "invoice_date": "2026-12-20", "amount": "1416.00", **kw}
    if guid:
        body["tally_voucher_guid"] = guid
    if ledger:
        body["tally_ledger_name"] = ledger
    return body


async def _invoices(db: AsyncSession, tenant: Tenant) -> list[Invoice]:
    rows = (
        await db.execute(
            select(Invoice).where(Invoice.tenant_id == tenant.id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    return sorted(rows, key=lambda r: (r.tally_voucher_guid or "", r.tally_voucher_no))


async def test_invoice_without_pdf_links_own_orders_and_takes_them_out_of_exposure(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "inv-link")
    cust = _customer(tenant, "919811000010", "Sharma Kirana", ledger_balance=Decimal("0"))
    other = _customer(tenant, "919811000011", "Other Store")
    db_session.add_all([cust, other])
    await db_session.flush()
    mine = _order(tenant, cust, "ORD-MINE1", "1416", age_days=0)
    theirs = _order(tenant, other, "ORD-THEIRS1", "99", age_days=0)
    db_session.add_all([mine, theirs])
    await db_session.commit()

    result = await _push(
        client, token, _inv("SI/1", "guid-1", order_references=["ORD-MINE1", "ORD-THEIRS1"])
    )
    assert result == {"processed": 1, "failed": 0, "errors": []}

    [row] = await _invoices(db_session, tenant)
    assert (row.customer_id, row.order_id, row.pdf_object_key) == (cust.id, mine.id, None)
    orders = {
        o.order_reference: o
        for o in (
            await db_session.execute(
                select(Order).where(Order.tenant_id == tenant.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    assert orders["ORD-MINE1"].invoiced_at is not None
    assert orders["ORD-THEIRS1"].invoiced_at is None  # another customer's order is untouched

    # Counted until the next ledger snapshot (which will include the invoice)...
    assert await calculate_effective_exposure(
        db_session, tenant_id=tenant.id, customer=cust
    ) == Decimal("1416.00")
    # ...then the balance carries it and the order drops out.
    cust.last_synced_at = datetime.now(UTC)
    cust.ledger_balance = Decimal("1416.00")
    assert await calculate_effective_exposure(
        db_session, tenant_id=tenant.id, customer=cust
    ) == Decimal("1416.00")


async def test_customer_matched_by_ledger_then_phone_and_ambiguous_ledger_fails(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "inv-match")
    by_phone = _customer(tenant, "919811000020", None)
    twin_a = _customer(tenant, "919811000021", "Twin Traders")
    twin_b = _customer(tenant, "919811000022", "Twin Traders")
    by_ledger = _customer(tenant, "919811000023", "Gupta Stores")
    db_session.add_all([by_phone, twin_a, twin_b, by_ledger])
    await db_session.commit()

    result = await _push(
        client, token,
        _inv("SI/P", "g-phone", ledger="Unknown Ledger", customer_whatsapp_phone="+91 98110 00020"),
        _inv("SI/T", "g-twin", ledger="Twin Traders"),
        _inv("SI/X", "g-none", ledger="Nobody"),
        _inv("SI/L", "g-ledger", ledger="Gupta Stores"),
        # The ledger on the voucher wins over a phone that belongs to someone else.
        _inv("SI/B", "g-both", ledger="Gupta Stores", customer_whatsapp_phone="919811000020"),
    )
    assert (result["processed"], result["failed"]) == (3, 2)
    assert any("several customers" in e for e in result["errors"])
    matched = {r.tally_voucher_no: r.customer_id for r in await _invoices(db_session, tenant)}
    assert matched == {"SI/P": by_phone.id, "SI/L": by_ledger.id, "SI/B": by_ledger.id}


async def test_invoice_needs_a_ledger_name_or_phone(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "inv-nokey")
    resp = await client.post(
        "/api/v1/sync/inbound/invoices",
        headers={"X-Sync-Agent-Token": token},
        json={"invoices": [_inv("SI/1", "g", ledger=None)]},
    )
    assert resp.status_code == 422


async def test_same_number_in_two_financial_years_and_resync_keeps_pdf_and_link(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, _, token = await _seed_agent(db_session, "inv-guid")
    cust = _customer(tenant, "919811000030", "Sharma Kirana")
    db_session.add(cust)
    await db_session.flush()
    order = _order(tenant, cust, "ORD-FY1", "10", age_days=0)
    db_session.add(order)
    await db_session.commit()
    storage = LocalMediaStorage(tmp_path)
    client._transport.app.dependency_overrides[get_media_storage] = lambda: storage  # type: ignore[attr-defined]

    pdf = base64.b64encode(b"%PDF-1.4 fy25").decode("ascii")
    await _push(
        client, token,
        _inv("1", "guid-fy25", order_references=["ORD-FY1"], pdf_base64=pdf),
        _inv("1", "guid-fy26", amount="5.00"),
    )
    # The next cycle re-sends the voucher without PDF or order link, with a new amount.
    await _push(client, token, _inv("1", "guid-fy25", amount="12.00"))

    fy25, fy26 = await _invoices(db_session, tenant)
    assert (fy25.tally_voucher_guid, fy26.tally_voucher_guid) == ("guid-fy25", "guid-fy26")
    assert fy25.amount == Decimal("12.00") and fy26.amount == Decimal("5.00")
    assert fy25.order_id == order.id
    assert fy25.pdf_object_key is not None
    assert await storage.get_bytes(fy25.pdf_object_key) == b"%PDF-1.4 fy25"
    assert fy26.pdf_object_key is None and fy26.order_id is None


# ---------------------------------------------------------------- app and admin


async def test_app_reports_missing_pdf_and_download_says_not_available(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant = Tenant(name="NoPdf", slug="nopdf")
    db_session.add(tenant)
    await db_session.flush()
    dealer = _user(tenant, UserRole.DEALER, "dealer@nopdf.in", "+919811000040")
    cust = _customer(tenant, "919811000040", "Dealer Store")
    db_session.add_all([dealer, cust])
    await db_session.flush()
    inv = Invoice(tenant_id=tenant.id, customer_id=cust.id, tally_voucher_no="SI/9",
                  tally_voucher_guid="g9", invoice_date=NOW.date(), amount=Decimal("1"))
    db_session.add(inv)
    await db_session.commit()
    headers = await _login(client, "nopdf", "dealer@nopdf.in")

    listed = await client.get("/api/v1/invoices", headers=headers)
    assert listed.status_code == 200
    [item] = listed.json()
    assert item["has_pdf"] is False
    assert "pdf_object_key" not in item  # the storage key is not exposed

    link = await client.post(f"/api/v1/invoices/{inv.id}/download-link", headers=headers)
    assert link.status_code == 404
    assert "PDF" in link.json()["detail"]
    download = await client.get(f"/api/v1/invoices/{inv.id}/download", headers=headers)
    assert download.status_code == 404
    assert "PDF" in download.json()["detail"]


async def test_admin_sets_exposure_window_with_audit_and_bounds(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant = Tenant(name="Credit", slug="credit-set")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(_user(tenant, UserRole.ADMIN, "admin@credit.in", "+919811000050"))
    db_session.add(_user(tenant, UserRole.SALES_REP, "rep@credit.in", "+919811000051"))
    await db_session.commit()
    admin = await _login(client, "credit-set", "admin@credit.in")
    rep = await _login(client, "credit-set", "rep@credit.in")

    got = await client.get("/api/v1/admin/credit-settings", headers=admin)
    assert got.json() == {"exposure_max_days": 30}
    for bad in (0, 366):
        resp = await client.put(
            "/api/v1/admin/credit-settings", headers=admin, json={"exposure_max_days": bad}
        )
        assert resp.status_code == 422
    forbidden = await client.put(
        "/api/v1/admin/credit-settings", headers=rep, json={"exposure_max_days": 5}
    )
    assert forbidden.status_code == 403

    ok = await client.put(
        "/api/v1/admin/credit-settings", headers=admin, json={"exposure_max_days": 45}
    )
    assert ok.status_code == 200
    stored = (
        await db_session.execute(
            select(Tenant.exposure_max_days).where(Tenant.id == tenant.id)
        )
    ).scalar_one()
    assert stored == 45
    audit = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "tenant.credit_settings_updated")
        )
    ).scalar_one()
    assert audit.before_state == {"exposure_max_days": 30}
    assert audit.after_state == {"exposure_max_days": 45}
