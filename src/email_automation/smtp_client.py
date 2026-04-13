from __future__ import annotations

import logging
import smtplib
import socket
import ssl
from email.message import EmailMessage
from ssl import SSLCertVerificationError
from typing import Optional

from .llm_agent import _get_secret_value_maybe
from .settings import Settings

logger = logging.getLogger("email_automation.smtp")


def _smtp_tls_fallback_name(host: str) -> Optional[str]:
    """If cert is for apex but connect host is smtp. subdomain (common on shared hosting)."""
    h = (host or "").strip().lower()
    if h.startswith("smtp.") and len(h) > 5 and "." in h[5:]:
        return host[5:]
    return None


def _starttls_with_server_hostname(
    smtp: smtplib.SMTP,
    *,
    context: ssl.SSLContext,
    server_hostname: str,
) -> None:
    """
    Python 3.14's smtplib.SMTP.starttls() only accepts `context` and always passes
    server_hostname=self._host to wrap_socket(), so aliases like smtp.example.com
    break when the cert is issued for example.com. Mirror the stdlib STARTTLS
    sequence but use the desired verify/SNI name.
    """
    smtp.ehlo_or_helo_if_needed()
    if not smtp.has_extn("starttls"):
        raise RuntimeError("SMTP server does not advertise STARTTLS.")
    resp, reply = smtp.docmd("STARTTLS")
    if resp != 220:
        raise smtplib.SMTPResponseException(resp, reply)
    smtp.sock = context.wrap_socket(smtp.sock, server_hostname=server_hostname)
    smtp.file = None
    smtp.helo_resp = None
    smtp.ehlo_resp = None
    smtp.esmtp_features = {}
    smtp.does_esmtp = False
    smtp.ehlo()


def _smtp_ssl_connect(
    host: str,
    port: int,
    ctx: ssl.SSLContext,
    server_hostname: str,
) -> smtplib.SMTP:
    """Implicit TLS (e.g. port 465): wrap with a chosen verify/SNI name (stdlib uses connect host only)."""
    raw = socket.create_connection((host, port), timeout=30)
    try:
        sock = ctx.wrap_socket(raw, server_hostname=server_hostname)
    except Exception:
        raw.close()
        raise
    smtp = smtplib.SMTP()
    smtp.sock = sock
    smtp.file = None
    smtp._host = host
    smtp._port = port
    smtp.ehlo_resp = None
    smtp.helo_resp = None
    smtp.esmtp_features = {}
    smtp.does_esmtp = False
    smtp.ehlo()
    return smtp


class SMTPClient:
    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings

    def _ssl_context(self) -> ssl.SSLContext:
        if self._settings.SMTP_VERIFY_TLS:
            return ssl.create_default_context()
        # Insecure: allow hostname mismatch / self-signed. Use only if provider cert is misconfigured.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _connect(self) -> smtplib.SMTP:
        host = (self._settings.SMTP_HOST or "").strip()
        if not host:
            raise RuntimeError("SMTP_HOST is empty.")
        port = int(self._settings.SMTP_PORT or 0) or 587
        explicit_tls = (self._settings.SMTP_TLS_SERVERNAME or "").strip()
        # Same as SMTP_HOST does not fix verification; allow apex fallback below.
        if explicit_tls and explicit_tls.lower() == host.lower():
            explicit_tls = ""
        tls_servername = explicit_tls or host

        if self._settings.SMTP_USE_SSL:
            ctx = self._ssl_context()
            try:
                smtp = _smtp_ssl_connect(host, port, ctx, tls_servername)
            except SSLCertVerificationError as first_err:
                fallback = (
                    None
                    if explicit_tls
                    else _smtp_tls_fallback_name(host)
                )
                if fallback and fallback.lower() != tls_servername.lower():
                    try:
                        smtp = _smtp_ssl_connect(host, port, ctx, fallback)
                    except SSLCertVerificationError as e:
                        raise RuntimeError(
                            "SMTP TLS certificate verification failed. "
                            f"Host={host!r} tried verify_name={tls_servername!r} then {fallback!r}. "
                            "Set SMTP_TLS_SERVERNAME to a name on the certificate (e.g. timerni.com). "
                            f"Original error: {e}"
                        ) from e
                else:
                    raise RuntimeError(
                        "SMTP TLS certificate verification failed. "
                        f"Host={host!r} verify_name={tls_servername!r}. "
                        "Fix by setting SMTP_TLS_SERVERNAME to a name listed on the certificate "
                        "(e.g. timerni.com). "
                        f"Original error: {first_err}"
                    ) from first_err
        else:
            smtp = smtplib.SMTP(host=host, port=port, timeout=30)

        smtp.ehlo()
        if self._settings.SMTP_USE_TLS and not self._settings.SMTP_USE_SSL:
            ctx = self._ssl_context()
            try:
                _starttls_with_server_hostname(
                    smtp, context=ctx, server_hostname=tls_servername
                )
            except SSLCertVerificationError as first_err:
                # Retry with apex domain when cert covers e.g. timerni.com but not smtp.timerni.com
                fallback = (
                    None
                    if explicit_tls
                    else _smtp_tls_fallback_name(host)
                )
                if fallback and fallback.lower() != tls_servername.lower():
                    try:
                        smtp.quit()
                    except Exception:
                        pass
                    smtp = smtplib.SMTP(host=host, port=port, timeout=30)
                    smtp.ehlo()
                    try:
                        _starttls_with_server_hostname(
                            smtp, context=ctx, server_hostname=fallback
                        )
                    except SSLCertVerificationError as e:
                        raise RuntimeError(
                            "SMTP TLS certificate verification failed. "
                            f"Host={host!r} tried verify_name={tls_servername!r} then {fallback!r}. "
                            "Set SMTP_TLS_SERVERNAME to a name on the certificate (e.g. timerni.com). "
                            f"Original error: {e}"
                        ) from e
                else:
                    raise RuntimeError(
                        "SMTP TLS certificate verification failed. "
                        f"Host={host!r} verify_name={tls_servername!r}. "
                        "Fix by setting SMTP_TLS_SERVERNAME to a name listed on the certificate "
                        "(e.g. timerni.com). "
                        f"Original error: {first_err}"
                    ) from first_err

        user = (self._settings.SMTP_USERNAME or "").strip()
        pw = (
            _get_secret_value_maybe(self._settings.SMTP_PASSWORD).strip()
            if self._settings.SMTP_PASSWORD is not None
            else ""
        )
        if user and pw:
            smtp.login(user, pw)
        elif user and not pw:
            logger.warning(
                "SMTP_USERNAME is set but SMTP_PASSWORD is empty; login was skipped. "
                "Most providers require AUTH — set SMTP_PASSWORD in .env or Setup."
            )
        return smtp

    def send(self, *, msg: EmailMessage) -> None:
        from_addr = str(msg.get("From") or "").strip()
        to_addr = str(msg.get("To") or "").strip()
        if not from_addr:
            raise RuntimeError("Email missing From header.")
        if not to_addr:
            raise RuntimeError("Email missing To header.")
        user = (self._settings.SMTP_USERNAME or "").strip()
        pw = (
            _get_secret_value_maybe(self._settings.SMTP_PASSWORD).strip()
            if self._settings.SMTP_PASSWORD is not None
            else ""
        )
        if user and not pw:
            raise RuntimeError(
                "SMTP_PASSWORD is missing or empty but SMTP_USERNAME is set. "
                "Add SMTP_PASSWORD to your .env file or save it in Setup (same as webmail password)."
            )
        smtp = self._connect()
        try:
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

    def test_connection(self) -> None:
        smtp = self._connect()
        try:
            # NOOP if available; otherwise just connect+quit is enough.
            try:
                smtp.noop()
            except Exception:
                pass
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

