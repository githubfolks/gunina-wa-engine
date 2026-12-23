import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import encrypt_secret, hash_password
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.order import WebhookEvent
from app.models.tenant import Tenant, User, UserRole
from app.services.media_storage import LocalMediaStorage
from app.services.whatsapp_service import fetch_and_store_event_media
from tests.conftest import RecordingJobEnqueuer

APP_SECRET = "meta_test_app_secret_987654321"
VERIFY_TOKEN = "meta_verify_token_123456"
ACCESS_TOKEN = "EAAG_test_access_token_xyz"


def _sign(body: bytes, secret: str = APP_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def _seed_wa_tenant(db: AsyncSession, *, configured: bool = True) -> tuple[Tenant, User]:
    tenant = Tenant(
        name="Gupta Hardware",
        slug="gupta-hw",
        wa_phone_number_id="109876543210" if configured else None,
        wa_access_token_enc=encrypt_secret(ACCESS_TOKEN) if configured else None,
        wa_app_secret_enc=encrypt_secret(APP_SECRET) if configured else None,
        wa_verify_token_enc=encrypt_secret(VERIFY_TOKEN) if configured else None,
    )
    db.add(tenant)
    await db.flush()

    admin = User(
        tenant_id=tenant.id,
        email="admin@gupta.in",
        phone="+919899999999",
        full_name="Gupta Admin",
        password_hash=hash_password("StrongPass123!"),
        role=UserRole.ADMIN.value,
    )
    db.add(admin)
    await db.commit()
    return tenant, admin


async def test_webhook_verification_handshake(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_wa_tenant(db_session, configured=True)

    ok = await client.get(
        "/api/v1/webhooks/whatsapp/gupta-hw",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY_TOKEN,
            "hub.challenge": "99887766",
        },
    )
    assert ok.status_code == 200
    assert ok.text == "99887766"

    bad = await client.get(
        "/api/v1/webhooks/whatsapp/gupta-hw",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong_token",
            "hub.challenge": "99887766",
        },
    )
    assert bad.status_code == 403

    missing = await client.get("/api/v1/webhooks/whatsapp/unknown-tenant")
    assert missing.status_code == 404


async def test_webhook_rejects_missing_or_invalid_hmac_signature(
    client: AsyncClient, db_session: AsyncSession, job_enqueuer: RecordingJobEnqueuer
) -> None:
    await _seed_wa_tenant(db_session, configured=True)
    body = json.dumps({"object": "whatsapp_business_account", "entry": []}).encode("utf-8")

    no_sig = await client.post("/api/v1/webhooks/whatsapp/gupta-hw", content=body)
    assert no_sig.status_code == 403

    bad_sig = await client.post(
        "/api/v1/webhooks/whatsapp/gupta-hw",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body, secret="wrong_secret")},
    )
    assert bad_sig.status_code == 403
    assert len(job_enqueuer.jobs) == 0


async def test_webhook_ingests_multimodal_messages_and_enforces_idempotency(
    client: AsyncClient, db_session: AsyncSession, job_enqueuer: RecordingJobEnqueuer
) -> None:
    await _seed_wa_tenant(db_session, configured=True)

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "109876543210"},
                            "messages": [
                                {
                                    "from": "919811112222",
                                    "id": "wamid.TEXT001",
                                    "type": "text",
                                    "text": {"body": "10 peti Amul butter bhej do"},
                                },
                                {
                                    "from": "919811112222",
                                    "id": "wamid.AUDIO001",
                                    "type": "audio",
                                    "audio": {
                                        "id": "media_ogg_123",
                                        "mime_type": "audio/ogg; codecs=opus",
                                    },
                                },
                                {
                                    "from": "919811112222",
                                    "id": "wamid.IMAGE001",
                                    "type": "image",
                                    "image": {
                                        "id": "media_img_456",
                                        "mime_type": "image/jpeg",
                                        "caption": "Handwritten slip",
                                    },
                                },
                            ]
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(payload).encode("utf-8")
    headers = {"X-Hub-Signature-256": _sign(raw), "Content-Type": "application/json"}

    first = await client.post("/api/v1/webhooks/whatsapp/gupta-hw", content=raw, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"status": "accepted", "accepted": 3, "duplicates": 0, "ignored": 0}
    assert len(job_enqueuer.jobs) == 3

    # Replay exact same webhook (Meta retry) -> zero duplicate DB inserts or queued jobs
    replay = await client.post("/api/v1/webhooks/whatsapp/gupta-hw", content=raw, headers=headers)
    assert replay.status_code == 200
    assert replay.json() == {"status": "accepted", "accepted": 0, "duplicates": 3, "ignored": 0}
    assert len(job_enqueuer.jobs) == 3

    events = (await db_session.execute(select(WebhookEvent))).scalars().all()
    assert len(events) == 3
    by_id = {e.meta_message_id: e for e in events}
    assert by_id["wamid.TEXT001"].text_body == "10 peti Amul butter bhej do"
    assert by_id["wamid.AUDIO001"].media_id == "media_ogg_123"
    assert by_id["wamid.IMAGE001"].text_body == "Handwritten slip"


async def test_media_download_worker_and_failure_handling(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    tenant, _ = await _seed_wa_tenant(db_session, configured=True)
    event = WebhookEvent(
        tenant_id=tenant.id,
        meta_message_id="wamid.VOICE999",
        sender_phone="919811112222",
        message_type="audio",
        media_id="media_999",
        media_mime_type="audio/ogg",
        payload_hash="abc",
        signature_valid=True,
        processing_status="queued",
    )
    db_session.add(event)
    await db_session.commit()

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        if request.url.host == "graph.facebook.com" and request.url.path.endswith("/media_999"):
            return httpx.Response(
                200,
                json={"url": "https://lookaside.fbsbx.com/wa/media_999", "mime_type": "audio/ogg"},
            )
        if str(request.url) == "https://lookaside.fbsbx.com/wa/media_999":
            return httpx.Response(200, content=b"OggS_fake_voice_note_bytes")
        return httpx.Response(404)

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as mock_http:
        wa_client = MetaWhatsAppClient(http_client=mock_http)
        storage = LocalMediaStorage(tmp_path)
        updated = await fetch_and_store_event_media(
            db_session,
            webhook_event_id=event.id,
            wa_client=wa_client,
            storage=storage,
        )

    assert updated.processing_status == "ready_for_ai"
    assert updated.media_object_key is not None
    assert await storage.get_bytes(updated.media_object_key) == b"OggS_fake_voice_note_bytes"

    # Upstream Meta failure must explicitly mark media_failed (never fake success)
    fail_transport = httpx.MockTransport(lambda _req: httpx.Response(502, text="Bad Gateway"))
    async with httpx.AsyncClient(transport=fail_transport) as fail_http:
        wa_fail_client = MetaWhatsAppClient(http_client=fail_http)
        failed = await fetch_and_store_event_media(
            db_session,
            webhook_event_id=event.id,
            wa_client=wa_fail_client,
            storage=storage,
        )
    assert failed.processing_status == "media_failed"
    assert failed.error_message is not None


async def test_meta_outbound_text_and_template_calls() -> None:
    captured: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT1"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        wa = MetaWhatsAppClient(http_client=http_client)
        r1 = await wa.send_text_message(
            phone_number_id="109876543210",
            access_token=ACCESS_TOKEN,
            to_phone="919811112222",
            body="Order received",
        )
        assert r1["messages"][0]["id"] == "wamid.OUT1"

        r2 = await wa.send_template_message(
            phone_number_id="109876543210",
            access_token=ACCESS_TOKEN,
            to_phone="919811112222",
            template_name="order_credit_approved",
            language_code="en",
        )
        assert r2["messages"][0]["id"] == "wamid.OUT1"

    assert captured[0]["type"] == "text"
    assert captured[1]["type"] == "template"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(401, text="Unauthorized"))
    ) as err_http:
        wa_err = MetaWhatsAppClient(http_client=err_http)
        with pytest.raises(WhatsAppAPIError):
            await wa_err.send_text_message(
                phone_number_id="109876543210",
                access_token="bad",
                to_phone="919811112222",
                body="fail",
            )


async def test_admin_whatsapp_config_api_encrypts_secrets(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_wa_tenant(db_session, configured=False)
    login = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": "gupta-hw", "email": "admin@gupta.in", "password": "StrongPass123!"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    upd = await client.put(
        "/api/v1/admin/whatsapp-config",
        headers=headers,
        json={
            "wa_phone_number_id": "1122334455",
            "wa_access_token": "EAAG_new_secret_token_999",
            "wa_app_secret": "app_secret_value_999",
            "wa_verify_token": "verify_tok_999",
        },
    )
    assert upd.status_code == 200
    body = upd.json()
    assert body["wa_phone_number_id"] == "1122334455"
    assert body["has_access_token"] is True
    assert "EAAG_new_secret_token_999" not in json.dumps(body)


async def test_local_media_storage_blocks_path_traversal(tmp_path: Path) -> None:
    storage = LocalMediaStorage(tmp_path)
    with pytest.raises(ValueError, match="path traversal"):
        await storage.put_bytes("../../etc/passwd", b"x", "text/plain")
