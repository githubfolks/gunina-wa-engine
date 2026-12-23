import base64
from datetime import UTC, datetime
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_device_token
from app.models.catalog import CatalogItem, Customer
from app.models.order import ErpSyncStatus, Invoice, Order, OrderItem, OrderStatus
from app.models.tenant import SyncAgent, Tenant


async def _seed_agent(db: AsyncSession, slug: str) -> tuple[Tenant, SyncAgent, str]:
    tenant = Tenant(name=f"Tenant {slug}", slug=slug)
    db.add(tenant)
    await db.flush()

    raw_token, token_hash = generate_device_token()
    agent = SyncAgent(
        tenant_id=tenant.id,
        device_name=f"{slug}-tally-pc",
        token_hash=token_hash,
        is_revoked=False,
    )
    db.add(agent)
    await db.commit()
    return tenant, agent, raw_token


async def test_inbound_catalog_customers_and_invoices_sync(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "sync-alpha")
    headers = {"X-Sync-Agent-Token": token}

    # 1. Inbound catalog upsert
    cat_resp = await client.post(
        "/api/v1/sync/inbound/catalog",
        headers=headers,
        json={
            "items": [
                {
                    "sku": "RICE-25KG",
                    "tally_item_guid": "guid-rice-1",
                    "tally_item_name": "Basmati Rice 25kg",
                    "unit": "BAG",
                    "base_price": "2400.00",
                    "stock_qty": "40",
                }
            ]
        },
    )
    assert cat_resp.status_code == 200
    assert cat_resp.json()["processed"] == 1

    # Re-sync updated price & stock (idempotent upsert)
    cat_upd = await client.post(
        "/api/v1/sync/inbound/catalog",
        headers=headers,
        json={
            "items": [
                {
                    "sku": "RICE-25KG",
                    "tally_item_guid": "guid-rice-1",
                    "tally_item_name": "Basmati Rice 25kg",
                    "unit": "BAG",
                    "base_price": "2450.00",
                    "stock_qty": "35",
                }
            ]
        },
    )
    assert cat_upd.status_code == 200
    item = (
        await db_session.execute(
            select(CatalogItem).where(
                CatalogItem.tenant_id == tenant.id, CatalogItem.sku == "RICE-25KG"
            )
        )
    ).scalar_one()
    assert item.base_price == Decimal("2450.00")
    assert item.stock_qty == Decimal("35.000")

    # 2. Inbound customers upsert
    cust_resp = await client.post(
        "/api/v1/sync/inbound/customers",
        headers=headers,
        json={
            "customers": [
                {
                    "whatsapp_phone": "919800007777",
                    "name": "Patel Kirana",
                    "tally_ledger_guid": "led-guid-1",
                    "tally_ledger_name": "Patel Kirana Store",
                    "credit_limit": "50000.00",
                    "ledger_balance": "12000.00",
                }
            ]
        },
    )
    assert cust_resp.status_code == 200
    assert cust_resp.json()["processed"] == 1

    # 3. Inbound invoice PDF sync
    pdf_b64 = base64.b64encode(b"%PDF-1.4 fake invoice bytes").decode("ascii")
    inv_resp = await client.post(
        "/api/v1/sync/inbound/invoices",
        headers=headers,
        json={
            "invoices": [
                {
                    "customer_whatsapp_phone": "919800007777",
                    "tally_voucher_no": "INV/26-27/001",
                    "invoice_date": "2026-12-23",
                    "amount": "2450.00",
                    "pdf_base64": pdf_b64,
                }
            ]
        },
    )
    assert inv_resp.status_code == 200
    assert inv_resp.json()["processed"] == 1
    inv = (
        await db_session.execute(select(Invoice).where(Invoice.tenant_id == tenant.id))
    ).scalar_one()
    assert inv.tally_voucher_no == "INV/26-27/001"


async def test_outbound_orders_strictly_gates_pending_approval_and_is_idempotent(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant_a, _, token_a = await _seed_agent(db_session, "sync-gate-a")
    _, _, token_b = await _seed_agent(db_session, "sync-gate-b")
    headers_a = {"X-Sync-Agent-Token": token_a}
    headers_b = {"X-Sync-Agent-Token": token_b}

    customer = Customer(
        tenant_id=tenant_a.id,
        whatsapp_phone="919811110000",
        name="Mehta Stores",
        tally_ledger_name="Mehta Electric Stores",
        credit_limit=Decimal("50000.00"),
        ledger_balance=Decimal("0.00"),
        last_synced_at=datetime.now(UTC),
    )
    item = CatalogItem(
        tenant_id=tenant_a.id,
        sku="WIRE-100",
        tally_item_name="Copper Wire 100m",
        unit="COIL",
        base_price=Decimal("1000.00"),
        stock_qty=Decimal("50"),
    )
    db_session.add_all([customer, item])
    await db_session.flush()

    confirmed_order = Order(
        tenant_id=tenant_a.id,
        order_reference="ORD-CONFIRMED001",
        customer_id=customer.id,
        status=OrderStatus.CONFIRMED.value,
        subtotal=Decimal("2000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("2000.00"),
        erp_sync_status=ErpSyncStatus.QUEUED.value,
    )
    pending_order = Order(
        tenant_id=tenant_a.id,
        order_reference="ORD-PENDING00002",
        customer_id=customer.id,
        status=OrderStatus.PENDING_APPROVAL.value,
        subtotal=Decimal("90000.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("90000.00"),
        erp_sync_status=ErpSyncStatus.NOT_READY.value,
    )
    db_session.add_all([confirmed_order, pending_order])
    await db_session.flush()

    db_session.add(
        OrderItem(
            tenant_id=tenant_a.id,
            order_id=confirmed_order.id,
            catalog_item_id=item.id,
            item_name_snapshot="Copper Wire 100m",
            quantity=Decimal("2"),
            unit="COIL",
            unit_price=Decimal("1000.00"),
            line_total=Decimal("2000.00"),
        )
    )
    await db_session.commit()

    # Outbound pull returns ONLY confirmed+queued order (never pending_approval)
    pull = await client.get("/api/v1/sync/outbound/orders", headers=headers_a)
    assert pull.status_code == 200
    orders = pull.json()
    assert len(orders) == 1
    assert orders[0]["order_reference"] == "ORD-CONFIRMED001"
    assert orders[0]["tally_ledger_name"] == "Mehta Electric Stores"
    assert len(orders[0]["items"]) == 1

    # Tenant B agent sees zero orders from Tenant A and gets 404 on ACK probe
    pull_b = await client.get("/api/v1/sync/outbound/orders", headers=headers_b)
    assert pull_b.status_code == 200
    assert pull_b.json() == []
    probe_b = await client.post(
        "/api/v1/sync/outbound/orders/ORD-CONFIRMED001/ack",
        headers=headers_b,
        json={"status": "synced", "tally_voucher_id": "TALLY-VCH-1"},
    )
    assert probe_b.status_code == 404

    # ACKing a pending_approval order is strictly rejected (409)
    pending_ack = await client.post(
        "/api/v1/sync/outbound/orders/ORD-PENDING00002/ack",
        headers=headers_a,
        json={"status": "synced", "tally_voucher_id": "ILLEGAL-VCH"},
    )
    assert pending_ack.status_code == 409

    # ACKing the confirmed order marks synced_to_tally & is idempotent on replay
    ack1 = await client.post(
        "/api/v1/sync/outbound/orders/ORD-CONFIRMED001/ack",
        headers=headers_a,
        json={"status": "synced", "tally_voucher_id": "TALLY-SO-991"},
    )
    assert ack1.status_code == 200
    assert ack1.json()["order_status"] == OrderStatus.SYNCED_TO_TALLY.value
    assert ack1.json()["tally_voucher_id"] == "TALLY-SO-991"

    ack_replay = await client.post(
        "/api/v1/sync/outbound/orders/ORD-CONFIRMED001/ack",
        headers=headers_a,
        json={"status": "synced", "tally_voucher_id": "TALLY-SO-991"},
    )
    assert ack_replay.status_code == 200
    assert ack_replay.json()["erp_sync_status"] == ErpSyncStatus.SYNCED.value
