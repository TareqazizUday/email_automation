from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import requests

from .email_types import InboundEmail
from .settings import Settings


@dataclass(frozen=True)
class ReplyDraft:
    reply_subject: str
    reply_body: str
    risk_flags: list[str]
    confidence: float = 0.0
    meeting_intent: bool = False
    needs_clarification: bool = False


_BENGALI_CHAR_RE = re.compile(r"[\u0980-\u09FF]")


def _get_secret_value_maybe(v: Any) -> str:
    """Return raw secret string from either SecretStr or plain str."""
    if v is None:
        return ""
    get = getattr(v, "get_secret_value", None)
    if callable(get):
        return str(get())
    return str(v)


def detect_language(text: str) -> Literal["bn", "en"]:
    if _BENGALI_CHAR_RE.search(text or ""):
        return "bn"
    return "en"


def _clean_json_from_model(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError("Could not find JSON object in model output")
    return match.group(0)


def _openai_chat_completion(*, settings: Settings, system_prompt: str, user_prompt: str) -> str:
    api_key = settings.LLM_API_KEY
    raw_key = _get_secret_value_maybe(api_key).strip() if api_key is not None else ""
    if not raw_key:
        # Fallback for setups where OPENAI_API_KEY is set in `.env` and LLM_API_KEY is empty.
        raw_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not raw_key:
        raise RuntimeError("LLM_API_KEY/OPENAI_API_KEY missing or empty.")

    endpoint = settings.LLM_ENDPOINT or "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {raw_key}",
        "Content-Type": "application/json",
    }

    payload: dict[str, Any] = {
        "model": settings.LLM_MODEL,
        "temperature": settings.LLM_TEMPERATURE,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
    }

    resp = requests.post(endpoint, headers=headers, json=payload, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"]


def generate_reply(*, settings: Settings, inbound: InboundEmail, relevance_breakdown: dict[str, Any]) -> ReplyDraft:
    # OpenAI-only: if key is missing/empty, fail loudly so it's obvious in the UI logs.
    lang = detect_language(inbound.body_text)
    language_text = "বাংলা" if lang == "bn" else "English"

    kb_context = relevance_breakdown.get("kb_context") or ""
    system_prompt = (
        "You write helpful email replies on behalf of the user. "
        "Output ONLY valid JSON with keys reply_subject, reply_body, risk_flags, confidence, meeting_intent, needs_clarification. "
        "Do not wrap in markdown. Keep reply_body <= 900 characters. "
        "Do not invent URLs, phone numbers, or policies. If unclear, ask a question. "
        "Ground your answer in the provided KnowledgeBase context when available. "
        f"Language must be {language_text}."
    )

    user_prompt = (
        "Generate an appropriate reply.\n\n"
        f"From: {inbound.from_email or ''}\n"
        f"Subject: {inbound.subject}\n"
        f"RelevantSignals: {json.dumps(relevance_breakdown, ensure_ascii=False)}\n\n"
        f"KnowledgeBase:\n{kb_context}\n\n"
        f"EmailBody:\n{(inbound.body_text or '')[:6000]}\n\n"
        "Return JSON only."
    )

    raw = _openai_chat_completion(settings=settings, system_prompt=system_prompt, user_prompt=user_prompt)

    cleaned = _clean_json_from_model(raw)
    data = json.loads(cleaned)

    reply_subject = str(data.get("reply_subject") or "").strip()
    reply_body = str(data.get("reply_body") or "").strip()
    risk_flags = list(data.get("risk_flags") or [])
    try:
        confidence = float(data.get("confidence") or 0.0)
    except Exception:
        confidence = 0.0
    meeting_intent = bool(data.get("meeting_intent") or False)
    needs_clarification = bool(data.get("needs_clarification") or False)

    if not reply_subject or not reply_body:
        raise ValueError("LLM returned empty reply_subject or reply_body")

    return ReplyDraft(
        reply_subject=reply_subject,
        reply_body=reply_body,
        risk_flags=risk_flags,
        confidence=confidence,
        meeting_intent=meeting_intent,
        needs_clarification=needs_clarification,
    )

