from __future__ import annotations

import imaplib
import re
import socket
import ssl
from email.utils import parsedate_to_datetime
from typing import Any, Optional

from .email_parser import (
    decode_mime_words,
    extract_body_text_from_rfc822_bytes,
    extract_from_address,
)
from .email_types import InboundEmail
from .llm_agent import _get_secret_value_maybe
from .settings import Settings


def effective_imap_host(settings: Settings) -> str:
    """
    Resolve IMAP server hostname.

    Common mistakes we correct:
    - IMAP host left identical to SMTP host (outgoing server pasted for incoming)
    - IMAP host set to smtp.domain — rewrite to imap.domain
    """
    h = (settings.IMAP_HOST or "").strip()
    sh = (settings.SMTP_HOST or "").strip()
    if h:
        if sh and h.lower() == sh.lower():
            h = ""
        elif h.lower().startswith("smtp."):
            h = "imap." + h[len("smtp.") :]
    if h:
        return h
    if sh.startswith("smtp."):
        return "imap." + sh[len("smtp.") :]
    return ""


def imap_username(settings: Settings) -> str:
    return (settings.IMAP_USERNAME or settings.SMTP_USERNAME or "").strip()


def imap_password(settings: Settings) -> str:
    # Do not use `if settings.IMAP_PASSWORD` — empty SecretStr is truthy in some cases;
    # fall through to SMTP_PASSWORD when IMAP password is unset or blank.
    if settings.IMAP_PASSWORD is not None:
        v = _get_secret_value_maybe(settings.IMAP_PASSWORD).strip()
        if v:
            return v
    if settings.SMTP_PASSWORD is not None:
        return _get_secret_value_maybe(settings.SMTP_PASSWORD).strip()
    return ""


def imap_inbox_ready(settings: Settings) -> bool:
    return bool(effective_imap_host(settings) and imap_username(settings) and imap_password(settings))


def _imap_ssl_context(settings: Settings) -> ssl.SSLContext:
    if settings.IMAP_VERIFY_TLS:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _tls_verify_name(settings: Settings, host: str) -> str:
    return (
        (settings.IMAP_TLS_SERVERNAME or "").strip()
        or (settings.SMTP_TLS_SERVERNAME or "").strip()
        or host
    )


class _IMAP4_TLS(imaplib.IMAP4):
    """IMAP4 over TLS with a custom certificate hostname (StackCP-style aliases)."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        ssl_context: ssl.SSLContext,
        server_hostname: str,
        timeout: float | None = 30,
    ) -> None:
        self._ssl_context = ssl_context
        self._tls_server_hostname = server_hostname
        imaplib.IMAP4.__init__(self, host, port, timeout)

    def _create_socket(self, timeout: float | None) -> ssl.SSLSocket:
        sock = socket.create_connection((self.host, self.port), timeout)
        return self._ssl_context.wrap_socket(sock, server_hostname=self._tls_server_hostname)


_FLAG_SEEN = re.compile(br"\\Seen", re.I)


def _internal_ms_from_header(date_header: str) -> int:
    if not date_header:
        return 0
    try:
        dt = parsedate_to_datetime(decode_mime_words(date_header))
        if dt is None:
            return 0
        if dt.tzinfo is None:
            return int(dt.timestamp() * 1000)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _first_tuple_payload(data: list[Any]) -> Optional[bytes]:
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


class ImapMailbox:
    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings

    def _connect(self) -> imaplib.IMAP4:
        host = effective_imap_host(self._settings)
        if not host:
            raise RuntimeError("IMAP host is not configured (set IMAP_HOST or SMTP_HOST smtp.*).")
        port = int(self._settings.IMAP_PORT or 993) or 993
        user = imap_username(self._settings)
        pw = imap_password(self._settings)
        if not user or not pw:
            raise RuntimeError("IMAP username/password missing (use SMTP credentials or set IMAP_*).")

        ctx = _imap_ssl_context(self._settings)
        tls_name = _tls_verify_name(self._settings, host)
        imap = _IMAP4_TLS(host, port, ssl_context=ctx, server_hostname=tls_name, timeout=30)
        imap.login(user, pw)
        return imap

    def list_inbox_summaries(self, *, max_threads: int = 40) -> list[dict[str, Any]]:
        mailbox = (self._settings.IMAP_MAILBOX or "INBOX").strip() or "INBOX"
        imap = self._connect()
        try:
            typ, _ = imap.select(mailbox, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"IMAP SELECT {mailbox!r} failed: {typ}")

            typ, data = imap.uid("search", None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return []
            uids = [int(x) for x in data[0].split() if x.isdigit()]
            uids.sort(reverse=True)
            uids = uids[: max(1, max_threads)]

            out: list[dict[str, Any]] = []
            for uid in uids:
                typ, msgdata = imap.uid(
                    "fetch",
                    str(uid),
                    "(FLAGS BODY.PEEK[HEADER])",
                )
                if typ != "OK" or not msgdata:
                    continue
                raw = _extract_fetch_bytes(msgdata)
                if not raw:
                    continue
                flags_b = _extract_flags_blob(msgdata)
                unread = not bool(flags_b and _FLAG_SEEN.search(flags_b))
                subj, from_h, date_h, _mid = _parse_headers(raw)
                snippet = ""
                out.append(
                    {
                        "thread_id": str(uid),
                        "message_id": str(uid),
                        "subject": subj or "(no subject)",
                        "from": from_h or "",
                        "snippet": snippet,
                        "internal_date": _internal_ms_from_header(date_h),
                        "unread": unread,
                    }
                )
            return out
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    def list_unseen_uids(self, *, max_ids: int = 25) -> list[int]:
        mailbox = (self._settings.IMAP_MAILBOX or "INBOX").strip() or "INBOX"
        imap = self._connect()
        try:
            typ, _ = imap.select(mailbox, readonly=True)
            if typ != "OK":
                return []
            typ, data = imap.uid("search", None, "UNSEEN")
            if typ != "OK" or not data or not data[0]:
                return []
            uids = [int(x) for x in data[0].split() if x.isdigit()]
            uids.sort(reverse=True)
            return uids[: max(1, max_ids)]
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    def inbound_email_from_uid(self, uid: int) -> InboundEmail:
        raw = self.get_message_raw_by_uid(uid)
        from email import message_from_bytes

        msg = message_from_bytes(raw)
        from_h = decode_mime_words(msg.get("From", ""))
        subj = decode_mime_words(msg.get("Subject", ""))
        rfc_mid = (msg.get("Message-ID") or "").strip()
        body = extract_body_text_from_rfc822_bytes(raw)
        snippet = (body[:240] + "…") if len(body) > 240 else body
        fe = extract_from_address(from_h) or (from_h.strip() or None)
        return InboundEmail(
            gmail_message_id=str(uid),
            gmail_thread_id=None,
            from_email=fe,
            subject=subj,
            message_id=rfc_mid or None,
            body_text=body,
            snippet=snippet or None,
        )

    def get_message_raw_by_uid(self, uid: int) -> bytes:
        mailbox = (self._settings.IMAP_MAILBOX or "INBOX").strip() or "INBOX"
        imap = self._connect()
        try:
            typ, _ = imap.select(mailbox, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"IMAP SELECT {mailbox!r} failed: {typ}")
            typ, msgdata = imap.uid("fetch", str(uid), "(RFC822)")
            if typ != "OK" or not msgdata:
                raise RuntimeError("IMAP fetch failed.")
            raw = _first_tuple_payload(msgdata)
            if not raw:
                raise RuntimeError("Empty IMAP message payload.")
            return raw
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    def mark_seen(self, *, uid: int) -> None:
        mailbox = (self._settings.IMAP_MAILBOX or "INBOX").strip() or "INBOX"
        imap = self._connect()
        try:
            typ, _ = imap.select(mailbox, readonly=False)
            if typ != "OK":
                return
            imap.uid("store", str(uid), "+FLAGS", r"(\Seen)")
        finally:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    def get_thread_for_ui(self, *, uid: int) -> dict[str, Any]:
        raw = self.get_message_raw_by_uid(uid)
        # Do not mark \\Seen here. Gmail API preview doesn't mark read; the worker marks read after
        # processing. If we marked seen on open, IMAP UNSEEN would empty and automation would skip
        # the message — same mailbox would show in the dashboard but never auto-reply.
        from email import message_from_bytes

        msg = message_from_bytes(raw)
        subj = decode_mime_words(msg.get("Subject", ""))
        from_h = decode_mime_words(msg.get("From", ""))
        to_h = decode_mime_words(msg.get("To", ""))
        date_h = msg.get("Date") or ""
        mid = (msg.get("Message-ID") or "").strip()
        body = extract_body_text_from_rfc822_bytes(raw)
        from_email = (extract_from_address(from_h) or "").lower()
        my_addr = (self._settings.outbound_from_email() or imap_username(self._settings)).strip().lower()
        is_from_me = bool(my_addr and from_email == my_addr)

        internal_ms = _internal_ms_from_header(date_h)
        tid = str(uid)
        return {
            "thread_id": tid,
            "messages": [
                {
                    "id": tid,
                    "internal_date": internal_ms,
                    "subject": subj,
                    "from": from_h,
                    "from_email": from_email,
                    "to": to_h,
                    "date_header": date_h,
                    "snippet": "",
                    "body_text": body,
                    "is_from_me": is_from_me,
                    "label_ids": [],
                    "message_id_header": mid,
                }
            ],
        }


def _parse_headers(header_bytes: bytes) -> tuple[str, str, str, str]:
    from email import message_from_bytes

    msg = message_from_bytes(header_bytes + b"\n\n")
    subj = decode_mime_words(msg.get("Subject", ""))
    from_h = decode_mime_words(msg.get("From", ""))
    date_h = decode_mime_words(msg.get("Date", ""))
    mid = (msg.get("Message-ID") or "").strip()
    return subj, from_h, date_h, mid


def _extract_fetch_bytes(msgdata: list[Any]) -> Optional[bytes]:
    # Typical: [(b'123 (FLAGS (\\Seen) BODY[HEADER] {1234}', b'...header bytes...'), b')')]
    for part in msgdata:
        if isinstance(part, tuple) and len(part) >= 2:
            if isinstance(part[1], (bytes, bytearray)):
                return bytes(part[1])
    return None


def _extract_flags_blob(msgdata: list[Any]) -> bytes:
    for part in msgdata:
        if isinstance(part, bytes):
            return part
        if isinstance(part, tuple) and part and isinstance(part[0], bytes):
            return part[0]
    return b""
