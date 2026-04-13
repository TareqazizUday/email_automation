from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from pydantic import ValidationError


# Empty strings in app_config.json must not wipe SecretStr values loaded from .env
# (Setup clears the password field in the browser; later saves used to persist "").
_CONFIG_SECRET_KEYS = frozenset({"SMTP_PASSWORD", "IMAP_PASSWORD", "LLM_API_KEY"})


def _strip_empty_secret_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    out = dict(overrides)
    for k in _CONFIG_SECRET_KEYS:
        if k in out and (out[k] is None or (isinstance(out[k], str) and not str(out[k]).strip())):
            del out[k]
    return out


def main() -> None:
    # Ensure `src/` is on sys.path.
    project_root = os.path.dirname(os.path.abspath(__file__))
    src_dir = os.path.join(project_root, "src")
    sys.path.insert(0, src_dir)

    from email_automation.flask_app import WorkerState, create_app
    from email_automation.gmail_client import GmailClient
    from email_automation.settings import Settings
    from email_automation.config_store import ConfigStore
    from email_automation.state_store import StateStore
    from email_automation.gmail_auth import gmail_oauth_ready
    from email_automation.imap_mailbox import imap_inbox_ready
    from email_automation.worker import PollResult, poll_once, poll_once_imap

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )

    settings = Settings()
    config_store = ConfigStore(path=os.path.join("data", "app_config.json"))
    state_store = StateStore(db_path=os.path.join("data", "state.db"))
    worker_state = WorkerState()

    settings_field_names = set(Settings.model_fields.keys())
    log = logging.getLogger("email_automation")
    _warned_smtp_without_inbox = False

    def get_effective_settings() -> Settings:
        overrides = _strip_empty_secret_overrides(config_store.load())
        filtered = {k: v for k, v in overrides.items() if k in settings_field_names}
        # Important: `model_copy(update=...)` does NOT validate/convert types.
        # If config_store has plain strings for SecretStr fields, later
        # `model_dump(mode="json")` can crash with `_serialize_secret_field`.
        # So we re-validate by calling `Settings.model_validate(...)`.
        merged: dict = settings.model_dump(mode="python")
        merged.update(filtered)
        try:
            return Settings.model_validate(merged)
        except ValidationError as e:
            log.warning("Ignoring invalid data in app_config.json (using .env defaults): %s", e)
            return settings

    def trigger_poll_fn():
        # If user didn't provide credentials/config yet, keep the server running
        # but don't start worker actions.
        effective = get_effective_settings()
        out_from = (effective.outbound_from_email() or "").strip()
        if not out_from:
            return PollResult(scanned=0, relevant=0, sent=0, drafts=0, ignored=0, queued=0)

        # 1) SMTP + IMAP path (provider mailbox; matches dashboard when SEND_TRANSPORT=smtp).
        if effective.SEND_TRANSPORT == "smtp" and imap_inbox_ready(effective):
            try:
                return poll_once_imap(settings=effective, state_store=state_store)
            except Exception as e:
                log.warning("IMAP poll failed: %s", e)

        # 2) Gmail API path (read Gmail; send uses SEND_TRANSPORT in poll_once).
        nonlocal _warned_smtp_without_inbox
        if (
            effective.SEND_TRANSPORT == "smtp"
            and not imap_inbox_ready(effective)
            and not ((effective.GMAIL_ADDRESS or "").strip() and gmail_oauth_ready(effective))
            and not _warned_smtp_without_inbox
        ):
            _warned_smtp_without_inbox = True
            log.warning(
                "SEND_TRANSPORT=smtp but no usable inbox: configure IMAP (host + user + password, "
                "same as SMTP) or connect Gmail OAuth. Worker cannot read mail until one of these works."
            )

        if (effective.GMAIL_ADDRESS or "").strip() and gmail_oauth_ready(effective):
            try:
                gmail_client = GmailClient(settings=effective)
                return poll_once(settings=effective, state_store=state_store, gmail_client=gmail_client)
            except Exception as e:
                log.warning("Gmail poll failed: %s", e)

        return PollResult(scanned=0, relevant=0, sent=0, drafts=0, ignored=0, queued=0)

    # Optional one-shot mode.
    if settings.WORKER_ONCE:
        # Do a single poll cycle and exit.
        result = trigger_poll_fn()
        print(result)
        return

    app = create_app(
        settings=settings,
        state_store=state_store,
        trigger_poll_fn=trigger_poll_fn,
        worker_state=worker_state,
        config_store=config_store,
        get_effective_settings_fn=get_effective_settings,
    )

    scheduler = BackgroundScheduler(daemon=True)

    def scheduled_job():
        with worker_state.lock:
            worker_state.running = True
            worker_state.last_error = None
            try:
                result = trigger_poll_fn()
                worker_state.last_run_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                worker_state.last_result = {
                    "scanned": result.scanned,
                    "relevant": result.relevant,
                    "sent": result.sent,
                    "drafts": result.drafts,
                    "ignored": result.ignored,
                    "queued": result.queued,
                }
            except Exception as e:
                worker_state.last_error = str(e)
            finally:
                worker_state.running = False

    # Start scheduler always; trigger_poll_fn will no-op until credentials/config are ready.
    scheduler.add_job(
        scheduled_job,
        trigger="interval",
        seconds=max(15, settings.IMAP_POLL_SECONDS),
        id="mail_poll_job",
        max_instances=1,
        replace_existing=True,
    )
    scheduler.start()

    # Start Flask (no reloader to avoid starting two schedulers)
    app.run(
        host=settings.FLASK_HOST,
        port=settings.FLASK_PORT,
        debug=settings.FLASK_DEBUG,
        use_reloader=False,
    )


if __name__ == "__main__":
    main()

