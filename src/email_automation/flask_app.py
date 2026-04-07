from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

import os
from urllib.parse import quote
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from google.auth.transport.requests import Request as GoogleAuthRequest
from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials

from .settings import Settings
from .config_store import ConfigStore
from .gmail_client import GmailClient
from .state_store import StateStore
from .worker import PollResult

logger = logging.getLogger("email_automation.flask_app")


@dataclass
class WorkerState:
    running: bool = False
    last_run_at: Optional[str] = None
    last_result: Optional[dict] = None
    last_error: Optional[str] = None
    lock: threading.Lock = threading.Lock()


def create_app(
    *,
    settings: Settings,
    state_store: StateStore,
    trigger_poll_fn: Callable[[], PollResult],
    worker_state: WorkerState,
    config_store: ConfigStore,
    get_effective_settings_fn: Callable[[], Settings],
) -> Flask:
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    app = Flask(__name__, template_folder=os.path.join(_pkg_dir, "templates"))
    app.secret_key = settings.FLASK_SECRET_KEY

    @app.before_request
    def _log_api_requests():
        # Avoid spamming logs for static assets; focus on endpoints tied to UI actions.
        if request.path.startswith("/api/") or request.path in {"/", "/setup", "/dashboard"}:
            logger.info("REQ %s %s", request.method, request.path)

    @app.after_request
    def _log_api_responses(resp):
        if request.path.startswith("/api/") or request.path in {"/", "/setup", "/dashboard"}:
            try:
                logger.info("RESP %s %s -> %s", request.method, request.path, resp.status_code)
            except Exception:
                pass
        # Avoid stale HTML after template edits (browser cache).
        ct = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ct:
            resp.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
        return resp

    @app.errorhandler(Exception)
    def _handle_unexpected_error(e: Exception):
        # Let Flask/Werkzeug handle normal HTTP errors (404, etc.) — do not turn them into 500s.
        if isinstance(e, HTTPException):
            return e

        # Always log full traceback so we can fix the root cause.
        logger.exception("Unhandled server error")

        # For API routes, respond with JSON (frontend expects JSON on error).
        try:
            if request.path.startswith("/api/") or request.accept_mimetypes.accept_json:
                return jsonify({"ok": False, "error": str(e)}), 500
        except Exception:
            pass

        # For normal pages, show a lightweight error page (with safe fallback).
        try:
            return render_template("error.html", error=str(e)), 500
        except Exception:
            return f"Internal Server Error: {e}", 500

    @app.get("/favicon.ico")
    def favicon():
        # Avoid 404 noise; browsers request this on every page load.
        return "", 204

    @app.get("/healthz")
    def healthz():
        return jsonify(
            {
                "ok": True,
                "running": worker_state.running,
                "last_run_at": worker_state.last_run_at,
                "last_result": worker_state.last_result,
                "last_error": worker_state.last_error,
            }
        )

    @app.get("/setup")
    def setup_page():
        logger.info("setup_page hit")
        effective = get_effective_settings_fn()
        connected = os.path.exists(effective.GOOGLE_TOKEN_FILE) and os.path.exists(
            effective.GOOGLE_CLIENT_SECRET_FILE
        )
        oauth_redirect_uri = _oauth_callback_url(effective)
        return render_template(
            "setup.html",
            connected=connected,
            gmail_address=(config_store.load().get("GMAIL_ADDRESS") or ""),
            oauth_error=(request.args.get("oauth_error") or "").strip(),
            oauth_redirect_uri=oauth_redirect_uri,
        )

    @app.get("/")
    def root_redirect():
        # No standalone index page — canonical app UI is /dashboard only.
        return redirect(url_for("dashboard_page"))

    @app.get("/dashboard")
    def dashboard_page():
        logger.info("dashboard_page hit path=%s", request.path)
        effective = get_effective_settings_fn()
        connected = os.path.exists(effective.GOOGLE_TOKEN_FILE) and os.path.exists(effective.GOOGLE_CLIENT_SECRET_FILE)
        return render_template("dashboard.html", connected=connected)

    def _check_admin_key() -> bool:
        if settings.ADMIN_API_KEY is None:
            return True
        provided = request.headers.get("X-Admin-Api-Key")
        return provided == settings.ADMIN_API_KEY.get_secret_value()

    def _oauth_callback_url(effective: Settings) -> str:
        """Redirect URI sent to Google must match Console entry byte-for-byte."""
        explicit = (effective.OAUTH_REDIRECT_URI or "").strip()
        if explicit:
            return explicit.rstrip("/")
        return url_for("oauth_callback", _external=True)

    @app.post("/api/setup/credentials")
    def api_setup_credentials():
        logger.info("api_setup_credentials hit")
        if not _check_admin_key():
            # optional protection
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        gmail_address = (request.form.get("gmail_address") or "").strip()
        if not gmail_address:
            return jsonify({"ok": False, "error": "Missing gmail_address"}), 400

        secret_file = request.files.get("client_secret")
        if secret_file is None or not secret_file.filename:
            return jsonify({"ok": False, "error": "Missing client_secret.json file"}), 400

        filename = secure_filename(secret_file.filename)
        if not filename.lower().endswith(".json"):
            return jsonify({"ok": False, "error": "client_secret file must be .json"}), 400

        effective = get_effective_settings_fn()
        dest_path = effective.GOOGLE_CLIENT_SECRET_FILE
        os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
        secret_file.save(dest_path)

        config_store.update(
            {
                "GMAIL_ADDRESS": gmail_address,
                # Keep user-provided values in config store.
            }
        )

        return redirect(url_for("oauth_start"))

    @app.get("/api/gmail/oauth/start")
    def oauth_start():
        try:
            logger.info("oauth_start hit")
            effective = get_effective_settings_fn()
            client_secret_path = effective.GOOGLE_CLIENT_SECRET_FILE
            if not os.path.exists(client_secret_path):
                return jsonify({"ok": False, "error": "client_secret.json missing"}), 400

            callback_url = _oauth_callback_url(effective)
            # Web client has a secret: disable PKCE. Otherwise each request builds a new Flow and a
            # mismatched code_verifier breaks token exchange (and can surface as 500s depending on library).
            flow = Flow.from_client_secrets_file(
                client_secret_path,
                scopes=effective.gmail_scopes(),
                redirect_uri=callback_url,
                autogenerate_code_verifier=False,
            )

            authorization_url, state = flow.authorization_url(
                access_type="offline",
                # Google expects literal "true"/"false" (lowercase). Passing Python True becomes "True" and breaks.
                include_granted_scopes="true",
                prompt="consent",
            )
            session["oauth_state"] = state
            return redirect(authorization_url)
        except Exception as e:
            logger.exception("OAuth start failed")
            return redirect(
                url_for("setup_page") + "?oauth_error=" + quote(f"oauth_start_failed: {e}", safe="")
            )

    @app.get("/api/gmail/oauth/callback")
    def oauth_callback():
        # Avoid logging sensitive `code`, but log which callback parameters arrived.
        logger.info("oauth_callback hit; args_keys=%s", list(request.args.keys()))
        try:
            effective = get_effective_settings_fn()
            client_secret_path = effective.GOOGLE_CLIENT_SECRET_FILE
            if not os.path.exists(client_secret_path):
                return redirect(url_for("setup_page", oauth_error="client_secret_missing"))

            callback_url = _oauth_callback_url(effective)
            flow = Flow.from_client_secrets_file(
                client_secret_path,
                scopes=effective.gmail_scopes(),
                redirect_uri=callback_url,
                autogenerate_code_verifier=False,
            )

            code = request.args.get("code")
            if not code:
                err = (request.args.get("error") or "missing_code").strip()
                return redirect(url_for("setup_page", oauth_error=err))

            # Optional state check if present.
            state = request.args.get("state")
            expected_state = session.get("oauth_state")
            if expected_state and state and state != expected_state:
                return redirect(url_for("setup_page", oauth_error="oauth_state_mismatch"))

            try:
                flow.fetch_token(code=code)
            except Exception as e:
                logger.exception("OAuth fetch_token failed")
                # Return plain text with HTTP 200 so the browser shows the message.
                return f"token_exchange_failed: {e}", 200

            creds = flow.credentials
            token_path = effective.GOOGLE_TOKEN_FILE
            os.makedirs(os.path.dirname(token_path) or ".", exist_ok=True)
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())

            session.pop("oauth_state", None)
            return redirect(url_for("dashboard_page"))
        except Exception as e:
            logger.exception("OAuth callback failed")
            # Return plain text with HTTP 200 so the browser shows the message.
            return f"callback_error: {e}", 200

    @app.get("/api/gmail/connection-status")
    def api_gmail_connection_status():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        effective = get_effective_settings_fn()
        has_client_secret = os.path.exists(effective.GOOGLE_CLIENT_SECRET_FILE)
        has_token = os.path.exists(effective.GOOGLE_TOKEN_FILE)
        has_gmail_address = bool((effective.GMAIL_ADDRESS or "").strip())

        connected = False
        token_error: Optional[str] = None

        if has_token:
            try:
                creds = Credentials.from_authorized_user_file(
                    effective.GOOGLE_TOKEN_FILE,
                    scopes=effective.gmail_scopes(),
                )
                if creds.expired and creds.refresh_token:
                    creds.refresh(GoogleAuthRequest())
                    with open(effective.GOOGLE_TOKEN_FILE, "w", encoding="utf-8") as f:
                        f.write(creds.to_json())
                connected = bool(creds and creds.valid)
            except Exception as e:
                token_error = str(e)

        return jsonify(
            {
                "ok": True,
                "connected": connected,
                "has_client_secret": has_client_secret,
                "has_token": has_token,
                "has_gmail_address": has_gmail_address,
                "gmail_address": effective.GMAIL_ADDRESS,
                "token_error": token_error,
            }
        )

    @app.post("/api/gmail/disconnect")
    def api_gmail_disconnect():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        effective = get_effective_settings_fn()
        # Disconnect means removing the OAuth token; keep client_secret.json intact.
        try:
            token_path = effective.GOOGLE_TOKEN_FILE
            if os.path.exists(token_path):
                os.remove(token_path)
            session.pop("oauth_state", None)
            return jsonify({"ok": True})
        except Exception as e:
            logger.exception("api_gmail_disconnect failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.get("/api/gmail/inbox")
    def api_gmail_inbox():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        effective = get_effective_settings_fn()
        if not os.path.exists(effective.GOOGLE_TOKEN_FILE):
            return jsonify({"ok": False, "error": "not_connected"}), 400
        try:
            client = GmailClient(settings=effective)
            threads = client.list_inbox_thread_summaries(max_threads=40)
            return jsonify({"ok": True, "threads": threads})
        except Exception as e:
            logger.exception("api_gmail_inbox failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.get("/api/gmail/threads/<thread_id>")
    def api_gmail_thread_detail(thread_id: str):
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        effective = get_effective_settings_fn()
        if not os.path.exists(effective.GOOGLE_TOKEN_FILE):
            return jsonify({"ok": False, "error": "not_connected"}), 400
        try:
            client = GmailClient(settings=effective)
            data = client.get_thread_for_ui(thread_id)
            for m in data.get("messages") or []:
                mid = m.get("id")
                if not mid:
                    continue
                meta = state_store.get_processed_meta(mid)
                m["app_handled"] = meta is not None
                if meta:
                    m["app_action"] = meta.get("action")
                    m["app_reply_subject"] = meta.get("reply_subject")
                    m["app_processed_at"] = meta.get("processed_at")
                else:
                    m["app_action"] = None
                    m["app_reply_subject"] = None
                    m["app_processed_at"] = None
            return jsonify({"ok": True, **data})
        except Exception as e:
            logger.exception("api_gmail_thread_detail failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.post("/api/trigger-poll")
    def api_trigger_poll():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        def _run():
            with worker_state.lock:
                try:
                    worker_state.running = True
                    worker_state.last_error = None
                    result = trigger_poll_fn()
                    worker_state.last_run_at = datetime.now(timezone.utc).isoformat()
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

        threading.Thread(target=_run, daemon=True).start()
        return jsonify({"ok": True})

    @app.get("/api/pending")
    def api_pending():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        # Dashboard queue includes both pending + processed (sent/drafted/etc.) for realtime visibility.
        # If we have older processed rows without from/subject, backfill them from Gmail on demand.
        effective = get_effective_settings_fn()
        items = state_store.list_queue_items(limit=10)
        try:
            if os.path.exists(effective.GOOGLE_TOKEN_FILE):
                client = GmailClient(settings=effective)
                for it in items:
                    if (it.get("status") or "") != "completed":
                        continue
                    mid = it.get("message_id") or ""
                    if not mid:
                        continue
                    if (it.get("from_email") or "").strip() and (it.get("subject") or "").strip():
                        continue
                    try:
                        from_email, subject = client.get_message_from_and_subject(mid)
                        state_store.update_processed_details(
                            message_id=mid,
                            from_email=from_email,
                            subject=subject,
                        )
                        it["from_email"] = (it.get("from_email") or "").strip() or from_email
                        it["subject"] = (it.get("subject") or "").strip() or subject
                    except Exception:
                        # Best-effort only; avoid breaking queue on Gmail API errors.
                        pass
        except Exception:
            pass
        return jsonify({"ok": True, "items": items})

    return app

