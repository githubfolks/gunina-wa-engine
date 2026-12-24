import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.integrations.ai_providers import (
    AIProviderError,
    GeminiEmbeddingAdapter,
    GeminiExtractionAdapter,
    SarvamSTTAdapter,
)
from app.models.catalog import CatalogItem, Customer
from app.models.order import (
    ConversationState,
    ErpSyncStatus,
    Order,
    OrderStatus,
    Task,
    TaskStatus,
    TaskType,
    WebhookEvent,
)
from app.models.tenant import Tenant, User, UserRole
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services.ai_orchestrator import process_ready_webhook_event
from app.services.media_storage import LocalMediaStorage
from app.services.rag_service import resolve_catalog_item


def _unit_vec(index: int, dim: int = 768) -> list[float]:
    vec = [0.0] * dim
    vec[index] = 1.0
    return vec


class StubSTT:
    def __init__(self, transcript: str) -> None:
        self.transcript = transcript

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        return self.transcript


class StubEmbedding:
    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self.mapping = mapping

    async def embed_text(self, text: str) -> list[float]:
        for key, vec in self.mapping.items():
            if key in text.lower():
                return vec
        return _unit_vec(700)


class StubExtractor:
    def __init__(self, result: AIExtractionResult) -> None:
        self.result = result

    async def extract_from_text(
        self, text: str, *, catalog_context: list[str], conversation_state: str,
        draft_items: list[str] | None = None,
    ) -> AIExtractionResult:
        return self.result

    async def extract_from_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str | None,
        catalog_context: list[str],
    ) -> AIExtractionResult:
        return self.result


async def test_sarvam_and_gemini_adapters_contract() -> None:
    # 1. Sarvam STT adapter
    def _sarvam_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["api-subscription-key"] == "sarvam_test_key"
        assert req.url.path == "/speech-to-text"
        return httpx.Response(200, json={"transcript": "10 peti Amul butter bhej do"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_sarvam_handler)) as hc:
        stt = SarvamSTTAdapter(api_key="sarvam_test_key", http_client=hc)
        text = await stt.transcribe_audio(b"OggS_audio", "audio/ogg; codecs=opus")
        assert text == "10 peti Amul butter bhej do"

    # 2. Gemini Embedding adapter (768-dim)
    def _embed_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-goog-api-key"] == "gemini_test_key"
        body = json.loads(req.content.decode("utf-8"))
        assert body["outputDimensionality"] == 768
        return httpx.Response(200, json={"embedding": {"values": _unit_vec(5)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_embed_handler)) as hc:
        emb = GeminiEmbeddingAdapter(api_key="gemini_test_key", http_client=hc)
        vec = await emb.embed_text("Amul butter")
        assert len(vec) == 768
        assert vec[5] == 1.0

    # 3. Gemini Structured Extraction adapter (text & image)
    structured_json = json.dumps(
        {
            "intent": "place_order",
            "items": [{"raw_item_name": "Amul Butter 500g", "quantity": 10, "unit": "BOX"}],
            "confidence": 0.96,
        }
    )

    def _gen_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-goog-api-key"] == "gemini_test_key"
        body = json.loads(req.content.decode("utf-8"))
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert "responseSchema" in body["generationConfig"]
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": structured_json}]}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_gen_handler)) as hc:
        ext = GeminiExtractionAdapter(api_key="gemini_test_key", http_client=hc)
        res = await ext.extract_from_text(
            "10 box Amul butter", catalog_context=["AMUL-500 | Amul Butter 500g"],
            conversation_state="idle",
        )
        assert res.intent == CustomerIntent.PLACE_ORDER
        assert res.items[0].quantity == Decimal("10")

        img_res = await ext.extract_from_image(
            b"\xff\xd8\xff_jpeg",
            "image/jpeg",
            caption="order slip",
            catalog_context=["AMUL-500 | Amul Butter 500g"],
        )
        assert img_res.items[0].raw_item_name == "Amul Butter 500g"

    # Error path raises AIProviderError explicitly
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="boom"))
    ) as err_hc:
        stt_err = SarvamSTTAdapter(api_key="k", http_client=err_hc)
        with pytest.raises(AIProviderError):
            await stt_err.transcribe_audio(b"data")


async def test_pgvector_rag_respects_tenant_isolation_and_br01(db_session: AsyncSession) -> None:
    t1 = Tenant(name="Tenant One", slug="t1")
    t2 = Tenant(name="Tenant Two", slug="t2")
    db_session.add_all([t1, t2])
    await db_session.flush()

    item_t1 = CatalogItem(
        tenant_id=t1.id,
        sku="AMUL-500",
        tally_item_name="Amul Butter 500g",
        aliases=["amul makkhan"],
        unit="BOX",
        base_price=Decimal("250.00"),
        stock_qty=Decimal("50"),
        embedding=_unit_vec(10),
    )
    item_t2 = CatalogItem(
        tenant_id=t2.id,
        sku="SECRET-T2",
        tally_item_name="Tenant2 Exclusive Butter",
        unit="BOX",
        base_price=Decimal("999.00"),
        stock_qty=Decimal("50"),
        embedding=_unit_vec(10),
    )
    db_session.add_all([item_t1, item_t2])
    await db_session.commit()

    emb = StubEmbedding({"makkhan": _unit_vec(10)})
    resolved = await resolve_catalog_item(
        db_session, tenant_id=t1.id, raw_item_name="makkhan 500g", embedding_provider=emb
    )
    assert resolved is not None
    assert resolved.sku == "AMUL-500"
    assert resolved.tenant_id == t1.id

    # Unmapped item returns None -> BR-01 refuses to invent prices
    missing = await resolve_catalog_item(
        db_session, tenant_id=t1.id, raw_item_name="Unknown Mystery Item", embedding_provider=emb
    )
    assert missing is None


async def test_voice_order_flow_stock_warning_and_br03_stale_sync(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant = Tenant(name="Mahavir Dairy", slug="mahavir", stale_sync_threshold_min=5)
    db_session.add(tenant)
    await db_session.flush()

    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone="919800001111",
        name="Ramesh Kirana",
        credit_limit=Decimal("50000.00"),
        ledger_balance=Decimal("5000.00"),
        last_synced_at=datetime.now(UTC) - timedelta(minutes=20),  # Stale (>5 min -> BR-03)
    )
    item = CatalogItem(
        tenant_id=tenant.id,
        sku="AMUL-500",
        tally_item_name="Amul Butter 500g",
        unit="BOX",
        base_price=Decimal("250.00"),
        stock_qty=Decimal("5"),  # Lower than requested 10 -> low stock warning
        embedding=_unit_vec(10),
    )
    db_session.add_all([customer, item])
    await db_session.flush()

    storage = LocalMediaStorage(tmp_path)
    media_key = await storage.put_bytes(
        f"{tenant.id}/inbound/voice1.ogg", b"OggS_hindi_voice", "audio/ogg"
    )
    ev1 = WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id="wamid.VOICE_ORD_1",
        sender_phone="919800001111",
        message_type="audio",
        media_id="m1",
        media_mime_type="audio/ogg",
        media_object_key=media_key,
        payload_hash="h1",
        signature_valid=True,
        processing_status="ready_for_ai",
    )
    db_session.add(ev1)
    await db_session.commit()

    # Turn 1: Voice note -> draft confirmation with verified price & low-stock warning
    out1 = await process_ready_webhook_event(
        db_session,
        webhook_event_id=ev1.id,
        stt_provider=StubSTT("10 box Amul Butter 500g bhej do"),
        extraction_provider=StubExtractor(
            AIExtractionResult(
                intent=CustomerIntent.PLACE_ORDER,
                items=[ExtractedLineItem(raw_item_name="Amul Butter 500g", quantity=Decimal("10"))],
                confidence=0.95,
            )
        ),
        storage=storage,
    )
    assert out1.conversation_state == ConversationState.AWAITING_CONFIRMATION.value
    assert "Rs.2500.00 (+ GST as applicable)" in out1.reply_text
    assert "Low stock notice" in out1.reply_text

    # Turn 2: Customer confirms -> Order created as confirmed + queued for Tally + BR-03 stale flag
    ev2 = WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id="wamid.CONFIRM_1",
        sender_phone="919800001111",
        message_type="text",
        text_body="CONFIRM",
        payload_hash="h2",
        signature_valid=True,
        processing_status="ready_for_ai",
    )
    db_session.add(ev2)
    await db_session.commit()

    out2 = await process_ready_webhook_event(
        db_session,
        webhook_event_id=ev2.id,
        stt_provider=StubSTT(""),
        extraction_provider=StubExtractor(
            AIExtractionResult(intent=CustomerIntent.CONFIRM_ORDER, items=[], confidence=0.99)
        ),
        storage=storage,
    )
    assert out2.order_reference is not None
    assert out2.requires_credit_approval is False

    order = (
        await db_session.execute(
            select(Order).where(Order.order_reference == out2.order_reference)
        )
    ).scalar_one()
    assert order.status == OrderStatus.CONFIRMED.value
    assert order.erp_sync_status == ErpSyncStatus.QUEUED.value
    assert order.total_amount == Decimal("2500.00")
    assert order.is_stale_erp_snapshot is True


async def test_br02_credit_limit_pending_approval_and_rbac_api(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant = Tenant(name="Jain Foods", slug="jain-foods")
    db_session.add(tenant)
    await db_session.flush()

    manager = User(
        tenant_id=tenant.id,
        email="manager@jain.in",
        phone="+919811000001",
        full_name="Jain Manager",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.MANAGER.value,
    )
    sales_rep = User(
        tenant_id=tenant.id,
        email="sales@jain.in",
        phone="+919811000002",
        full_name="Jain Sales",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.SALES_REP.value,
    )
    customer = Customer(
        tenant_id=tenant.id,
        whatsapp_phone="919800002222",
        name="Suresh Mart",
        credit_limit=Decimal("10000.00"),
        ledger_balance=Decimal("8000.00"),
        last_synced_at=datetime.now(UTC),
    )
    item = CatalogItem(
        tenant_id=tenant.id,
        sku="GHEE-1L",
        tally_item_name="Desi Ghee 1L",
        unit="TIN",
        base_price=Decimal("600.00"),
        stock_qty=Decimal("100"),
    )
    db_session.add_all([manager, sales_rep, customer, item])
    await db_session.flush()

    # Place order for 5 tins = Rs.3000 -> exposure 8000 + 3000 = 11000 > 10000 credit limit!
    ev_place = WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id="wamid.CR_1",
        sender_phone="919800002222",
        message_type="text",
        text_body="5 tin Desi Ghee 1L",
        payload_hash="hc1",
        signature_valid=True,
        processing_status="ready_for_ai",
    )
    ev_confirm = WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id="wamid.CR_2",
        sender_phone="919800002222",
        message_type="text",
        text_body="CONFIRM",
        payload_hash="hc2",
        signature_valid=True,
        processing_status="ready_for_ai",
    )
    db_session.add_all([ev_place, ev_confirm])
    await db_session.commit()

    storage = LocalMediaStorage(tmp_path)
    await process_ready_webhook_event(
        db_session,
        webhook_event_id=ev_place.id,
        stt_provider=StubSTT(""),
        extraction_provider=StubExtractor(
            AIExtractionResult(
                intent=CustomerIntent.PLACE_ORDER,
                items=[ExtractedLineItem(raw_item_name="Desi Ghee 1L", quantity=Decimal("5"))],
                confidence=0.98,
            )
        ),
        storage=storage,
    )
    out = await process_ready_webhook_event(
        db_session,
        webhook_event_id=ev_confirm.id,
        stt_provider=StubSTT(""),
        extraction_provider=StubExtractor(
            AIExtractionResult(intent=CustomerIntent.CONFIRM_ORDER, items=[], confidence=0.99)
        ),
        storage=storage,
    )
    assert out.requires_credit_approval is True
    assert "awaiting credit approval" in out.reply_text

    order = (
        await db_session.execute(select(Order).where(Order.order_reference == out.order_reference))
    ).scalar_one()
    assert order.status == OrderStatus.PENDING_APPROVAL.value
    assert order.erp_sync_status == ErpSyncStatus.NOT_READY.value

    task = (
        await db_session.execute(
            select(Task).where(
                Task.order_id == order.id, Task.task_type == TaskType.CREDIT_APPROVAL.value
            )
        )
    ).scalar_one()
    assert task.status == TaskStatus.OPEN.value

    # Sales Rep cannot approve BR-02 task -> 403
    rep_login = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": "jain-foods", "email": "sales@jain.in", "password": "StrongPass123!"},
    )
    rep_headers = {"Authorization": f"Bearer {rep_login.json()['access_token']}"}
    forbidden = await client.post(f"/api/v1/tasks/{task.id}/approve", headers=rep_headers)
    assert forbidden.status_code == 403

    # Manager approves BR-02 task -> Order becomes confirmed + queued for Tally write-back
    mgr_login = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "jain-foods",
            "email": "manager@jain.in",
            "password": "StrongPass123!",
        },
    )
    mgr_headers = {"Authorization": f"Bearer {mgr_login.json()['access_token']}"}
    approved = await client.post(
        f"/api/v1/tasks/{task.id}/approve",
        headers=mgr_headers,
        json={"notes": "Approved for regular party"},
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["task"]["status"] == TaskStatus.APPROVED.value
    assert body["order"]["status"] == OrderStatus.CONFIRMED.value
    assert body["order"]["erp_sync_status"] == ErpSyncStatus.QUEUED.value

    # Re-approving same task returns 409 Conflict
    duplicate = await client.post(f"/api/v1/tasks/{task.id}/approve", headers=mgr_headers)
    assert duplicate.status_code == 409
