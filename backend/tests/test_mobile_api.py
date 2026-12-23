from datetime import date
from decimal import Decimal
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.catalog import Customer
from app.models.order import (
    ErpSyncStatus,
    Invoice,
    Order,
    OrderStatus,
    Task,
    TaskStatus,
    TaskType,
)
from app.models.tenant import Tenant, User, UserRole
from app.services.media_storage import LocalMediaStorage, get_media_storage


async def test_mobile_branding_device_tokens_customers_and_invoice_download(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant = Tenant(
        name="Verma Agencies",
        slug="verma-agencies",
        branding_config={"app_name": "Verma Orders", "primary_color": "#0F766E"},
    )
    db_session.add(tenant)
    await db_session.flush()

    rider = User(
        tenant_id=tenant.id,
        email="rider@verma.in",
        phone="+919800111222",
        full_name="Raju Rider",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.DELIVERY_RIDER.value,
    )
    dealer = User(
        tenant_id=tenant.id,
        email="dealer@verma.in",
        phone="+919877776666",
        full_name="Verma Dealer",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.DEALER.value,
    )
    sales_rep = User(
        tenant_id=tenant.id,
        email="sales@verma.in",
        phone="+919800111444",
        full_name="Verma Sales",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.SALES_REP.value,
    )
    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone="919877776666",
        name="Kiran General Store",
        credit_limit=Decimal("30000.00"),
        ledger_balance=Decimal("4500.00"),
    )
    db_session.add_all([rider, dealer, sales_rep, customer])
    await db_session.flush()

    order = Order(
        tenant_id=tenant.id,
        order_reference="ORD-DELIV00001",
        customer_id=customer.id,
        status=OrderStatus.SYNCED_TO_TALLY.value,
        subtotal=Decimal("1500.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("1500.00"),
        erp_sync_status=ErpSyncStatus.SYNCED.value,
        tally_voucher_id="TALLY-SO-100",
    )
    db_session.add(order)
    await db_session.flush()

    delivery_task = Task(
        tenant_id=tenant.id,
        order_id=order.id,
        task_type=TaskType.DELIVERY.value,
        assigned_role=UserRole.DELIVERY_RIDER.value,
        status=TaskStatus.OPEN.value,
    )
    storage = LocalMediaStorage(tmp_path)
    pdf_key = await storage.put_bytes(
        f"{tenant.id}/invoices/INV_01.pdf", b"%PDF-1.4 real invoice", "application/pdf"
    )
    invoice = Invoice(
        tenant_id=tenant.id,
        customer_id=customer.id,
        order_id=order.id,
        tally_voucher_no="INV/01",
        invoice_date=date(2026, 12, 23),
        amount=Decimal("1500.00"),
        pdf_object_key=pdf_key,
    )
    db_session.add_all([delivery_task, invoice])
    await db_session.commit()

    # Override media storage for PDF download verification
    client._transport.app.dependency_overrides[get_media_storage] = lambda: storage  # type: ignore[attr-defined]

    # 1. Public white-label branding endpoint
    brand = await client.get("/api/v1/mobile/branding/verma-agencies")
    assert brand.status_code == 200
    assert brand.json()["branding"]["primary_color"] == "#0F766E"

    # 2. Dealer login -> can list & download invoice PDF, but cannot view all customer ledgers (403)
    dealer_login = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "verma-agencies",
            "email": "dealer@verma.in",
            "password": "StrongPass123!",
        },
    )
    dealer_headers = {"Authorization": f"Bearer {dealer_login.json()['access_token']}"}
    assert (await client.get("/api/v1/customers", headers=dealer_headers)).status_code == 403

    invs = await client.get("/api/v1/invoices", headers=dealer_headers)
    assert invs.status_code == 200
    assert len(invs.json()) == 1

    pdf_resp = await client.get(
        f"/api/v1/invoices/{invoice.id}/download", headers=dealer_headers
    )
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert pdf_resp.content == b"%PDF-1.4 real invoice"

    # 3. Sales rep can view customer ledgers & register push token
    rep_login = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "verma-agencies",
            "email": "sales@verma.in",
            "password": "StrongPass123!",
        },
    )
    rep_headers = {"Authorization": f"Bearer {rep_login.json()['access_token']}"}
    custs = await client.get("/api/v1/customers", headers=rep_headers)
    assert custs.status_code == 200
    assert custs.json()[0]["name"] == "Kiran General Store"

    tok_reg = await client.post(
        "/api/v1/mobile/device-tokens",
        headers=rep_headers,
        json={"fcm_token": "ExponentPushToken[test_token_12345]"},
    )
    assert tok_reg.status_code == 204

    # 4. Delivery rider completes delivery task -> order status advances to delivered
    rider_login = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "verma-agencies",
            "email": "rider@verma.in",
            "password": "StrongPass123!",
        },
    )
    rider_headers = {"Authorization": f"Bearer {rider_login.json()['access_token']}"}
    done = await client.patch(
        f"/api/v1/tasks/{delivery_task.id}/status",
        headers=rider_headers,
        json={
            "status": "completed",
            "order_status": "delivered",
            "proof_of_delivery_url": "https://storage.example.com/pod/1.jpg",
        },
    )
    assert done.status_code == 200
    assert done.json()["status"] == TaskStatus.COMPLETED.value

    updated_order = (
        await db_session.execute(select(Order).where(Order.id == order.id))
    ).scalar_one()
    assert updated_order.status == OrderStatus.DELIVERED.value
