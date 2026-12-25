"""GST identifiers as Tally exports them, cleaned for printing on bill copies."""

import re

# 2-digit state code, 10-character PAN, entity number, "Z" (by default), check character.
_GSTIN = re.compile(r"^[0-9]{2}[A-Z0-9]{13}$")
_HSN = re.compile(r"^[0-9]{4,8}$")


def normalize_gstin(raw: str | None) -> str | None:
    """Uppercased GSTIN without spaces, or None if it isn't one (blank, "Unregistered")."""
    value = re.sub(r"\s+", "", raw or "").upper()
    return value if _GSTIN.match(value) else None


def normalize_hsn(raw: str | None) -> str | None:
    """HSN or SAC code (4 to 8 digits), or None."""
    value = re.sub(r"[\s.]+", "", raw or "")
    return value if _HSN.match(value) else None
