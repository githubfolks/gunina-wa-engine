"""Customer self-registration for WhatsApp numbers that aren't in Tally.

The bot asks an unknown number for its shop name, city and GSTIN, then opens a registration
task for managers. Staff create the customer's ledger in Tally (under Sundry Debtors, with
this mobile number); the next customer sync links the request to the new customer and the
shop is told it can order. Staff can also decline a request. Tally stays the only place
customers are created: the bot never makes a customer itself.
"""

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gst import normalize_gstin
from app.core.phone import normalize_phone
from app.core.security import decrypt_secret
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.audit import AuditLog
from app.models.catalog import Customer, RegistrationRequest, RegistrationStatus
from app.models.order import Task, TaskStatus, TaskType, WebhookEvent
from app.models.tenant import Tenant, User, UserRole
from app.services.bot_text import has_devanagari, t, use_tenant_texts
from app.services.notification_service import APPROVER_ROLES, notify_users
from app.services.push_service import PushProvider

logger = logging.getLogger(__name__)

# WhatsApp allows free-form messages only within 24h of the customer's last message.
REPLY_WINDOW = timedelta(hours=24)
_GSTIN_IN_TEXT = re.compile(r"\b[0-9]{2}[A-Za-z0-9]{13}\b")
_SPLIT = re.compile(r"[,\n;|]+")
# Messages that aren't a shop's details (the first "hi", a button word).
_NOT_DETAILS = frozenset({
    "hi", "hii", "hello", "hey", "namaste", "namaskar", "menu", "help", "ok", "okay", "yes",
    "no", "register", "registration", "order", "start", "haan", "ji",
})


def parse_details(text: str | None) -> tuple[str, str | None, str | None] | None:
    """(shop name, city, GSTIN) from a message like "Sharma Kirana, Jaipur, 08ABC...",
    or None if it doesn't look like a shop's details."""
    raw = (text or "").strip()
    gstin = None
    match = _GSTIN_IN_TEXT.search(raw)
    if match and normalize_gstin(match.group()):
        gstin = normalize_gstin(match.group())
        raw = (raw[: match.start()] + raw[match.end():]).strip()
    raw = re.sub(r"(?i)\bgst(in)?\s*(no\.?|number)?\s*[:\-]?\s*$", "", raw).strip()
    parts = [p.strip(" .:-") for p in _SPLIT.split(raw)]
    parts = [p for p in parts if p]
    if not parts:
        return None
    shop = parts[0][:255]
    if len(re.sub(r"\W", "", shop)) < 3 or shop.lower() in _NOT_DETAILS:
        return None
    city = parts[1][:255] if len(parts) > 1 else None
    return shop, city, gstin


def _say(request: RegistrationRequest, key: str, **params: str) -> str:
    """In Hinglish once the shop wrote in Devanagari; otherwise both languages, since
    nothing tells us which one an unknown number reads."""
    if request.language == "hi":
        return t(key, "hi", **params)
    return f"{t(key, 'en', **params)}\n\n{t(key, 'hi', **params)}"


async def handle_unregistered_message(
    db: AsyncSession,
    *,
    tenant: Tenant,
    event: WebhookEvent,
    push_provider: PushProvider | None = None,
) -> str:
    """Advance the registration of an unknown number by one message; returns the reply.
    Commits."""
    phone = normalize_phone(event.sender_phone)
    now = datetime.now(UTC)
    request = (await db.execute(
        select(RegistrationRequest)
        .where(RegistrationRequest.tenant_id == tenant.id,
               RegistrationRequest.whatsapp_phone == phone)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()

    if request is None or request.status == RegistrationStatus.REGISTERED.value:
        # New, or registered once but the ledger has since left Tally: start over.
        if request is None:
            request = RegistrationRequest(id=uuid.uuid4(), tenant_id=tenant.id,
                                          whatsapp_phone=phone)
            db.add(request)
        request.status = RegistrationStatus.COLLECTING.value
        request.shop_name = request.city = request.gstin = request.details = None
        request.customer_id = request.decided_by = request.decided_at = None
        request.announced_at = None
        request.language = "hi" if has_devanagari(event.text_body) else None
        request.last_message_at = now
        await db.commit()
        return _say(request, "reg_ask")

    request.last_message_at = now
    if has_devanagari(event.text_body):
        request.language = "hi"
    if request.status == RegistrationStatus.DECLINED.value:
        await db.commit()
        return _say(request, "reg_declined")
    if request.status == RegistrationStatus.PENDING.value:
        await db.commit()
        return _say(request, "reg_pending")

    parsed = parse_details(event.text_body) if event.message_type == "text" else None
    if parsed is None:
        await db.commit()
        return _say(request, "reg_need_details")

    shop, city, gstin = parsed
    request.shop_name, request.city, request.gstin = shop, city, gstin
    request.details = (event.text_body or "").strip()[:2000]
    request.status = RegistrationStatus.PENDING.value
    summary = ", ".join(p for p in (shop, city) if p)
    task = Task(
        id=uuid.uuid4(), tenant_id=tenant.id, task_type=TaskType.REGISTRATION.value,
        assigned_role=UserRole.MANAGER.value, registration_request_id=request.id,
        notes=(
            f"{summary} (+{phone}) wants to order on WhatsApp."
            + (f" GSTIN {gstin}." if gstin else "")
            + " Create their ledger in Tally under Sundry Debtors with this mobile number;"
            " the next sync links it and tells them."
        ),
    )
    db.add(task)
    db.add(AuditLog(
        tenant_id=tenant.id, actor_type="customer_whatsapp", actor_id=phone,
        action="registration.requested", entity_type="registration_request",
        entity_id=str(request.id),
        after_state={"shop_name": shop, "city": city, "gstin": gstin},
    ))
    await db.commit()
    await notify_users(
        db, push_provider, tenant_id=tenant.id, roles=APPROVER_ROLES,
        title="New customer registration",
        body=f"{summary} wants to order on WhatsApp. Create their ledger in Tally.",
        data={"type": "registration", "task_id": str(task.id)},
    )
    return _say(request, "reg_received", shop=shop)


async def link_synced_customers(
    db: AsyncSession, *, tenant_id: uuid.UUID, phones: set[str]
) -> int:
    """Mark open requests whose number now belongs to an active synced customer as
    registered and close their tasks. Doesn't commit. Returns the number linked."""
    if not phones:
        return 0
    rows = (await db.execute(
        select(RegistrationRequest, Customer)
        .join(Customer, (Customer.tenant_id == RegistrationRequest.tenant_id)
              & (Customer.whatsapp_phone == RegistrationRequest.whatsapp_phone))
        .where(
            RegistrationRequest.tenant_id == tenant_id,
            RegistrationRequest.whatsapp_phone.in_(phones),
            RegistrationRequest.status.in_(
                (RegistrationStatus.COLLECTING.value, RegistrationStatus.PENDING.value,
                 RegistrationStatus.DECLINED.value)
            ),
            Customer.is_active.is_(True),
        )
    )).all()
    now = datetime.now(UTC)
    for request, customer in rows:
        request.status = RegistrationStatus.REGISTERED.value
        request.customer_id = customer.id
        request.decided_at = now
        request.announced_at = None
        ledger = customer.tally_ledger_name or customer.name
        await _close_tasks(db, request, TaskStatus.COMPLETED.value, None, now,
                           f"Linked to Tally ledger '{ledger}'.")
        db.add(AuditLog(
            tenant_id=tenant_id, actor_type="system", actor_id="customer_sync",
            action="registration.linked", entity_type="registration_request",
            entity_id=str(request.id),
            after_state={"customer_id": str(customer.id), "ledger": ledger},
        ))
    return len(rows)


async def _close_tasks(
    db: AsyncSession, request: RegistrationRequest, task_status: str,
    actor: uuid.UUID | None, now: datetime, note: str,
) -> None:
    tasks = (await db.execute(
        select(Task).where(Task.registration_request_id == request.id,
                           Task.status == TaskStatus.OPEN.value)
    )).scalars().all()
    for task in tasks:
        task.status = task_status
        task.acted_by = actor
        task.acted_at = now
        task.notes = f"{task.notes or ''}\n{note}".strip()


async def announce_outcomes(
    db: AsyncSession, *, tenant_id: uuid.UUID, wa_client: MetaWhatsAppClient | None
) -> int:
    """Tell shops whose registration was linked or declined, once. Only within WhatsApp's
    24h window (a free-form message); otherwise it's skipped and logged for staff to call.
    Never raises. Returns messages sent."""
    try:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
        use_tenant_texts(tenant.bot_text_overrides)
        rows = (await db.execute(
            select(RegistrationRequest, Customer)
            .outerjoin(Customer, Customer.id == RegistrationRequest.customer_id)
            .where(
                RegistrationRequest.tenant_id == tenant_id,
                RegistrationRequest.announced_at.is_(None),
                RegistrationRequest.status.in_(
                    (RegistrationStatus.REGISTERED.value, RegistrationStatus.DECLINED.value)
                ),
            )
        )).all()
        now = datetime.now(UTC)
        sent = 0
        for request, customer in rows:
            request.announced_at = now
            if request.status == RegistrationStatus.REGISTERED.value:
                name = (customer.name if customer else None) or request.shop_name or ""
                text = _say(request, "reg_done", name=name)
            else:
                text = _say(request, "reg_declined")
            reason = None
            in_window = (request.last_message_at is not None
                         and now - request.last_message_at <= REPLY_WINDOW)
            if wa_client is None or not tenant.wa_phone_number_id \
                    or not tenant.wa_access_token_enc:
                reason = "WhatsApp is not configured for this tenant"
            elif not in_window:
                reason = "The shop last wrote over 24h ago; WhatsApp needs a template"
            else:
                try:
                    await wa_client.send_text_message(
                        phone_number_id=tenant.wa_phone_number_id,
                        access_token=decrypt_secret(tenant.wa_access_token_enc),
                        to_phone=request.whatsapp_phone, body=text,
                    )
                    sent += 1
                except (WhatsAppAPIError, ValueError) as exc:
                    reason = str(exc)
            if reason:
                db.add(AuditLog(
                    tenant_id=tenant_id, actor_type="system", actor_id="registration",
                    action="registration.message_skipped", entity_type="registration_request",
                    entity_id=str(request.id),
                    after_state={"message": text, "reason": reason,
                                 "phone": request.whatsapp_phone},
                ))
        await db.commit()
        return sent
    except Exception as exc:  # pragma: no cover - defensive: never break the sync
        logger.warning("Registration messages failed: %s", exc)
        await db.rollback()
        return 0


async def list_requests(
    db: AsyncSession, *, tenant_id: uuid.UUID, status_filter: str | None
) -> list[RegistrationRequest]:
    stmt = select(RegistrationRequest).where(RegistrationRequest.tenant_id == tenant_id)
    if status_filter:
        stmt = stmt.where(RegistrationRequest.status == status_filter)
    return list((await db.execute(
        stmt.order_by(RegistrationRequest.created_at.desc()).limit(500)
    )).scalars().all())


async def decline_request(
    db: AsyncSession, *, actor: User, request_id: uuid.UUID, reason: str | None
) -> RegistrationRequest:
    request = (await db.execute(
        select(RegistrationRequest)
        .where(RegistrationRequest.id == request_id,
               RegistrationRequest.tenant_id == actor.tenant_id)
        .with_for_update()
    )).scalar_one_or_none()
    if request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Registration request not found")
    if request.status not in (RegistrationStatus.COLLECTING.value,
                              RegistrationStatus.PENDING.value):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"Request is already {request.status}")
    now = datetime.now(UTC)
    request.status = RegistrationStatus.DECLINED.value
    request.decided_by, request.decided_at = actor.id, now
    request.decline_reason = (reason or "").strip() or None
    request.announced_at = None
    await _close_tasks(db, request, TaskStatus.REJECTED.value, actor.id, now,
                       f"Declined by {actor.full_name}."
                       + (f" {request.decline_reason}" if request.decline_reason else ""))
    db.add(AuditLog(
        tenant_id=actor.tenant_id, actor_type="user", actor_id=str(actor.id),
        action="registration.declined", entity_type="registration_request",
        entity_id=str(request.id), after_state={"reason": request.decline_reason},
    ))
    await db.commit()
    return request
