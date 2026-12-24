import re

from app.core.config import get_settings

_NON_DIGITS = re.compile(r"\D")


def normalize_phone(raw: str | None, *, default_country_code: str | None = None) -> str:
    """Normalize a phone number to WhatsApp's wire format: country code + number, digits only.

    Meta sends senders as e.g. ``919876543210``; Tally ledgers usually store ``9876543210``,
    ``09876543210`` or ``+91 98765 43210``. All of these must normalize to the same value so
    customer lookups match.
    """
    if not raw:
        return ""
    digits = _NON_DIGITS.sub("", raw)
    if digits.startswith("00"):
        # International dialling prefix (00 91 98765...)
        return digits[2:]

    cc = default_country_code or get_settings().default_phone_country_code
    if len(digits) == 11 and digits.startswith("0"):
        # Domestic trunk prefix (0 98765 43210)
        digits = digits[1:]
    if len(digits) == 10:
        return f"{cc}{digits}"
    return digits
