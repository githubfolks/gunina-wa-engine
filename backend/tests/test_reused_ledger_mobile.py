"""A new Tally ledger can take the mobile number of a ledger that was deleted in Tally; two
ledgers still in Tally never share one."""

from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog, SyncLog
from app.models.catalog import Customer
from app.models.order import ErpSyncStatus, Order, OrderStatus
from app.services.customer_updates import send_order_update
from tests.test_sync_api import _seed_agent

PHONE = "919800000001"


def _ledger(guid: str, phone: str, name: str) -> dict[str, Any]:
    return {"whatsapp_phone": phone, "name": name, "tally_ledger_guid": guid,
            "tally_ledger_name": name, "ledger_balance": "100.00"}


async def _by_guid(db: AsyncSession) -> dict[str, tuple[str | None, bool]]:
    rows = (await db.execute(
        select(Customer).execution_options(populate_existing=True)
    )).scalars().all()
    return {r.tally_ledger_guid: (r.whatsapp_phone, r.is_active) for r in rows}


def _counts(resp: Any) -> tuple[int, int]:
    body = resp.json()
    return body["processed"], body["failed"]


async def _last_log(db: AsyncSession) -> SyncLog:
    return (await db.execute(
        select(SyncLog).order_by(SyncLog.started_at.desc()).limit(1)
    )).scalar_one()


async def test_a_deleted_ledgers_mobile_moves_to_the_new_ledger(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant, _, token = await _seed_agent(db_session, "reuse-mobile")
    headers = {"X-Sync-Agent-Token": token}
    await client.post("/api/v1/sync/inbound/customers", headers=headers, json={"customers": [
        _ledger("old", PHONE, "Sharma Kirana"), _ledger("other", "919800000002", "Gupta"),
    ]})
    old = (await db_session.execute(
        select(Customer).where(Customer.tally_ledger_guid == "old")
    )).scalar_one()
    db_session.add(Order(
        tenant_id=tenant.id, order_reference="ORD-OLD", customer_id=old.id,
        status=OrderStatus.SYNCED_TO_TALLY.value, subtotal=Decimal(10), tax_amount=Decimal(0),
        total_amount=Decimal(10), erp_sync_status=ErpSyncStatus.SYNCED.value,
    ))
    await db_session.commit()

    # Tally: "Sharma Kirana" deleted, "Sharma Kirana (New)" created with the same mobile.
    # The agent sends the rows before the complete list, so the old ledger is still active
    # on the first cycle: a clash, nothing changed.
    new_rows = {"customers": [_ledger("new", PHONE, "Sharma Kirana (New)"),
                              _ledger("other", "919800000002", "Gupta")]}
    first = await client.post("/api/v1/sync/inbound/customers", headers=headers, json=new_rows)
    assert _counts(first) == (1, 1)
    assert "already used by ledger 'Sharma Kirana'" in (await _last_log(db_session)).error_summary
    await client.post("/api/v1/sync/inbound/customers/complete", headers=headers, json={
        "tally_ledger_guids": ["new", "other"], "whatsapp_phones": [PHONE, "919800000002"],
    })
    assert (await _by_guid(db_session))["old"] == (PHONE, False)

    # Next cycle: the old customer is inactive, so the new ledger takes the mobile.
    second = await client.post("/api/v1/sync/inbound/customers", headers=headers, json=new_rows)
    assert _counts(second) == (2, 0)
    assert await _by_guid(db_session) == {
        "old": (None, False), "new": (PHONE, True), "other": ("919800000002", True),
    }
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "customers.mobile_released")
    )).scalar_one()
    assert audit.entity_id == str(old.id)
    assert audit.before_state == {"whatsapp_phone": PHONE, "ledger": "Sharma Kirana"}
    assert audit.after_state["taken_by_ledger"] == "Sharma Kirana (New)"
    # The old customer keeps its order history.
    order = (await db_session.execute(select(Order))).scalar_one()
    assert order.customer_id == old.id

    # The old ledger restored in Tally with the same mobile: two live ledgers, never merged.
    restored = await client.post("/api/v1/sync/inbound/customers", headers=headers, json={
        "customers": [_ledger("old", PHONE, "Sharma Kirana")]
    })
    assert _counts(restored) == (0, 1)
    assert (await _by_guid(db_session))["new"] == (PHONE, True)

    # A message to the old customer about its order is skipped, with the reason.
    assert await send_order_update(
        db_session, None, order=order, text_key="update_cancelled",
        template_status_key="template_status_cancelled",
    ) == "skipped"
    skipped = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "customer.order_update_skipped")
    )).scalar_one()
    assert "no WhatsApp number" in skipped.after_state["reason"]


async def test_two_ledgers_in_tally_with_one_mobile_still_clash(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "reuse-clash")
    headers = {"X-Sync-Agent-Token": token}
    resp = await client.post("/api/v1/sync/inbound/customers", headers=headers, json={
        "customers": [_ledger("a", PHONE, "Shop A"), _ledger("b", PHONE, "Shop B")]
    })
    assert _counts(resp) == (1, 1)
    assert await _by_guid(db_session) == {"a": (PHONE, True)}
    log = await _last_log(db_session)
    assert log.error_summary == (
        f"Mobile {PHONE} of ledger 'Shop B' is already used by ledger 'Shop A'"
    )
    assert (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "customers.mobile_released")
    )).first() is None


async def test_a_mobile_moved_between_ledgers_in_one_sync(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "reuse-swap")
    headers = {"X-Sync-Agent-Token": token}
    await client.post("/api/v1/sync/inbound/customers", headers=headers, json={
        "customers": [_ledger("a", PHONE, "Shop A")]
    })
    # In Tally, A's mobile went to B and A got a new one; B comes first in the export.
    resp = await client.post("/api/v1/sync/inbound/customers", headers=headers, json={
        "customers": [_ledger("b", PHONE, "Shop B"), _ledger("a", "919800000009", "Shop A")]
    })
    assert _counts(resp) == (2, 0)
    assert await _by_guid(db_session) == {
        "a": ("919800000009", True), "b": (PHONE, True),
    }
