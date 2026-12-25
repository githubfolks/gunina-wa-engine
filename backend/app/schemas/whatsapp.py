from pydantic import BaseModel, Field


class NormalizedInboundMessage(BaseModel):
    meta_message_id: str
    sender_phone: str
    message_type: str
    text_body: str | None = None
    media_id: str | None = None
    media_mime_type: str | None = None
    caption: str | None = None
    interactive_reply_id: str | None = None


class WebhookAckResponse(BaseModel):
    status: str
    accepted: int
    duplicates: int
    ignored: int


class TenantWhatsAppConfigUpdate(BaseModel):
    wa_phone_number_id: str = Field(..., min_length=5, max_length=64)
    wa_access_token: str = Field(..., min_length=10)
    wa_app_secret: str = Field(..., min_length=10)
    wa_verify_token: str = Field(..., min_length=8, max_length=128)


class TenantWhatsAppConfigRead(BaseModel):
    tenant_slug: str
    wa_phone_number_id: str | None
    has_access_token: bool
    has_app_secret: bool
    has_verify_token: bool
    order_update_template: str | None = None
    template_language: str = "en"
    hinglish_template: str | None = None
    hinglish_template_language: str = "hi"


class TenantWhatsAppTemplatesUpdate(BaseModel):
    """Meta-approved template used for order updates outside the 24h reply window.

    Its body must take two parameters: {{1}} order reference, {{2}} status text."""

    order_update_template: str | None = Field(
        default=None, min_length=1, max_length=512, pattern=r"^[a-z0-9_]+$"
    )
    template_language: str = Field(default="en", min_length=2, max_length=16)
    # Optional: the same template registered in Hinglish, for customers who reply in
    # Hinglish (same two parameters). Omitted: left unchanged.
    hinglish_template: str | None = Field(
        default=None, min_length=1, max_length=512, pattern=r"^[a-z0-9_]+$"
    )
    hinglish_template_language: str = Field(default="hi", min_length=2, max_length=16)
