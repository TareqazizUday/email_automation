from __future__ import annotations

import base64
import os
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Any, Optional

from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .email_parser import extract_body_text_from_gmail_message, extract_from_address, extract_headers
from .email_types import InboundEmail
from .settings import Settings


def _b64url_encode_no_pad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


class GmailClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._service: Any = None

    def ensure_service(self) -> Any:
        if self._service is not None:
            return self._service

        scopes = self._settings.gmail_scopes()
        token_path = self._settings.GOOGLE_TOKEN_FILE
        client_secret_path = self._settings.GOOGLE_CLIENT_SECRET_FILE

        creds: Optional[Credentials] = None
        if os.path.exists(token_path):
            creds = Credentials.from_authorized_user_file(token_path, scopes=scopes)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not os.path.exists(client_secret_path):
                    raise FileNotFoundError(
                        f"Google client secret file not found: {client_secret_path}. "
                        "Download from Google Cloud Console."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(client_secret_path, scopes=scopes)
                creds = flow.run_local_server(port=0)

            os.makedirs(os.path.dirname(token_path), exist_ok=True)
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())

        self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def list_unread_message_ids(self, *, max_results: int) -> list[str]:
        service = self.ensure_service()

        q_parts: list[str] = []
        if self._settings.GMAIL_QUERY_UNREAD_ONLY:
            q_parts.append("is:unread")
        q = " ".join(q_parts).strip() or None

        label_ids = [x.strip() for x in self._settings.GMAIL_QUERY_LABELS.split(",") if x.strip()]
        resp = (
            service.users()
            .messages()
            .list(
                userId="me",
                q=q,
                labelIds=label_ids or None,
                maxResults=max_results,
            )
            .execute()
        )
        messages = resp.get("messages") or []
        ids = [m["id"] for m in messages if "id" in m]
        if len(ids) <= 1:
            return ids
        # `messages.list` is usually newest-first, but sort by `internalDate` so "recent" is unambiguous.
        scored: list[tuple[int, str]] = []
        for mid in ids:
            m = (
                service.users()
                .messages()
                .get(userId="me", id=mid, format="minimal")
                .execute()
            )
            internal = int(m.get("internalDate") or 0)
            scored.append((internal, mid))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [mid for _, mid in scored]

    def list_inbox_thread_summaries(self, *, max_threads: int = 40, max_list_fetch: int = 80) -> list[dict[str, Any]]:
        """
        Recent inbox threads for the UI: one row per thread (latest activity first among listed messages).
        Uses messages.list (newest first) and dedupes by threadId.
        """
        service = self.ensure_service()
        label_ids = [x.strip() for x in self._settings.GMAIL_QUERY_LABELS.split(",") if x.strip()] or ["INBOX"]
        resp = (
            service.users()
            .messages()
            .list(userId="me", labelIds=label_ids, maxResults=max_list_fetch)
            .execute()
        )
        raw = resp.get("messages") or []
        seen_threads: set[str] = set()
        picked: list[tuple[str, str]] = []
        for m in raw:
            tid = m.get("threadId")
            mid = m.get("id")
            if not tid or not mid:
                continue
            if tid in seen_threads:
                continue
            seen_threads.add(tid)
            picked.append((tid, mid))
            if len(picked) >= max_threads:
                break

        summaries: list[dict[str, Any]] = []
        for tid, mid in picked:
            msg = service.users().messages().get(userId="me", id=mid, format="full").execute()
            headers = extract_headers(msg)
            summaries.append(
                {
                    "thread_id": tid,
                    "message_id": mid,
                    "subject": headers.get("subject") or "(no subject)",
                    "from": headers.get("from") or "",
                    "snippet": msg.get("snippet") or "",
                    "internal_date": int(msg.get("internalDate") or 0),
                }
            )
        summaries.sort(key=lambda x: x["internal_date"], reverse=True)
        return summaries

    def get_thread_for_ui(self, thread_id: str) -> dict[str, Any]:
        """Full thread for UI: all messages in chronological order with body text."""
        service = self.ensure_service()
        thr = (
            service.users()
            .threads()
            .get(userId="me", id=thread_id, format="full")
            .execute()
        )
        messages = thr.get("messages") or []
        my_addr = (self._settings.GMAIL_ADDRESS or "").strip().lower()

        out: list[dict[str, Any]] = []
        for m in sorted(messages, key=lambda x: int(x.get("internalDate") or 0)):
            mid = m.get("id")
            if not mid:
                continue
            payload = m.get("payload") or {}
            headers = extract_headers(m)
            from_header = headers.get("from") or ""
            from_addr = (extract_from_address(from_header) or "").lower()
            label_ids = m.get("labelIds") or []
            is_from_me = "SENT" in label_ids or (bool(my_addr) and from_addr == my_addr)
            body_text = extract_body_text_from_gmail_message(payload)
            out.append(
                {
                    "id": mid,
                    "internal_date": int(m.get("internalDate") or 0),
                    "subject": headers.get("subject") or "",
                    "from": from_header,
                    "from_email": from_addr,
                    "to": headers.get("to") or "",
                    "date_header": headers.get("date") or "",
                    "snippet": m.get("snippet") or "",
                    "body_text": body_text,
                    "is_from_me": is_from_me,
                    "label_ids": label_ids,
                }
            )

        return {"thread_id": thread_id, "messages": out}

    def get_message(self, gmail_message_id: str) -> InboundEmail:
        service = self.ensure_service()
        msg = service.users().messages().get(userId="me", id=gmail_message_id, format="full").execute()

        payload = msg.get("payload") or {}
        headers = extract_headers(msg)

        from_header = headers.get("from") or ""
        subject = headers.get("subject") or ""
        message_id = headers.get("message-id")
        thread_id = msg.get("threadId")
        snippet = msg.get("snippet")

        body_text = extract_body_text_from_gmail_message(payload=payload)
        # Prefer a clean email addr; fallback to raw header for display/backfill.
        from_email = extract_from_address(from_header) or (from_header.strip() or None)

        return InboundEmail(
            gmail_message_id=gmail_message_id,
            gmail_thread_id=thread_id,
            from_email=from_email,
            subject=subject,
            message_id=message_id,
            body_text=body_text,
            snippet=snippet,
        )

    def get_message_from_and_subject(self, gmail_message_id: str) -> tuple[Optional[str], str]:
        """Lightweight header fetch for queue/backfill."""
        service = self.ensure_service()
        msg = service.users().messages().get(userId="me", id=gmail_message_id, format="full").execute()
        headers = extract_headers(msg)
        from_header = (headers.get("from") or "").strip()
        from_email = extract_from_address(from_header) or (from_header or None)
        subject = (headers.get("subject") or "").strip()
        return from_email, subject

    def mark_as_read(self, *, gmail_message_id: str) -> None:
        service = self.ensure_service()
        service.users().messages().modify(
            userId="me",
            id=gmail_message_id,
            body={"removeLabelIds": ["UNREAD"]},
        ).execute()

    def send_message_raw(
        self,
        *,
        raw_email_b64url: str,
        thread_id: Optional[str],
    ) -> str:
        service = self.ensure_service()
        body: dict[str, Any] = {"raw": raw_email_b64url}
        if thread_id:
            body["threadId"] = thread_id
        resp = service.users().messages().send(userId="me", body=body).execute()
        # resp usually contains "id"
        return resp.get("id") or ""

    def create_draft_raw(
        self,
        *,
        raw_email_b64url: str,
        thread_id: Optional[str],
    ) -> str:
        service = self.ensure_service()
        message: dict[str, Any] = {"raw": raw_email_b64url}
        if thread_id:
            message["threadId"] = thread_id
        resp = service.users().drafts().create(userId="me", body={"message": message}).execute()
        return resp.get("id") or ""


def compose_reply_email(
    *,
    settings: Settings,
    inbound: InboundEmail,
    reply_subject: str,
    reply_body: str,
) -> tuple[EmailMessage, str]:
    to_addr = parseaddr(inbound.from_email or "")[1]
    if not to_addr:
        raise ValueError("Missing inbound sender email address; cannot reply.")

    msg = EmailMessage()
    msg["From"] = settings.outbound_from_email()
    msg["To"] = to_addr
    msg["Subject"] = reply_subject
    msg["Date"] = formatdate(localtime=True)
    from_addr = settings.outbound_from_email()
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@")[-1] if "@" in from_addr else None)

    if settings.REPLY_MODE != "draft":
        # For threading: use original RFC Message-ID when available.
        if inbound.message_id:
            msg["In-Reply-To"] = inbound.message_id
            msg["References"] = inbound.message_id

    msg.set_content(reply_body)
    raw_bytes = msg.as_bytes()
    return msg, _b64url_encode_no_pad(raw_bytes)

