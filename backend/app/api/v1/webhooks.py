import json

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import constant_time_equals, decrypt_secret
from app.integrations.whatsapp_client import verify_meta_signature
from app.models.tenant import Tenant
from app.schemas.whatsapp import WebhookAckResponse
from app.services.queue import JobEnqueuer, get_job_enqueuer
from app.services.whatsapp_service import ingest_webhook_payload

router = APIRouter(prefix="/webhooks/whatsapp", tags=["whatsapp-webhooks"])


async def _get_active_tenant_by_slug(db: AsyncSession, tenant_slug: str) -> Tenant:
    stmt = select(Tenant).where(Tenant.slug == tenant_slug, Tenant.is_active.is_(True))
    tenant = (await db.execute(stmt)).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found")
    return tenant


@router.get("/{tenant_slug}")
async def verify_whatsapp_webhook(
    tenant_slug: str,
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    tenant = await _get_active_tenant_by_slug(db, tenant_slug)
    if not tenant.wa_verify_token_enc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant webhook verification token is not configured",
        )

    expected_token = decrypt_secret(tenant.wa_verify_token_enc)
    if (
        hub_mode == "subscribe"
        and hub_verify_token
        and hub_challenge
        and constant_time_equals(expected_token, hub_verify_token)
    ):
        return Response(content=hub_challenge, media_type="text/plain", status_code=200)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Webhook verification failed",
    )


@router.post("/{tenant_slug}", response_model=WebhookAckResponse)
async def receive_whatsapp_webhook(
    tenant_slug: str,
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: AsyncSession = Depends(get_db),
    enqueuer: JobEnqueuer = Depends(get_job_enqueuer),
) -> WebhookAckResponse:
    tenant = await _get_active_tenant_by_slug(db, tenant_slug)
    if not tenant.wa_app_secret_enc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant WhatsApp app secret is not configured",
        )

    raw_body = await request.body()
    app_secret = decrypt_secret(tenant.wa_app_secret_enc)
    if not verify_meta_signature(raw_body, x_hub_signature_256, app_secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid X-Hub-Signature-256 header",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON webhook payload",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object",
        )

    return await ingest_webhook_payload(
        db,
        tenant=tenant,
        raw_body=raw_body,
        payload=payload,
        enqueuer=enqueuer,
    )
