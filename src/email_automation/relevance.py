from __future__ import annotations

from typing import Any

from .email_types import InboundEmail
from .settings import Settings


def is_website_related(_email: InboundEmail, _settings: Settings) -> tuple[bool, dict[str, Any]]:
    # Open flow: every recent unread email is considered relevant.
    breakdown: dict[str, Any] = {
        "relevant": True,
        "score": 1,
        "threshold": 1,
        "matches": ["all_recent_mail"],
    }
    return True, breakdown
