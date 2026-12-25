import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.phone import normalize_phone
from app.models.catalog import Customer
from app.models.tenant import User, UserRole


def is_dealer(user: User) -> bool:
    return user.role == UserRole.DEALER.value


async def dealer_customer_ids(db: AsyncSession, dealer: User) -> list[uuid.UUID]:
    """Customer rows a dealer user may see: those whose WhatsApp number is the dealer's phone."""
    dealer_phone = normalize_phone(dealer.phone)
    if not dealer_phone:
        return []
    customers = (
        await db.execute(select(Customer).where(Customer.tenant_id == dealer.tenant_id))
    ).scalars().all()
    return [
        c.id
        for c in customers
        if c.whatsapp_phone and normalize_phone(c.whatsapp_phone) == dealer_phone
    ]
