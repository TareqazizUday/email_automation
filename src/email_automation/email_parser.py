from __future__ import annotations

import base64
import html
import re
from email.header import decode_header
from email.message import EmailMessage
from email import message_from_bytes
from email.utils import parseaddr
from typing import Any, Optional


def decode_mime_words(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for frag, charset in decode_header(value):
        if isinstance(frag, bytes):
            parts.append(frag.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(frag)
    return "".join(parts).strip()


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WS_RE = re.compile(r"\s+")


def html_to_text(html_str: str) -> str:
    text = _HTML_TAG_RE.sub(" ", html_str or "")
    text = html.unescape(text)
    text = _MULTI_WS_RE.sub(" ", text).strip()
    return text


def decode_base64url(data: str) -> bytes:
    # Gmail uses base64url (with - and _), padding may be missing.
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def extract_body_text_from_gmail_message(payload: dict[str, Any]) -> str:
    """
    Best-effort body extraction:
    - Prefer text/plain parts
    - Fallback to HTML -> text
    - Ignore attachments
    """

    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime_type = part.get("mimeType") or ""
        filename = part.get("filename") or ""
        body = part.get("body") or {}
        headers = part.get("headers") or []

        if filename:
            return

        if part.get("parts"):
            for sub in part["parts"]:
                walk(sub)
            return

        data = body.get("data")
        if not data:
            return

        try:
            raw = decode_base64url(data)
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            return

        if mime_type == "text/plain":
            plain_parts.append(text)
        elif mime_type == "text/html":
            html_parts.append(text)

    walk(payload)

    if plain_parts:
        return "\n".join(p.strip() for p in plain_parts if p.strip())
    if html_parts:
        return "\n".join(html_to_text(h) for h in html_parts if h.strip())
    return ""


def extract_headers(message_obj: dict[str, Any]) -> dict[str, Optional[str]]:
    headers = message_obj.get("payload", {}).get("headers", []) or []
    out: dict[str, Optional[str]] = {}
    for h in headers:
        name = (h.get("name") or "").lower()
        value = h.get("value")
        if not name:
            continue
        out[name] = decode_mime_words(value)
    return out


def extract_from_address(from_header: Optional[str]) -> Optional[str]:
    if not from_header:
        return None
    _, addr = parseaddr(from_header)
    return addr or None


def extract_body_text_from_rfc822_bytes(raw: bytes) -> str:
    """Plain/HTML body from a full RFC822 message (IMAP FETCH RFC822)."""
    msg = message_from_bytes(raw)
    return extract_body_text_from_email_message(msg)


def extract_body_text_from_email_message(msg: EmailMessage) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get_content_maintype() == "multipart":
                continue
            if ctype == "text/plain":
                try:
                    raw = part.get_payload(decode=True)
                    if raw:
                        plain_parts.append(raw.decode(part.get_content_charset() or "utf-8", errors="replace"))
                except Exception:
                    pass
            elif ctype == "text/html":
                try:
                    raw = part.get_payload(decode=True)
                    if raw:
                        html_parts.append(raw.decode(part.get_content_charset() or "utf-8", errors="replace"))
                except Exception:
                    pass
    else:
        ctype = msg.get_content_type()
        try:
            raw = msg.get_payload(decode=True)
            if raw:
                text = raw.decode(msg.get_content_charset() or "utf-8", errors="replace")
                if ctype == "text/html":
                    html_parts.append(text)
                else:
                    plain_parts.append(text)
        except Exception:
            pass

    if plain_parts:
        return "\n".join(p.strip() for p in plain_parts if p.strip())
    if html_parts:
        return "\n".join(html_to_text(h) for h in html_parts if h.strip())
    return ""

