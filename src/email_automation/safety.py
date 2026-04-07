from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .email_types import InboundEmail
from .llm_agent import ReplyDraft
from .settings import Settings
from .state_store import StateStore


@dataclass(frozen=True)
class SafetyDecision:
    perform_send: bool
    perform_draft: bool
    queued: bool
    blocked_reason: Optional[str]
    flags: list[str]


def evaluate_safety(
    *,
    settings: Settings,
    state_store: StateStore,
    inbound: InboundEmail,
    reply: ReplyDraft,
    message_key: str,
) -> SafetyDecision:
    _ = settings
    _ = state_store
    _ = inbound
    _ = reply
    _ = message_key
    return SafetyDecision(
        perform_send=True,
        perform_draft=False,
        queued=False,
        blocked_reason=None,
        flags=[],
    )

