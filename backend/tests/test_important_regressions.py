"""Regression tests for embeddings, AI failure handling, catalog resolution, invoice sync and
signed invoice downloads."""

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import encrypt_secret
from app.integrations.ai_providers import AIProviderError, GeminiEmbeddingAdapter
from app.integrations.whatsapp_client import MetaWhatsAppClient
from app.models.catalog import CatalogItem, Customer, StorePolicy
from app.models.order import Conversation, ConversationState, Invoice, WebhookEvent
from app.models.tenant import Tenant, User, UserRole
from app.schemas.ai import AIExtractionResult, CustomerIntent, ExtractedLineItem
from app.services.ai_orchestrator import AI_FAILURE_REPLY, process_ready_webhook_event
from app.services.bot_text import t
from app.services.embedding_service import (
    EMBED_CHUNK_SIZE,
    EMBED_CONTENT_JOB,
    embed_job_id,
    embed_pending_content,
    tenants_with_pending_embeddings,
)
from app.services.media_storage import LocalMediaStorage, get_media_storage
from app.services.rag_service import resolve_catalog_item
from app.services.sync_service import invoice_pdf_key
from tests.conftest import RecordingJobEnqueuer
from tests.test_critical_regressions import (
    StubExtractor,
    StubSTT,
    _login,
    _text_event,
    _user,
)
from tests.test_sync_api import _seed_agent

DIM = 768


def _vec(index: int) -> list[float]:
    v = [0.0] * DIM
    v[index] = 1.0
    return v


class KeywordEmbedding:
    """Deterministic embeddings: texts sharing a keyword get the same unit vector."""

    def __init__(self, keywords: dict[str, int], *, fail_with: Exception | None = None) -> None:
        self.keywords = keywords
        self.fail_with = fail_with
        self.calls: list[str] = []

    async def embed_text(self, text: str) -> list[float]:
        self.calls.append(text)
        if self.fail_with is not None:
            raise self.fail_with
        lowered = text.lower()
        for keyword, index in self.keywords.items():
            if keyword in lowered:
                return _vec(index)
        return _vec(DIM - 1)


async def _embedding_of(db: AsyncSession, model: type, row_id: uuid.UUID) -> object:
    return (
        await db.execute(
            select(model.embedding)  # type: ignore[attr-defined]
            .where(model.id == row_id)  # type: ignore[attr-defined]
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


# ------------------------------------------------------------------ 1. embeddings


async def test_catalog_sync_generates_embeddings_and_reembeds_only_changed_text(
    client: AsyncClient, db_session: AsyncSession, job_enqueuer: RecordingJobEnqueuer
) -> None:
    tenant, _, token = await _seed_agent(db_session, "embed-cat")
    headers = {"X-Sync-Agent-Token": token}

    def _item(name: str, price: str) -> dict[str, object]:
        return {"sku": "GHEE-1L", "tally_item_name": name, "unit": "TIN",
                "aliases": ["shuddh ghee"], "base_price": price, "stock_qty": "10"}

    resp = await client.post(
        "/api/v1/sync/inbound/catalog", headers=headers,
        json={"items": [_item("Desi Ghee 1L", "600.00")]},
    )
    assert resp.status_code == 200
    assert job_enqueuer.jobs == [
        (EMBED_CONTENT_JOB, (str(tenant.id),), {"_job_id": embed_job_id(tenant.id)})
    ]
    assert await tenants_with_pending_embeddings(db_session) == [tenant.id]

    provider = KeywordEmbedding({"ghee": 3})
    report = await embed_pending_content(db_session, tenant_id=tenant.id, provider=provider)
    assert report.catalog_embedded == 1
    assert "shuddh ghee" in provider.calls[0]  # aliases are part of the embedded text
    item = (
        await db_session.execute(select(CatalogItem).where(CatalogItem.tenant_id == tenant.id))
    ).scalar_one()
    assert await _embedding_of(db_session, CatalogItem, item.id) is not None

    # The semantic fallback now resolves a fuzzy name that matches no SKU, name or alias.
    resolved = await resolve_catalog_item(
        db_session, tenant_id=tenant.id, raw_item_name="cow ghee tin",
        embedding_provider=provider,
    )
    assert resolved is not None and resolved.id == item.id

    # Price/stock-only re-sync keeps the embedding (no needless API calls)...
    await client.post(
        "/api/v1/sync/inbound/catalog", headers=headers,
        json={"items": [_item("Desi Ghee 1L", "650.00")]},
    )
    assert await _embedding_of(db_session, CatalogItem, item.id) is not None

    # ...but a renamed item is re-embedded.
    await client.post(
        "/api/v1/sync/inbound/catalog", headers=headers,
        json={"items": [_item("A2 Desi Ghee 1L", "650.00")]},
    )
    assert await _embedding_of(db_session, CatalogItem, item.id) is None
    report = await embed_pending_content(db_session, tenant_id=tenant.id, provider=provider)
    assert report.catalog_embedded == 1


async def test_embedding_run_stops_on_transient_provider_error(db_session: AsyncSession) -> None:
    tenant = Tenant(name="Embed Fail", slug="embed-fail")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add_all(
        [
            CatalogItem(tenant_id=tenant.id, sku=f"S{i}", tally_item_name=f"Item {i}",
                        base_price=Decimal("1"), stock_qty=Decimal("1"))
            for i in range(EMBED_CHUNK_SIZE + 5)
        ]
    )
    await db_session.commit()

    provider = KeywordEmbedding({}, fail_with=AIProviderError("429", 429, transient=True))
    report = await embed_pending_content(db_session, tenant_id=tenant.id, provider=provider)
    assert report.catalog_embedded == 0
    # Gives up after the first chunk instead of hammering a rate-limited API.
    assert len(provider.calls) == EMBED_CHUNK_SIZE
    assert report.failed == EMBED_CHUNK_SIZE
    # Rows stay pending for the next sweep.
    assert await tenants_with_pending_embeddings(db_session) == [tenant.id]


async def test_policy_admin_api_and_answers_only_relevant_policy_questions(
    client: AsyncClient,
    db_session: AsyncSession,
    job_enqueuer: RecordingJobEnqueuer,
    tmp_path: Path,
) -> None:
    tenant = Tenant(name="Policy Co", slug="policy-co")
    db_session.add(tenant)
    await db_session.flush()
    admin = _user(tenant, UserRole.ADMIN, "admin@policy.in", "+919800000031")
    rep = _user(tenant, UserRole.SALES_REP, "rep@policy.in", "+919800000032")
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919800009999", name="Policy Kirana",
        credit_limit=Decimal("0"), ledger_balance=Decimal("0"),
    )
    db_session.add_all([admin, rep, customer])
    await db_session.commit()

    admin_headers = await _login(client, "policy-co", "admin@policy.in")
    rep_headers = await _login(client, "policy-co", "rep@policy.in")
    body = {"title": "Returns", "content": "Unopened goods can be returned within 7 days."}
    assert (
        await client.post("/api/v1/admin/policies", headers=rep_headers, json=body)
    ).status_code == 403
    created = await client.post("/api/v1/admin/policies", headers=admin_headers, json=body)
    assert created.status_code == 201
    assert created.json()["has_embedding"] is False
    assert job_enqueuer.jobs[-1][0] == EMBED_CONTENT_JOB

    provider = KeywordEmbedding({"return": 7, "weather": 8})
    report = await embed_pending_content(db_session, tenant_id=tenant.id, provider=provider)
    assert report.policies_embedded == 1

    storage = LocalMediaStorage(tmp_path)

    async def _ask(msg_id: str, question: str):  # noqa: ANN202
        event = _text_event(tenant, msg_id, customer.whatsapp_phone, question)
        db_session.add(event)
        await db_session.commit()
        return await process_ready_webhook_event(
            db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
            extraction_provider=StubExtractor(
                AIExtractionResult(intent=CustomerIntent.POLICY_INQUIRY, query_text=question)
            ),
            embedding_provider=provider, storage=storage,
        )

    relevant = await _ask("wamid.POL_1", "Can I return an unopened box?")
    assert "returned within 7 days" in relevant.reply_text
    assert relevant.escalated is False

    unrelated = await _ask("wamid.POL_2", "How is the weather in Jaipur?")
    assert "returned within 7 days" not in unrelated.reply_text
    assert unrelated.escalated is True

    # Editing the text clears the stale embedding and queues a new one.
    policy_id = created.json()["id"]
    updated = await client.put(
        f"/api/v1/admin/policies/{policy_id}", headers=admin_headers,
        json={"content": "Unopened goods can be returned within 10 days."},
    )
    assert updated.status_code == 200
    assert updated.json()["has_embedding"] is False

    assert (
        await client.delete(f"/api/v1/admin/policies/{policy_id}", headers=admin_headers)
    ).status_code == 204
    active = (
        await db_session.execute(
            select(StorePolicy.is_active).where(StorePolicy.id == uuid.UUID(policy_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert active is False


# ----------------------------------------------------- 2. AI failure handling


class RecordingWhatsApp:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    def client(self, http: httpx.AsyncClient) -> MetaWhatsAppClient:
        return MetaWhatsAppClient(http_client=http)

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})


class FailingExtractor:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def extract_from_text(self, text: str, **_: object) -> AIExtractionResult:
        raise self.exc

    async def extract_from_image(self, image_bytes: bytes, mime_type: str, **_: object
                                 ) -> AIExtractionResult:
        raise self.exc


async def _seed_wa_customer(db: AsyncSession, slug: str) -> tuple[Tenant, Customer]:
    tenant = Tenant(
        name=f"WA {slug}", slug=slug, wa_phone_number_id="10987",
        wa_access_token_enc=encrypt_secret("EAAG_token"),
    )
    db.add(tenant)
    await db.flush()
    customer = Customer(
        tenant_id=tenant.id, whatsapp_phone="919811100000", name="Fail Mart",
        credit_limit=Decimal("100000"), ledger_balance=Decimal("0"),
        last_synced_at=datetime.now(UTC),
    )
    db.add(customer)
    await db.commit()
    return tenant, customer


async def _event_state(db: AsyncSession, event_id: uuid.UUID) -> tuple[str, str | None]:
    row = (
        await db.execute(
            select(WebhookEvent.processing_status, WebhookEvent.error_message)
            .where(WebhookEvent.id == event_id)
        )
    ).one()
    return row[0], row[1]


async def test_transient_ai_failure_is_left_for_retry_without_replying(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer = await _seed_wa_customer(db_session, "ai-retry")
    event = _text_event(tenant, "wamid.AI_RETRY", customer.whatsapp_phone)
    db_session.add(event)
    await db_session.commit()
    wa = RecordingWhatsApp()

    async with httpx.AsyncClient(transport=httpx.MockTransport(wa.handler)) as http:
        with pytest.raises(AIProviderError):
            await process_ready_webhook_event(
                db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=FailingExtractor(
                    AIProviderError("Gemini error (503)", 503, transient=True)
                ),
                storage=LocalMediaStorage(tmp_path), wa_client=wa.client(http),
                final_attempt=False,
            )

    status, error = await _event_state(db_session, event.id)
    assert status == "ready_for_ai"  # the worker will retry
    assert error is not None and "503" in error
    assert wa.sent == []  # no fallback reply while a retry is pending


async def test_final_ai_failure_marks_event_failed_and_replies_to_customer(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer = await _seed_wa_customer(db_session, "ai-final")
    phone = customer.whatsapp_phone  # the failure path rolls back, expiring session objects
    event = _text_event(tenant, "wamid.AI_FINAL", phone)
    db_session.add(event)
    await db_session.commit()
    wa = RecordingWhatsApp()

    async with httpx.AsyncClient(transport=httpx.MockTransport(wa.handler)) as http:
        with pytest.raises(AIProviderError):
            await process_ready_webhook_event(
                db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=FailingExtractor(
                    AIProviderError("Gemini error (503)", 503, transient=True)
                ),
                storage=LocalMediaStorage(tmp_path), wa_client=wa.client(http),
                final_attempt=True,
            )

    status, _ = await _event_state(db_session, event.id)
    assert status == "ai_failed"
    assert [m["text"]["body"] for m in wa.sent] == [AI_FAILURE_REPLY]  # type: ignore[index]
    assert wa.sent[0]["to"] == phone


@pytest.mark.parametrize(
    ("chosen", "expected"), [(None, "hi"), ("en", "en")], ids=["detected", "chose-english"]
)
async def test_ai_failure_reply_follows_a_hindi_message(
    db_session: AsyncSession, tmp_path: Path, chosen: str | None, expected: str
) -> None:
    tenant, customer = await _seed_wa_customer(db_session, f"ai-hindi-{expected}")
    if chosen:
        customer.reply_language, customer.reply_language_source = chosen, "customer"
    phone, customer_id = customer.whatsapp_phone, customer.id
    event = _text_event(tenant, f"wamid.AI_HI_{expected}", phone,
                        body="\u0918\u0940 \u0926\u094b \u0921\u093f\u092c\u094d\u092c\u0947")
    db_session.add(event)
    await db_session.commit()
    wa = RecordingWhatsApp()

    async with httpx.AsyncClient(transport=httpx.MockTransport(wa.handler)) as http:
        with pytest.raises(AIProviderError):
            await process_ready_webhook_event(
                db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=FailingExtractor(AIProviderError("Gemini down", 500)),
                storage=LocalMediaStorage(tmp_path), wa_client=wa.client(http),
                final_attempt=True,
            )

    assert [m["text"]["body"] for m in wa.sent] == [t("ai_failure", expected)]  # type: ignore[index]
    saved = (await db_session.execute(
        select(Customer).where(Customer.id == customer_id)
        .execution_options(populate_existing=True)
    )).scalar_one()
    assert saved.reply_language == expected  # a choice made by the customer is kept


async def test_embedding_failure_while_pricing_is_handled_and_keeps_no_partial_draft(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, customer = await _seed_wa_customer(db_session, "ai-embed-fail")
    customer_id = customer.id  # the failure path rolls back, expiring session objects
    event = _text_event(tenant, "wamid.AI_EMBED", customer.whatsapp_phone)
    db_session.add(event)
    await db_session.commit()
    wa = RecordingWhatsApp()

    place = AIExtractionResult(
        intent=CustomerIntent.PLACE_ORDER,
        items=[ExtractedLineItem(raw_item_name="something fuzzy", quantity=Decimal("1"))],
        confidence=0.9,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(wa.handler)) as http:
        with pytest.raises(AIProviderError):
            await process_ready_webhook_event(
                db_session, webhook_event_id=event.id, stt_provider=StubSTT(),
                extraction_provider=StubExtractor(place),
                embedding_provider=KeywordEmbedding(
                    {}, fail_with=AIProviderError("embed down", 500, transient=True)
                ),
                storage=LocalMediaStorage(tmp_path), wa_client=wa.client(http),
            )

    status, _ = await _event_state(db_session, event.id)
    assert status == "ai_failed"
    assert len(wa.sent) == 1
    conv_state = (
        await db_session.execute(
            select(Conversation.state).where(Conversation.customer_id == customer_id)
        )
    ).scalar_one_or_none()
    assert conv_state in (None, ConversationState.IDLE.value)


async def test_ai_adapter_network_timeout_is_a_transient_provider_error() -> None:
    def _timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout)) as http:
        adapter = GeminiEmbeddingAdapter(api_key="k", http_client=http)
        with pytest.raises(AIProviderError) as info:
            await adapter.embed_text("ghee")
    assert info.value.transient is True

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(400, text="bad"))
    ) as http:
        adapter = GeminiEmbeddingAdapter(api_key="k", http_client=http)
        with pytest.raises(AIProviderError) as info:
            await adapter.embed_text("ghee")
    assert info.value.transient is False


# -------------------------------------------------- 3. catalog resolution


async def test_catalog_resolution_never_crashes_or_guesses_on_ambiguous_matches(
    db_session: AsyncSession,
) -> None:
    tenant = Tenant(name="Resolve", slug="resolve")
    db_session.add(tenant)
    await db_session.flush()

    def _item(sku: str, name: str, aliases: list[str] | None = None) -> CatalogItem:
        return CatalogItem(tenant_id=tenant.id, sku=sku, tally_item_name=name,
                           aliases=aliases or [], base_price=Decimal("1"),
                           stock_qty=Decimal("1"))

    db_session.add_all(
        [
            _item("OIL-1L-A", "Mustard Oil 1L"),
            _item("OIL-1L-B", "Mustard Oil 1L"),  # duplicate Tally name
            _item("SUGAR", "Sugar 1kg", ["cheeni"]),
            _item("GUR", "Jaggery 1kg", ["gud", " Desi Shakkar "]),
            _item("SALT-A", "Salt 1kg", ["namak"]),
            _item("SALT-B", "Rock Salt 1kg", ["namak"]),  # shared alias
            _item("ATTA", "Wheat Flour 5kg"),
            _item("FLOUR", "ATTA"),  # another item's name equals this SKU
        ]
    )
    await db_session.commit()

    async def resolve(name: str) -> str | None:
        item = await resolve_catalog_item(db_session, tenant_id=tenant.id, raw_item_name=name)
        return item.sku if item else None

    assert await resolve("mustard oil 1l") is None  # ambiguous name: ask, don't guess
    assert await resolve("CHEENI") == "SUGAR"  # alias, case-insensitive
    assert await resolve("desi shakkar") == "GUR"  # alias with stray whitespace
    assert await resolve("namak") is None  # ambiguous alias
    assert await resolve("atta") == "ATTA"  # SKU match wins over another item's name


# --------------------------------------------------------- 4. invoice sync


async def test_invoice_resync_updates_instead_of_duplicating_and_keys_do_not_collide(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, _, token = await _seed_agent(db_session, "inv-dup")
    headers = {"X-Sync-Agent-Token": token}
    db_session.add(
        Customer(tenant_id=tenant.id, whatsapp_phone="919800001234", name="Inv Mart",
                 credit_limit=Decimal("0"), ledger_balance=Decimal("0"))
    )
    await db_session.commit()
    storage = LocalMediaStorage(tmp_path)
    client._transport.app.dependency_overrides[get_media_storage] = lambda: storage  # type: ignore[attr-defined]

    def _inv(voucher: str, amount: str, pdf: bytes) -> dict[str, str]:
        return {
            "customer_whatsapp_phone": "919800001234", "tally_voucher_no": voucher,
            "invoice_date": "2026-12-23", "amount": amount,
            "pdf_base64": base64.b64encode(pdf).decode("ascii"),
        }

    async def _push(*invoices: dict[str, str]) -> dict[str, object]:
        resp = await client.post(
            "/api/v1/sync/inbound/invoices", headers=headers, json={"invoices": list(invoices)}
        )
        assert resp.status_code == 200
        return resp.json()

    await _push(_inv("A/1", "100.00", b"%PDF-1.4 slash"), _inv("A_1", "200.00", b"%PDF-1.4 under"))
    await _push(_inv("A/1", "150.00", b"%PDF-1.4 slash v2"))  # agent retry / amendment

    rows = (
        await db_session.execute(
            select(Invoice).where(Invoice.tenant_id == tenant.id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    rows = sorted(rows, key=lambda r: r.tally_voucher_no)  # avoid collation-dependent order
    assert [(r.tally_voucher_no, r.amount) for r in rows] == [
        ("A/1", Decimal("150.00")), ("A_1", Decimal("200.00"))
    ]
    assert rows[0].pdf_object_key != rows[1].pdf_object_key
    assert await storage.get_bytes(rows[0].pdf_object_key) == b"%PDF-1.4 slash v2"
    assert await storage.get_bytes(rows[1].pdf_object_key) == b"%PDF-1.4 under"
    assert rows[0].pdf_object_key == invoice_pdf_key(tenant.id, "A/1")

    bad = await _push(_inv("A/2", "1.00", b"<html>not a pdf</html>"))
    assert bad["failed"] == 1 and bad["processed"] == 0


# ------------------------------------------------- 5. signed invoice download


async def test_signed_invoice_link_opens_without_bearer_and_is_scoped(
    client: AsyncClient, db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant = Tenant(name="Links", slug="links")
    db_session.add(tenant)
    await db_session.flush()
    dealer = _user(tenant, UserRole.DEALER, "dealer@links.in", "+919800002001")
    other_dealer = _user(tenant, UserRole.DEALER, "other@links.in", "+919800002002")
    mine = Customer(tenant_id=tenant.id, whatsapp_phone="919800002001", name="Mine",
                    credit_limit=Decimal("0"), ledger_balance=Decimal("0"))
    db_session.add_all([dealer, other_dealer, mine])
    await db_session.flush()
    storage = LocalMediaStorage(tmp_path)
    invoices = []
    for voucher in ("INV-1", "INV-2"):
        key = await storage.put_bytes(f"{tenant.id}/{voucher}.pdf", b"%PDF-1.4 " + voucher.encode(),
                                      "application/pdf")
        inv = Invoice(tenant_id=tenant.id, customer_id=mine.id, tally_voucher_no=voucher,
                      invoice_date=datetime.now(UTC).date(), amount=Decimal("1"),
                      pdf_object_key=key)
        db_session.add(inv)
        invoices.append(inv)
    await db_session.commit()
    client._transport.app.dependency_overrides[get_media_storage] = lambda: storage  # type: ignore[attr-defined]

    headers = await _login(client, "links", "dealer@links.in")
    other_headers = await _login(client, "links", "other@links.in")
    inv1, inv2 = invoices

    # Another dealer cannot mint a link for an invoice that is not theirs.
    assert (
        await client.post(f"/api/v1/invoices/{inv1.id}/download-link", headers=other_headers)
    ).status_code == 404

    link = await client.post(f"/api/v1/invoices/{inv1.id}/download-link", headers=headers)
    assert link.status_code == 200
    path = link.json()["download_path"]
    assert link.json()["expires_in_seconds"] == 300

    # Opens with no Authorization header, as a browser would.
    pdf = await client.get(f"/api/v1{path}")
    assert pdf.status_code == 200
    assert pdf.content == b"%PDF-1.4 INV-1"
    assert pdf.headers["cache-control"] == "private, no-store"

    # The token is bound to one invoice.
    token = path.split("token=")[1]
    assert (
        await client.get(f"/api/v1/invoices/{inv2.id}/download", params={"token": token})
    ).status_code == 401

    # Access tokens are not accepted as link tokens, and expired links fail.
    access = headers["Authorization"].removeprefix("Bearer ")
    assert (
        await client.get(f"/api/v1/invoices/{inv1.id}/download", params={"token": access})
    ).status_code == 401
    settings = get_settings()
    claims = jwt.decode(token, options={"verify_signature": False})
    wrong_type = jwt.encode(
        {**claims, "type": "access"}, settings.jwt_secret_key, algorithm=settings.jwt_algorithm
    )
    assert (
        await client.get(f"/api/v1/invoices/{inv1.id}/download", params={"token": wrong_type})
    ).status_code == 401
    expired = jwt.encode(
        {**jwt.decode(token, options={"verify_signature": False}),
         "exp": int((datetime.now(UTC) - timedelta(minutes=1)).timestamp())},
        settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
    )
    assert (
        await client.get(f"/api/v1/invoices/{inv1.id}/download", params={"token": expired})
    ).status_code == 401

    # Deactivating the user kills outstanding links.
    dealer_row = (await db_session.execute(select(User).where(User.id == dealer.id))).scalar_one()
    dealer_row.is_active = False
    await db_session.commit()
    assert (await client.get(f"/api/v1{path}")).status_code == 401
