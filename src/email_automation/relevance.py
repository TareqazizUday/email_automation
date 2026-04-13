from __future__ import annotations

import re
from typing import Any

from .email_types import InboundEmail
from .settings import Settings


def is_website_related(_email: InboundEmail, _settings: Settings) -> tuple[bool, dict[str, Any]]:
    """
    Heuristic relevance router.

    Returns (relevant, breakdown) where breakdown is used for logging/LLM grounding.
    """
    email = _email
    settings = _settings

    subject = (email.subject or "").strip()
    body = (email.body_text or "").strip()
    from_email = (email.from_email or "").strip().lower()

    text = f"{subject}\n{body}".lower()

    matches: list[str] = []
    score = 0

    # Reply threads (Re: …) — likely a conversation to continue; same idea as Gmail thread replies.
    subj_for_re = (subject or "").strip()
    if re.match(r"(?i)^re\s*:", subj_for_re):
        score += 1
        matches.append("reply_thread")

    # Sender domain checks.
    sender_domain = ""
    if "@" in from_email:
        sender_domain = from_email.split("@")[-1].strip().lower()

    if sender_domain:
        if sender_domain in settings.sender_blocklist():
            return False, {
                "relevant": False,
                "score": -100,
                "threshold": settings.RELEVANCE_THRESHOLD,
                "matches": ["sender_blocklisted"],
                "sender_domain": sender_domain,
            }
        if sender_domain in settings.sender_allowlist():
            score += 3
            matches.append("sender_allowlisted")

    # Brand/domain tokens: strong signal.
    for tok in settings.brand_tokens():
        if tok and tok in text:
            score += 3
            matches.append(f"brand_token:{tok}")

    # Keyword matches (medium signal).
    for kw in settings.service_keywords():
        if not kw:
            continue
        if kw in text:
            score += 1
            matches.append(f"kw:{kw}")

    # Meeting intent hints (boost).
    if re.search(r"\b(meet|meeting|schedule|appointment|calendar|call|zoom|google meet)\b", text):
        score += 1
        matches.append("meeting_intent_hint")
    if re.search(r"(মিটিং|মিট|মিট করবে|সময়|কল|ক্যালেন্ডার|অ্যাপয়েন্টমেন্ট)", text):
        score += 1
        matches.append("meeting_intent_hint_bn")

    threshold = int(settings.RELEVANCE_THRESHOLD or 0)
    relevant = score >= threshold

    breakdown: dict[str, Any] = {
        "relevant": relevant,
        "score": score,
        "threshold": threshold,
        "matches": matches[:50],
        "from_email": from_email,
        "sender_domain": sender_domain,
    }
    return relevant, breakdown
