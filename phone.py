"""WhatsApp phone numbers: international format, digits only (what the Cloud API expects in ``to``)."""

import re
from typing import Optional

from app.plugins.meta_whatsapp.dialing import international_digits

_SEPARATORS = re.compile(r"[\s().\-/]")


def normalize_phone(raw: Optional[str], default_country_code: str) -> Optional[str]:
    """``+39 333 123 4567`` / ``0039...`` / ``333...`` (national, default country) -> ``393331234567``; None if invalid."""
    text = _SEPARATORS.sub("", str(raw or "").strip())
    if not text:
        return None
    if text.startswith("+"):
        digits = text[1:]
    elif text.startswith("00"):
        digits = text[2:]
    elif default_country_code and text.isdigit():
        digits = international_digits(text, default_country_code)
    else:
        return None  # a national number cannot be completed without a country
    if not digits.isdigit() or not 8 <= len(digits) <= 15 or digits.startswith("0"):
        return None
    return digits


def mask_phone(phone: Optional[str]) -> str:
    """For pages and logs: only the last digits stay readable."""
    if not phone:
        return ""
    return "•" * max(len(phone) - 3, 0) + phone[-3:]
