from __future__ import annotations

import logging
from dataclasses import dataclass

from .email_types import InboundEmail
from .gmail_client import GmailClient, compose_reply_email
from .llm_agent import generate_reply
from .kb.store import VectorStore
from .kb.retriever import retrieve_for_email
from .relevance import is_website_related
from .safety import evaluate_safety
from .settings import Settings
from .state_store import StateStore
from .smtp_client import SMTPClient
from .imap_mailbox import ImapMailbox, imap_inbox_ready


logger = logging.getLogger("email_automation.worker")


@dataclass(frozen=True)
class PollResult:
    scanned: int
    relevant: int
    sent: int
    drafts: int
    ignored: int
    queued: int


def poll_once(*, settings: Settings, state_store: StateStore, gmail_client: GmailClient) -> PollResult:
    """
    One poll cycle: handle at most **one** mail — the **most recent unread** that is not yet processed.

    Flow per run:
    1. List unread ids (newest-first by internalDate in GmailClient).
    2. Pick the first id we have not processed yet → that is the "latest new" mail for this worker.
    3. `get_message` — read full content from Gmail.
    4. `generate_reply` — LLM analysis + draft reply text.
    5. Compose + `send_message_raw` — send the reply.
    6. Mark processed + mark the inbound message as read.
    """
    message_ids = gmail_client.list_unread_message_ids(max_results=settings.GMAIL_MAX_MESSAGES_PER_POLL)
    scanned = len(message_ids)
    recent_unprocessed = next((mid for mid in message_ids if not state_store.has_processed(mid)), None)
    if recent_unprocessed is None:
        return PollResult(scanned=scanned, relevant=0, sent=0, drafts=0, ignored=0, queued=0)

    relevant = 0
    sent = 0
    drafts = 0
    ignored = 0
    queued = 0

    mid = recent_unprocessed
    try:
        inbound: InboundEmail = gmail_client.get_message(mid)
        is_rel, breakdown = is_website_related(inbound, settings)
        if not is_rel:
            # Not our service/topic: mark and move on (avoid re-processing forever).
            ignored += 1
            state_store.mark_processed(
                message_id=mid,
                action="ignored",
                from_email=inbound.from_email,
                subject=inbound.subject,
                reply_subject=None,
                reply_message_id=None,
            )
            gmail_client.mark_as_read(gmail_message_id=mid)
            return PollResult(scanned=scanned, relevant=0, sent=0, drafts=0, ignored=ignored, queued=0)
        relevant += 1

        # RAG retrieval: optional. If VECTOR_DB_DSN is not configured, continue without KB.
        try:
            if (settings.VECTOR_DB_DSN or "").strip():
                vs = VectorStore(settings=settings)
                rr = retrieve_for_email(
                    settings=settings,
                    vector_store=vs,
                    subject=inbound.subject,
                    body_text=inbound.body_text,
                    top_k=6,
                )
                breakdown["kb_context"] = rr.as_prompt_context()
        except Exception:
            # Best-effort: do not break replies if vector DB is not ready.
            pass

        reply = generate_reply(settings=settings, inbound=inbound, relevance_breakdown=breakdown)
        safety = evaluate_safety(
            settings=settings,
            state_store=state_store,
            inbound=inbound,
            reply=reply,
            message_key=mid,
        )
        if safety.queued:
            queued += 1

        # Compose once; reuse for draft/send.
        message_obj, raw_b64url = compose_reply_email(
            settings=settings,
            inbound=inbound,
            reply_subject=reply.reply_subject,
            reply_body=reply.reply_body,
        )

        did_send = False
        did_draft = False

        if safety.perform_send:
            if settings.SEND_TRANSPORT == "smtp":
                SMTPClient(settings=settings).send(msg=message_obj)
            else:
                gmail_client.send_message_raw(
                    raw_email_b64url=raw_b64url,
                    thread_id=inbound.gmail_thread_id,
                )
            did_send = True
            sent += 1

        if safety.perform_draft:
            try:
                gmail_client.create_draft_raw(
                    raw_email_b64url=raw_b64url,
                    thread_id=inbound.gmail_thread_id,
                )
                did_draft = True
                drafts += 1
            except Exception:
                logger.warning("Gmail draft skipped (Gmail API unavailable or error).")

        # Mark processed with best matching action.
        if did_send:
            action = "send"
        elif did_draft:
            action = "draft"
        elif safety.queued:
            action = "queued"
        else:
            action = "ignored"

        state_store.mark_processed(
            message_id=mid,
            action=action,
            from_email=inbound.from_email,
            subject=inbound.subject,
            reply_subject=reply.reply_subject,
            reply_message_id=message_obj.get("Message-ID"),
        )
        gmail_client.mark_as_read(gmail_message_id=mid)

    except Exception as e:
        logger.exception("Failed to process message %s: %s", mid, e)
        # Keep unread on failure so it can be retried.
        pass

    return PollResult(
        scanned=scanned,
        relevant=relevant,
        sent=sent,
        drafts=drafts,
        ignored=ignored,
        queued=queued,
    )


def poll_once_imap(*, settings: Settings, state_store: StateStore) -> PollResult:
    """
    Same automation as `poll_once`, but inbound mail is read via IMAP (UNSEEN) and
    replies go out via SMTP. No Gmail API — drafts are not created.
    """
    if not imap_inbox_ready(settings):
        return PollResult(scanned=0, relevant=0, sent=0, drafts=0, ignored=0, queued=0)

    mb = ImapMailbox(settings=settings)
    uids = mb.list_unseen_uids(max_ids=settings.GMAIL_MAX_MESSAGES_PER_POLL)
    scanned = len(uids)
    recent_unprocessed = next((str(u) for u in uids if not state_store.has_processed(str(u))), None)
    if recent_unprocessed is None:
        return PollResult(scanned=scanned, relevant=0, sent=0, drafts=0, ignored=0, queued=0)

    uid = int(recent_unprocessed)
    mid = str(uid)
    relevant = 0
    sent = 0
    drafts = 0
    ignored = 0
    queued = 0

    try:
        inbound: InboundEmail = mb.inbound_email_from_uid(uid)
        is_rel, breakdown = is_website_related(inbound, settings)
        if not is_rel:
            ignored += 1
            state_store.mark_processed(
                message_id=mid,
                action="ignored",
                from_email=inbound.from_email,
                subject=inbound.subject,
                reply_subject=None,
                reply_message_id=None,
            )
            mb.mark_seen(uid=uid)
            return PollResult(scanned=scanned, relevant=0, sent=0, drafts=0, ignored=ignored, queued=0)
        relevant += 1

        try:
            if (settings.VECTOR_DB_DSN or "").strip():
                vs = VectorStore(settings=settings)
                rr = retrieve_for_email(
                    settings=settings,
                    vector_store=vs,
                    subject=inbound.subject,
                    body_text=inbound.body_text,
                    top_k=6,
                )
                breakdown["kb_context"] = rr.as_prompt_context()
        except Exception:
            pass

        reply = generate_reply(settings=settings, inbound=inbound, relevance_breakdown=breakdown)
        safety = evaluate_safety(
            settings=settings,
            state_store=state_store,
            inbound=inbound,
            reply=reply,
            message_key=mid,
        )
        if safety.queued:
            queued += 1

        message_obj, _raw_b64 = compose_reply_email(
            settings=settings,
            inbound=inbound,
            reply_subject=reply.reply_subject,
            reply_body=reply.reply_body,
        )

        did_send = False
        if safety.perform_send:
            SMTPClient(settings=settings).send(msg=message_obj)
            did_send = True
            sent += 1

        if safety.perform_draft:
            logger.info("Draft mode requires Gmail API; skipped on IMAP+SMTP path.")

        if did_send:
            action = "send"
        elif safety.queued:
            action = "queued"
        else:
            action = "ignored"

        state_store.mark_processed(
            message_id=mid,
            action=action,
            from_email=inbound.from_email,
            subject=inbound.subject,
            reply_subject=reply.reply_subject,
            reply_message_id=message_obj.get("Message-ID"),
        )
        mb.mark_seen(uid=uid)

    except Exception as e:
        logger.exception("Failed to process IMAP message %s: %s", mid, e)

    return PollResult(
        scanned=scanned,
        relevant=relevant,
        sent=sent,
        drafts=drafts,
        ignored=ignored,
        queued=queued,
    )

