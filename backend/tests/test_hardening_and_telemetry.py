from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import generate_device_token, hash_password
from app.models.catalog import Customer
from app.models.order import ErpSyncStatus, Invoice, Order, OrderStatus, WebhookEvent
from app.models.tenant import SyncAgent, Tenant, User, UserRole
from app.services.media_storage import LocalMediaStorage, get_media_storage


async def test_admin_health_summary_reports_stale_agents_and_failures(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant = Tenant(name="Ops Tenant", slug="ops-tenant")
    db_session.add(tenant)
    await db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        email="admin@ops.in",
        phone="+919800001001",
        full_name="Ops Admin",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.ADMIN.value,
    )
    rep = User(
        tenant_id=tenant.id,
        email="rep@ops.in",
        phone="+919800001002",
        full_name="Ops Rep",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.SALES_REP.value,
    )
    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone="919800001003",
        name="Ops Customer",
    )
    _, hash_fresh = generate_device_token()
    _, hash_stale = generate_device_token()
    fresh_agent = SyncAgent(
        tenant_id=tenant.id,
        device_name="Fresh-PC",
        token_hash=hash_fresh,
        last_heartbeat_at=datetime.now(UTC) - timedelta(minutes=2),
    )
    stale_agent = SyncAgent(
        tenant_id=tenant.id,
        device_name="Stale-PC",
        token_hash=hash_stale,
        last_heartbeat_at=datetime.now(UTC) - timedelta(minutes=30),
    )
    db_session.add_all([admin, rep, customer, fresh_agent, stale_agent])
    await db_session.flush()

    db_session.add_all(
        [
            WebhookEvent(
                tenant_id=tenant.id,
                meta_message_id="wamid.FAIL1",
                payload_hash="h",
                signature_valid=True,
                processing_status="ai_failed",
            ),
            Order(
                tenant_id=tenant.id,
                order_reference="ORD-OPS-PA1",
                customer_id=customer.id,
                status=OrderStatus.PENDING_APPROVAL.value,
                subtotal=Decimal("500.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("500.00"),
                erp_sync_status=ErpSyncStatus.NOT_READY.value,
            ),
            Order(
                tenant_id=tenant.id,
                order_reference="ORD-OPS-FAIL1",
                customer_id=customer.id,
                status=OrderStatus.CONFIRMED.value,
                subtotal=Decimal("800.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("800.00"),
                erp_sync_status=ErpSyncStatus.FAILED.value,
            ),
        ]
    )
    await db_session.commit()

    # Non-admin rejected
    rep_tok = (
        await client.post(
            "/api/v1/auth/login",
            json={"tenant_slug": "ops-tenant", "email": "rep@ops.in", "password": "StrongPass123!"},
        )
    ).json()["access_token"]
    assert (
        await client.get(
            "/api/v1/admin/health-summary", headers={"Authorization": f"Bearer {rep_tok}"}
        )
    ).status_code == 403

    # Admin receives accurate telemetry
    admin_tok = (
        await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "ops-tenant",
                "email": "admin@ops.in",
                "password": "StrongPass123!",
            },
        )
    ).json()["access_token"]
    resp = await client.get(
        "/api/v1/admin/health-summary", headers={"Authorization": f"Bearer {admin_tok}"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["stale_sync_agents"]) == 1
    assert body["stale_sync_agents"][0]["device_name"] == "Stale-PC"
    assert body["webhook_failures_24h"] == 1
    assert body["pending_approval_orders"] == 1
    assert body["failed_erp_writebacks"] == 1


async def test_dealer_cannot_access_another_dealers_invoices_within_same_tenant(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant = Tenant(name="Dealer Iso Tenant", slug="dealer-iso")
    db_session.add(tenant)
    await db_session.flush()

    dealer_a = User(
        tenant_id=tenant.id,
        email="dealera@iso.in",
        phone="+919811111111",
        full_name="Dealer A",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.DEALER.value,
    )
    cust_a = Customer(tenant_id=tenant.id, whatsapp_phone="919811111111", name="Dealer A Store")
    cust_b = Customer(tenant_id=tenant.id, whatsapp_phone="919822222222", name="Dealer B Store")
    db_session.add_all([dealer_a, cust_a, cust_b])
    await db_session.flush()

    storage = LocalMediaStorage(tmp_path)
    key_a = await storage.put_bytes("a.pdf", b"%PDF-A", "application/pdf")
    key_b = await storage.put_bytes("b.pdf", b"%PDF-B", "application/pdf")
    inv_a = Invoice(
        tenant_id=tenant.id,
        customer_id=cust_a.id,
        tally_voucher_no="INV-A",
        invoice_date=date(2026, 12, 23),
        amount=Decimal("100.00"),
        pdf_object_key=key_a,
    )
    inv_b = Invoice(
        tenant_id=tenant.id,
        customer_id=cust_b.id,
        tally_voucher_no="INV-B",
        invoice_date=date(2026, 12, 23),
        amount=Decimal("200.00"),
        pdf_object_key=key_b,
    )
    db_session.add_all([inv_a, inv_b])
    await db_session.commit()

    client._transport.app.dependency_overrides[get_media_storage] = lambda: storage  # type: ignore[attr-defined]

    tok_a = (
        await client.post(
            "/api/v1/auth/login",
            json={
                "tenant_slug": "dealer-iso",
                "email": "dealera@iso.in",
                "password": "StrongPass123!",
            },
        )
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok_a}"}

    listed = await client.get("/api/v1/invoices", headers=headers)
    assert listed.status_code == 200
    assert [i["tally_voucher_no"] for i in listed.json()] == ["INV-A"]

    # Probing Dealer B's invoice UUID returns 404
    probe = await client.get(f"/api/v1/invoices/{inv_b.id}/download", headers=headers)
    assert probe.status_code == 404


def test_sliding_window_rate_limiter_blocks_after_threshold() -> None:
    limiter = SlidingWindowRateLimiter()
    assert limiter.allow("k1", max_requests=2, window_seconds=60.0) is True
    assert limiter.allow("k1", max_requests=2, window_seconds=60.0) is True
    assert limiter.allow("k1", max_requests=2, window_seconds=60.0) is False
    assert limiter.allow("k2", max_requests=2, window_seconds=60.0) is True
