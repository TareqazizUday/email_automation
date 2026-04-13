from __future__ import annotations

import json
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
    # Safety goal: allow auto-send only for low-risk, clearly relevant replies.
    # Everything uncertain is queued (visible in Dashboard queue).

    flags: list[str] = []

    from_email = (inbound.from_email or "").strip().lower()
    sender_domain = from_email.split("@")[-1] if "@" in from_email else ""
    if sender_domain and sender_domain in settings.sender_blocklist():
        flags.append("sender_blocklisted")

    # If model marked risks, treat as queue-worthy.
    for rf in (reply.risk_flags or [])[:25]:
        s = str(rf).strip()
        if s:
            flags.append(f"llm_flag:{s}")

    # meeting_intent is informational only — do not force queue; the model can set risk_flags instead.
    # (Queueing every scheduling mention blocked auto-send for many legitimate threads.)

    # Basic reply sanity checks.
    body = (reply.reply_body or "").strip()
    subj = (reply.reply_subject or "").strip()
    if not subj:
        flags.append("empty_subject")
    if not body:
        flags.append("empty_body")
    if len(body) > 1200:
        flags.append("reply_too_long")

    # If we have any flags, queue it instead of sending.
    if flags:
        reason = "risk_or_uncertainty"
        try:
            snippet = body[:280]
            state_store.add_pending_item(
                message_id=message_key,
                from_email=inbound.from_email,
                subject=inbound.subject,
                reply_subject=subj or "(missing subject)",
                reply_body_snippet=snippet,
                flags_json=json.dumps(flags, ensure_ascii=False),
                reason=reason,
            )
        except Exception:
            # If queue write fails, fall back to blocking send.
            pass
        return SafetyDecision(
            perform_send=False,
            perform_draft=True if settings.REPLY_MODE in {"draft", "both"} else False,
            queued=True,
            blocked_reason=reason,
            flags=flags,
        )

    # No flags -> follow REPLY_MODE
    perform_send = settings.REPLY_MODE in {"send", "both"}
    perform_draft = settings.REPLY_MODE in {"draft", "both"}
    return SafetyDecision(
        perform_send=perform_send,
        perform_draft=perform_draft,
        queued=False,
        blocked_reason=None,
        flags=[],
    )

