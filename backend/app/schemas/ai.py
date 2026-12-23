from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, Field


class CustomerIntent(StrEnum):
    PLACE_ORDER = "place_order"
    CONFIRM_ORDER = "confirm_order"
    CANCEL_ORDER = "cancel_order"
    PRICE_INQUIRY = "price_inquiry"
    POLICY_INQUIRY = "policy_inquiry"
    ORDER_STATUS = "order_status"
    UNCLEAR = "unclear"


class ExtractedLineItem(BaseModel):
    raw_item_name: str = Field(..., min_length=1, max_length=255)
    quantity: Decimal = Field(..., gt=Decimal("0"))
    unit: str | None = Field(default=None, max_length=32)


class AIExtractionResult(BaseModel):
    """Strict schema returned by Gemini Vision/LLM. Never includes trusted prices/totals."""

    intent: CustomerIntent
    items: list[ExtractedLineItem] = Field(default_factory=list)
    query_text: str | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    clarification_needed: str | None = None
