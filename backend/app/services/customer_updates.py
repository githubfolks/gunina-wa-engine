"""WhatsApp messages to customers about their orders, sent by staff actions."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret
from app.integrations.whatsapp_client import MetaWhatsAppClient, WhatsAppAPIError
from app.models.audit import AuditLog
from app.models.catalog import Customer
from app.models.order import Conversation, Order
from app.models.tenant import Tenant
from app.services.bot_text import customer_language, t

logger = logging.getLogger(__name__)

# WhatsApp allows free-form messages only within 24h of the customer's last message.
CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)


async def send_order_update(
    db: AsyncSession,
    wa_client: MetaWhatsAppClient | None,
    *,
    order: Order,
    text_key: str,
    template_status: str,
) -> str:
    """Tell the customer about their order. Never raises.

    Within the 24h window the ``bot_text`` message ``text_key`` (placeholders ``{ref}`` and
    ``{total}``) is sent in the customer's language; outside it, the tenant's approved
    order-update template (params: order reference, ``template_status``). If neither is
    possible, or sending fails, an audit entry records it so staff can phone the customer.
    Returns "text", "template", "skipped" or "failed".
    """
    try:
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == order.tenant_id))
        ).scalar_one()
        customer = (
            await db.execute(select(Customer).where(Customer.id == order.customer_id))
        ).scalar_one()
        last_msg = (
            await db.execute(
                select(Conversation.last_customer_msg_at).where(
                    Conversation.tenant_id == tenant.id,
                    Conversation.customer_id == customer.id,
                )
            )
        ).scalar_one_or_none()
    except Exception as exc:  # pragma: no cover - defensive: never break the staff action
        logger.warning("Order update lookup failed: %s", exc)
        return "failed"

    text = t(
        text_key, customer_language(customer), ref=order.order_reference, total=order.total_amount
    )

    result, reason = "skipped", ""
    if customer.wa_opted_out_at is not None:
        reason = "Customer opted out of WhatsApp updates (replied STOP)"
    elif not customer.whatsapp_phone:
        reason = "Customer has no WhatsApp number (it moved to a new ledger in Tally)"
    elif wa_client is None or not tenant.wa_phone_number_id or not tenant.wa_access_token_enc:
        reason = "WhatsApp is not configured for this tenant"
    else:
        in_window = (
            last_msg is not None and datetime.now(UTC) - last_msg <= CUSTOMER_SERVICE_WINDOW
        )
        try:
            token = decrypt_secret(tenant.wa_access_token_enc)
            if in_window:
                await wa_client.send_text_message(
                    phone_number_id=tenant.wa_phone_number_id,
                    access_token=token,
                    to_phone=customer.whatsapp_phone,
                    body=text,
                )
                result = "text"
            elif tenant.wa_order_update_template:
                await wa_client.send_template_message(
                    phone_number_id=tenant.wa_phone_number_id,
                    access_token=token,
                    to_phone=customer.whatsapp_phone,
                    template_name=tenant.wa_order_update_template,
                    language_code=tenant.wa_template_language,
                    components=[
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": order.order_reference},
                                {"type": "text", "text": template_status},
                            ],
                        }
                    ],
                )
                result = "template"
            else:
                reason = (
                    "Customer last wrote over 24h ago and no order-update template is configured"
                )
        except (WhatsAppAPIError, ValueError) as exc:
            result, reason = "failed", str(exc)

    if result in ("skipped", "failed"):
        logger.warning(
            "Customer order update not delivered",
            extra={"extra_data": {"order": order.order_reference, "reason": reason}},
        )
        db.add(
            AuditLog(
                tenant_id=order.tenant_id,
                actor_type="system",
                actor_id="customer_updates",
                action=f"customer.order_update_{result}",
                entity_type="order",
                entity_id=str(order.id),
                after_state={"message": text, "reason": reason},
            )
        )
        await db.commit()
    return result
