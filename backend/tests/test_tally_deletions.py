"""Items and customers deleted in Tally are deactivated (and come back if they reappear)."""

from decimal import Decimal
from pathlib import Path
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog, SyncLog
from app.models.catalog import CatalogItem, Customer
from app.models.order import WebhookEvent
from app.services.ai_orchestrator import process_ready_webhook_event
from app.services.bot_text import t
from app.services.media_storage import LocalMediaStorage
from tests.test_critical_regressions import StubSTT
from tests.test_interactive_replies import ExplodingExtractor
from tests.test_sync_api import _seed_agent


def _item(sku: str) -> dict[str, Any]:
    return {"sku": sku, "tally_item_name": f"Item {sku}", "unit": "PCS", "base_price": "10.00"}


def _customer(phone: str, guid: str | None) -> dict[str, Any]:
    return {"whatsapp_phone": phone, "name": f"Shop {phone[-3:]}", "tally_ledger_guid": guid}


async def _active(db: AsyncSession, model: type[CatalogItem] | type[Customer]) -> dict[str, bool]:
    rows = (await db.execute(
        select(model).execution_options(populate_existing=True)
    )).scalars().all()
    key = "sku" if model is CatalogItem else "whatsapp_phone"
    return {getattr(r, key): r.is_active for r in rows}


async def test_items_missing_from_tally_are_deactivated_and_come_back(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "del-items")
    headers = {"X-Sync-Agent-Token": token}
    await client.post("/api/v1/sync/inbound/catalog", headers=headers,
                      json={"items": [_item("A"), _item("B"), _item("C")]})

    resp = await client.post("/api/v1/sync/inbound/catalog/complete", headers=headers,
                             json={"skus": ["A", " B "]})
    assert resp.status_code == 200 and resp.json()["processed"] == 1
    assert await _active(db_session, CatalogItem) == {"A": True, "B": True, "C": False}
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "catalog.items_deactivated")
    )).scalar_one()
    assert audit.after_state == {"count": 1, "names": ["Item C"], "reason": "no longer in Tally"}

    # Nothing else missing: no change, no new log.
    again = await client.post("/api/v1/sync/inbound/catalog/complete", headers=headers,
                              json={"skus": ["A", "B"]})
    assert again.json()["processed"] == 0

    # Re-created in Tally: the next catalog sync brings it back.
    await client.post("/api/v1/sync/inbound/catalog", headers=headers,
                      json={"items": [_item("C")]})
    assert (await _active(db_session, CatalogItem))["C"] is True


async def test_customers_missing_from_tally_are_deactivated_by_guid_or_phone(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "del-cust")
    headers = {"X-Sync-Agent-Token": token}
    await client.post("/api/v1/sync/inbound/customers", headers=headers, json={"customers": [
        _customer("919800000001", "g1"),
        _customer("919800000002", "g2"),
        _customer("919800000003", None),   # saved without a GUID: matched by phone
        _customer("919800000004", None),
    ]})

    # g2's ledger is gone; ...004 is gone. g1 changed its mobile: still the same ledger.
    resp = await client.post("/api/v1/sync/inbound/customers/complete", headers=headers, json={
        "tally_ledger_guids": ["g1"], "whatsapp_phones": ["+91 98000 00099", "919800000003"],
    })
    assert resp.json()["processed"] == 2
    assert await _active(db_session, Customer) == {
        "919800000001": True, "919800000002": False,
        "919800000003": True, "919800000004": False,
    }

    await client.post("/api/v1/sync/inbound/customers", headers=headers,
                      json={"customers": [_customer("919800000002", "g2")]})
    assert (await _active(db_session, Customer))["919800000002"] is True


async def test_a_list_that_would_remove_most_rows_changes_nothing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token = await _seed_agent(db_session, "del-guard")
    headers = {"X-Sync-Agent-Token": token}
    await client.post("/api/v1/sync/inbound/catalog", headers=headers,
                      json={"items": [_item(f"S{i}") for i in range(20)]})

    # Wrong company open in Tally: 1 known SKU out of 20.
    resp = await client.post("/api/v1/sync/inbound/catalog/complete", headers=headers,
                             json={"skus": ["S0", "OTHER-CO-1"]})
    body = resp.json()
    assert body["processed"] == 0 and body["failed"] == 19
    assert "looks incomplete" in body["errors"][0]
    assert all((await _active(db_session, CatalogItem)).values())
    log = (await db_session.execute(
        select(SyncLog).where(SyncLog.status == "failed")
    )).scalar_one()
    assert "Nothing was changed" in (log.error_summary or "")

    # Removing a few (here 9 of 20, under half) goes through.
    ok = await client.post("/api/v1/sync/inbound/catalog/complete", headers=headers,
                           json={"skus": [f"S{i}" for i in range(11)]})
    assert ok.json()["processed"] == 9


async def test_one_tenants_list_never_touches_another_tenant(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, _, token_a = await _seed_agent(db_session, "del-a")
    _, _, token_b = await _seed_agent(db_session, "del-b")
    await client.post("/api/v1/sync/inbound/catalog", headers={"X-Sync-Agent-Token": token_b},
                      json={"items": [_item("B-ONLY")]})
    await client.post("/api/v1/sync/inbound/catalog/complete",
                      headers={"X-Sync-Agent-Token": token_a}, json={"skus": ["A-ONLY"]})
    assert await _active(db_session, CatalogItem) == {"B-ONLY": True}


async def test_empty_lists_are_rejected(client: AsyncClient, db_session: AsyncSession) -> None:
    _, _, token = await _seed_agent(db_session, "del-empty")
    headers = {"X-Sync-Agent-Token": token}
    for path, body in (
        ("catalog/complete", {"skus": []}),
        ("customers/complete", {"tally_ledger_guids": ["g1"], "whatsapp_phones": []}),
    ):
        resp = await client.post(f"/api/v1/sync/inbound/{path}", headers=headers, json=body)
        assert resp.status_code == 422


async def test_bot_treats_an_inactive_customer_as_unregistered(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, _, _ = await _seed_agent(db_session, "del-bot")
    db_session.add(Customer(
        tenant_id=tenant.id, whatsapp_phone="919800000009", name="Closed Shop",
        credit_limit=Decimal("0"), ledger_balance=Decimal("0"), is_active=False,
    ))
    event = WebhookEvent(
        tenant_id=tenant.id, meta_message_id="wamid.DEL1", sender_phone="919800000009",
        message_type="text", text_body="2 ghee", payload_hash="h", signature_valid=True,
        processing_status="ready_for_ai",
    )
    db_session.add(event)
    await db_session.commit()
    out = await process_ready_webhook_event(
        db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
        extraction_provider=ExplodingExtractor(), storage=LocalMediaStorage(tmp_path),
    )
    assert out.reply_text.startswith(t("reg_ask", "en"))  # offered to register
