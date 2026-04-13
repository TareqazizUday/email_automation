from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import os
import json
from urllib.parse import quote
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from google_auth_oauthlib.flow import Flow

from .settings import Settings
from .config_store import ConfigStore
from .gmail_client import GmailClient
from .state_store import StateStore
from .worker import PollResult
from .kb.crawler import crawl_site
from .kb.embedder import embed_texts
from .kb.extract import KBDocument, chunk_text, documents_from_json_upload, html_to_text, stable_doc_id
from .kb.store import VectorStore
from .smtp_client import SMTPClient
from .imap_mailbox import ImapMailbox, imap_inbox_ready
from .gmail_auth import gmail_oauth_ready, gmail_oauth_try

logger = logging.getLogger("email_automation.flask_app")


def _smtp_imap_inbox_active(effective: Settings) -> bool:
    """SMTP mode + IMAP creds: show the provider mailbox (IMAP), not Gmail API."""
    return effective.SEND_TRANSPORT == "smtp" and imap_inbox_ready(effective)


def _mailbox_connected_for_ui(effective: Settings, cfg: dict[str, Any]) -> bool:
    """
    Single definition for nav badge + /api/gmail/connection-status:
    Gmail/IMAP usable, or SMTP transport with a passing last SMTP test (matches Setup pill).

    Prefer SEND_TRANSPORT from app_config.json: if Settings.model_validate fails on merge,
    get_effective_settings() falls back to .env-only Settings and effective.SEND_TRANSPORT can
    stay "gmail_api" while the file still has SEND_TRANSPORT=smtp — which hid "Connected" in the nav.
    """
    if gmail_oauth_ready(effective) or imap_inbox_ready(effective):
        return True
    transport = str(cfg.get("SEND_TRANSPORT") or effective.SEND_TRANSPORT or "").strip()
    return transport == "smtp" and bool(cfg.get("SMTP_LAST_TEST_OK"))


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
    vector_store: Optional[VectorStore] = None

    def _get_vector_store() -> VectorStore:
        nonlocal vector_store
        if vector_store is None:
            effective = get_effective_settings_fn()
            vector_store = VectorStore(settings=effective)
        return vector_store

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
        connected = _mailbox_connected_for_ui(effective, config_store.load())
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
        cfg = config_store.load()
        connected = _mailbox_connected_for_ui(effective, cfg)
        inbox_ready = gmail_oauth_ready(effective) or imap_inbox_ready(effective)
        return render_template(
            "dashboard.html",
            connected=connected,
            inbox_ready=inbox_ready,
        )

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
        # No admin key: browser UI must read this without X-Admin-Api-Key (only booleans + own email).
        effective = get_effective_settings_fn()
        cfg = config_store.load()
        send_transport_ui = str(cfg.get("SEND_TRANSPORT") or effective.SEND_TRANSPORT or "")
        has_client_secret = os.path.exists(effective.GOOGLE_CLIENT_SECRET_FILE)
        has_token = os.path.exists(effective.GOOGLE_TOKEN_FILE)
        has_gmail_address = bool((effective.GMAIL_ADDRESS or "").strip())

        if has_token:
            gmail_connected, token_error = gmail_oauth_try(effective)
        else:
            gmail_connected = False
            token_error = None

        imap_ok = imap_inbox_ready(effective)
        connected = _mailbox_connected_for_ui(effective, cfg)
        smtp_last_ok = bool(cfg.get("SMTP_LAST_TEST_OK"))
        out_from = (effective.outbound_from_email() or "").strip()
        gmail_poll_ready = bool(
            gmail_connected
            and (effective.GMAIL_ADDRESS or "").strip()
            and os.path.exists(effective.GOOGLE_TOKEN_FILE)
        )
        smtp_imap_poll_ready = bool(
            imap_ok and send_transport_ui == "smtp" and bool(out_from)
        )
        poll_ready = bool(gmail_poll_ready or smtp_imap_poll_ready)

        return jsonify(
            {
                "ok": True,
                "connected": connected,
                "gmail_connected": gmail_connected,
                "imap_connected": imap_ok,
                "smtp_last_test_ok": smtp_last_ok,
                "send_transport": send_transport_ui,
                "poll_ready": poll_ready,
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
        try:
            g_ok = gmail_oauth_ready(effective)
            use_imap_list = _smtp_imap_inbox_active(effective) or (
                imap_inbox_ready(effective) and not g_ok
            )
            if use_imap_list:
                mb = ImapMailbox(settings=effective)
                threads = mb.list_inbox_summaries(max_threads=40)
                return jsonify({"ok": True, "threads": threads, "source": "imap"})
            if g_ok:
                client = GmailClient(settings=effective)
                threads = client.list_inbox_thread_summaries(max_threads=40)
                return jsonify({"ok": True, "threads": threads, "source": "gmail"})
            return jsonify({"ok": False, "error": "not_connected"}), 400
        except Exception as e:
            logger.exception("api_gmail_inbox failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.get("/api/gmail/threads/<thread_id>")
    def api_gmail_thread_detail(thread_id: str):
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        effective = get_effective_settings_fn()
        try:
            data: dict
            g_ok = gmail_oauth_ready(effective)
            uid = int(thread_id) if thread_id.isdigit() else None
            use_imap_thread = uid is not None and (
                _smtp_imap_inbox_active(effective)
                or (imap_inbox_ready(effective) and not g_ok)
            )
            if use_imap_thread:
                mb = ImapMailbox(settings=effective)
                data = mb.get_thread_for_ui(uid=uid)
            elif g_ok:
                client = GmailClient(settings=effective)
                data = client.get_thread_for_ui(thread_id)
            else:
                return jsonify({"ok": False, "error": "not_connected"}), 400
            for m in data.get("messages") or []:
                mid = m.get("id")
                if not mid:
                    continue
                meta = state_store.get_processed_meta(str(mid))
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

    @app.get("/api/kb/status")
    def api_kb_status():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        try:
            effective = get_effective_settings_fn()
            dsn = (effective.VECTOR_DB_DSN or "").strip()
            if not dsn:
                return jsonify(
                    {
                        "ok": False,
                        "configured": False,
                        "error": "VECTOR_DB_DSN is not set. Add Postgres+pgvector DSN in .env to enable KB.",
                    }
                )
            vs = _get_vector_store()
            st = vs.stats()
            return jsonify({"ok": True, "configured": True, **st})
        except Exception as e:
            # Avoid 500 for expected misconfiguration; dashboard can show error text from body.
            return jsonify({"ok": False, "configured": False, "error": str(e)})

    @app.post("/api/admin/config")
    def api_admin_config_update():
        """
        Update app_config.json with safe, explicit keys only.
        This drives runtime behavior without editing .env.
        """
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        if not request.is_json:
            return jsonify({"ok": False, "error": "expected_json"}), 400
        payload = request.get_json(silent=True) or {}
        allowed = {
            "REPLY_MODE",
            "SEND_TRANSPORT",
            "SERVICE_KEYWORDS",
            "SERVICE_BRAND_TOKENS",
            "SERVICE_SENDER_DOMAIN_ALLOWLIST",
            "SERVICE_SENDER_DOMAIN_BLOCKLIST",
            "RELEVANCE_THRESHOLD",
            "VECTOR_DB_DSN",
            "EMBEDDING_MODEL",
            "EMBEDDING_DIM",
            "SMTP_HOST",
            "SMTP_PORT",
            "SMTP_USERNAME",
            "SMTP_PASSWORD",
            "SMTP_USE_TLS",
            "SMTP_USE_SSL",
            "SMTP_VERIFY_TLS",
            "SMTP_TLS_SERVERNAME",
            "SMTP_FROM_EMAIL",
            "IMAP_HOST",
            "IMAP_PORT",
            "IMAP_USERNAME",
            "IMAP_PASSWORD",
            "IMAP_MAILBOX",
            "IMAP_VERIFY_TLS",
            "IMAP_TLS_SERVERNAME",
        }
        patch = {k: v for k, v in payload.items() if k in allowed}
        # Never persist empty password fields — they would erase a stored or .env secret on next save.
        for _k in ("SMTP_PASSWORD", "IMAP_PASSWORD"):
            if patch.get(_k) == "":
                patch.pop(_k, None)
        config_store.update(patch)
        return jsonify({"ok": True, "updated": sorted(patch.keys())})

    @app.get("/api/admin/config")
    def api_admin_config_get():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        effective = get_effective_settings_fn()
        return jsonify(
            {
                "ok": True,
                "effective": {
                    "REPLY_MODE": effective.REPLY_MODE,
                    "SEND_TRANSPORT": effective.SEND_TRANSPORT,
                    "SERVICE_KEYWORDS": effective.SERVICE_KEYWORDS,
                    "SERVICE_BRAND_TOKENS": effective.SERVICE_BRAND_TOKENS,
                    "SERVICE_SENDER_DOMAIN_ALLOWLIST": effective.SERVICE_SENDER_DOMAIN_ALLOWLIST,
                    "SERVICE_SENDER_DOMAIN_BLOCKLIST": effective.SERVICE_SENDER_DOMAIN_BLOCKLIST,
                    "RELEVANCE_THRESHOLD": effective.RELEVANCE_THRESHOLD,
                    "VECTOR_DB_DSN": "***" if (effective.VECTOR_DB_DSN or "").strip() else "",
                    "EMBEDDING_MODEL": effective.EMBEDDING_MODEL,
                    "EMBEDDING_DIM": effective.EMBEDDING_DIM,
                    "SMTP_HOST": effective.SMTP_HOST,
                    "SMTP_PORT": effective.SMTP_PORT,
                    "SMTP_USERNAME": effective.SMTP_USERNAME,
                    "SMTP_PASSWORD": "***" if effective.SMTP_PASSWORD is not None else "",
                    "SMTP_USE_TLS": effective.SMTP_USE_TLS,
                    "SMTP_USE_SSL": effective.SMTP_USE_SSL,
                    "SMTP_VERIFY_TLS": effective.SMTP_VERIFY_TLS,
                    "SMTP_TLS_SERVERNAME": effective.SMTP_TLS_SERVERNAME,
                    "SMTP_FROM_EMAIL": effective.SMTP_FROM_EMAIL,
                    "IMAP_HOST": effective.IMAP_HOST,
                    "IMAP_PORT": effective.IMAP_PORT,
                    "IMAP_USERNAME": effective.IMAP_USERNAME,
                    "IMAP_PASSWORD": "***" if effective.IMAP_PASSWORD is not None else "",
                    "IMAP_MAILBOX": effective.IMAP_MAILBOX,
                    "IMAP_VERIFY_TLS": effective.IMAP_VERIFY_TLS,
                    "IMAP_TLS_SERVERNAME": effective.IMAP_TLS_SERVERNAME,
                },
            }
        )

    @app.post("/api/smtp/test")
    def api_smtp_test():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        try:
            effective = get_effective_settings_fn()
            SMTPClient(settings=effective).test_connection()
            config_store.update(
                {
                    "SMTP_LAST_TEST_OK": True,
                    "SMTP_LAST_TEST_AT": datetime.now(timezone.utc).isoformat(),
                    "SMTP_LAST_TEST_ERROR": "",
                }
            )
            return jsonify({"ok": True})
        except Exception as e:
            try:
                config_store.update(
                    {
                        "SMTP_LAST_TEST_OK": False,
                        "SMTP_LAST_TEST_AT": datetime.now(timezone.utc).isoformat(),
                        "SMTP_LAST_TEST_ERROR": str(e),
                    }
                )
            except Exception:
                pass
            # 200 so the browser does not log a "failed to load" for an expected config error;
            # UI checks json `ok` and shows `error`.
            return jsonify({"ok": False, "error": str(e)}), 200

    @app.get("/api/smtp/status")
    def api_smtp_status():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        cfg = config_store.load()
        return jsonify(
            {
                "ok": True,
                "last_test_ok": bool(cfg.get("SMTP_LAST_TEST_OK")),
                "last_test_at": (cfg.get("SMTP_LAST_TEST_AT") or ""),
                "last_test_error": (cfg.get("SMTP_LAST_TEST_ERROR") or ""),
            }
        )

    @app.post("/api/smtp/disconnect")
    def api_smtp_disconnect():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        # Disconnect for SMTP means: stop using it + clear stored SMTP creds.
        config_store.update(
            {
                "SEND_TRANSPORT": "gmail_api",
                "SMTP_HOST": "",
                "SMTP_PORT": 587,
                "SMTP_USERNAME": "",
                "SMTP_PASSWORD": "",
                "SMTP_USE_TLS": True,
                "SMTP_USE_SSL": False,
                "SMTP_VERIFY_TLS": True,
                "SMTP_TLS_SERVERNAME": "",
                "SMTP_FROM_EMAIL": "",
                "IMAP_HOST": "",
                "IMAP_PORT": 993,
                "IMAP_USERNAME": "",
                "IMAP_PASSWORD": "",
                "IMAP_MAILBOX": "INBOX",
                "IMAP_VERIFY_TLS": True,
                "IMAP_TLS_SERVERNAME": "",
                "SMTP_LAST_TEST_OK": False,
                "SMTP_LAST_TEST_AT": datetime.now(timezone.utc).isoformat(),
                "SMTP_LAST_TEST_ERROR": "disconnected_by_user",
            }
        )
        return jsonify({"ok": True})

    def _ingest_documents(docs: list[KBDocument]) -> dict[str, Any]:
        effective = get_effective_settings_fn()
        vs = _get_vector_store()
        total_chunks = 0
        for doc in docs:
            chunks_txt = chunk_text(doc.text)
            if not chunks_txt:
                continue
            embs = embed_texts(settings=effective, texts=chunks_txt)
            pairs = list(zip(chunks_txt, embs))
            vs.upsert_document_with_chunks(
                doc_id=doc.doc_id,
                source=doc.source,
                url=doc.url,
                title=doc.title,
                metadata=doc.metadata,
                chunks=pairs,
            )
            total_chunks += len(pairs)
        return {"documents": len(docs), "chunks": total_chunks}

    @app.post("/api/kb/upload-json")
    def api_kb_upload_json():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        f = request.files.get("json_file")
        if f is None or not f.filename:
            return jsonify({"ok": False, "error": "Missing json_file"}), 400
        try:
            raw = f.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
        except Exception as e:
            return jsonify({"ok": False, "error": f"Invalid JSON: {e}"}), 400
        try:
            docs = documents_from_json_upload(data, source_name=secure_filename(f.filename))
            res = _ingest_documents(docs)
            return jsonify({"ok": True, **res})
        except Exception as e:
            logger.exception("kb upload-json failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.post("/api/kb/crawl")
    def api_kb_crawl():
        if not _check_admin_key():
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        start_url = (request.form.get("start_url") or request.json.get("start_url") if request.is_json else "").strip()
        if not start_url:
            return jsonify({"ok": False, "error": "Missing start_url"}), 400

        # Run crawl in background so UI doesn't hang.
        job_state = {"running": True, "error": None, "result": None}

        def _run():
            try:
                pages = crawl_site(start_url=start_url, max_pages=40, max_depth=2)
                docs: list[KBDocument] = []
                for p in pages:
                    text, title = html_to_text(p.html)
                    if not text:
                        continue
                    doc_id = stable_doc_id(source="website", url=p.url, title=title or p.url, text=text)
                    docs.append(
                        KBDocument(
                            doc_id=doc_id,
                            source="website",
                            url=p.url,
                            title=title or p.url,
                            text=text,
                            metadata={"fetched_at": p.fetched_at, "start_url": start_url},
                        )
                    )
                res = _ingest_documents(docs)
                job_state["result"] = res
            except Exception as e:
                job_state["error"] = str(e)
            finally:
                job_state["running"] = False

        threading.Thread(target=_run, daemon=True).start()
        return jsonify({"ok": True, "started": True})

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

