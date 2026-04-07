from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class InboundEmail:
    gmail_message_id: str
    gmail_thread_id: Optional[str]
    from_email: Optional[str]
    subject: str
    message_id: Optional[str]  # RFC Message-ID header
    body_text: str
    snippet: Optional[str] = None

