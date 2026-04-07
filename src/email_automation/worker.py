from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .email_types import InboundEmail
from .gmail_client import GmailClient, compose_reply_email
from .llm_agent import generate_reply
from .relevance import is_website_related
from .safety import evaluate_safety
from .settings import Settings
from .state_store import StateStore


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
        _, breakdown = is_website_related(inbound, settings)
        relevant += 1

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
            gmail_client.send_message_raw(
                raw_email_b64url=raw_b64url,
                thread_id=inbound.gmail_thread_id,
            )
            did_send = True
            sent += 1

        if safety.perform_draft:
            gmail_client.create_draft_raw(
                raw_email_b64url=raw_b64url,
                thread_id=inbound.gmail_thread_id,
            )
            did_draft = True
            drafts += 1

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

