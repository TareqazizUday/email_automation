from __future__ import annotations

from typing import Literal, Optional

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Flask
    FLASK_HOST: str = "127.0.0.1"
    FLASK_PORT: int = 5000
    FLASK_DEBUG: bool = False
    FLASK_SECRET_KEY: str = "dev-email-automation-secret"

    # Gmail / OAuth
    GMAIL_ADDRESS: str = ""
    GOOGLE_CLIENT_SECRET_FILE: str = "client_secret.json"
    GOOGLE_TOKEN_FILE: str = "data/token.json"
    GOOGLE_SCOPES: Optional[str] = None
    # If set, MUST match Google Cloud "Authorized redirect URIs" exactly (fixes Error 400 redirect_uri_mismatch).
    # Example: http://127.0.0.1:5000/api/gmail/oauth/callback
    OAUTH_REDIRECT_URI: str = ""

    # Worker
    IMAP_POLL_SECONDS: int = 120
    GMAIL_QUERY_LABELS: str = "INBOX"
    GMAIL_QUERY_UNREAD_ONLY: bool = True
    GMAIL_MAX_MESSAGES_PER_POLL: int = 25

    # Relevance routing (only handle service/website-related emails)
    # Comma/space separated keywords/phrases (English/Bangla) that indicate your service.
    SERVICE_KEYWORDS: str = "website, web, service, support, pricing, quote, meeting, schedule, appointment"
    # Comma separated sender domains that are likely relevant (e.g. leads platform, your own domains).
    SERVICE_SENDER_DOMAIN_ALLOWLIST: str = ""
    # Comma separated sender domains that must never be auto-processed.
    SERVICE_SENDER_DOMAIN_BLOCKLIST: str = ""
    # Your website domain(s) or brand tokens (comma separated). Used as a strong relevance signal.
    SERVICE_BRAND_TOKENS: str = ""
    # Minimum score required to treat an email as relevant (single keyword = 1; Re: thread = +1).
    RELEVANCE_THRESHOLD: int = 1

    # Reply behavior
    REPLY_MODE: Literal["draft", "send", "both"] = "send"
    DRAFTS_FOLDER_LABEL: str = "Drafts"  # informational; Gmail API drafts are separate

    # Outbound transport
    SEND_TRANSPORT: Literal["gmail_api", "smtp"] = "gmail_api"

    # SMTP (optional outbound transport)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: Optional[SecretStr] = None
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    SMTP_VERIFY_TLS: bool = True
    # Optional: override hostname used for TLS SNI + certificate hostname verification.
    # Useful when SMTP_HOST is an alias/CNAME but the cert is issued for a different name.
    SMTP_TLS_SERVERNAME: str = ""
    SMTP_FROM_EMAIL: str = ""  # if empty, use SMTP_USERNAME then GMAIL_ADDRESS (see outbound_from_email)

    # IMAP (read inbox on dashboard when Gmail API is not used — same mailbox as SMTP)
    IMAP_HOST: str = ""
    IMAP_PORT: int = 993
    IMAP_USERNAME: str = ""
    IMAP_PASSWORD: Optional[SecretStr] = None
    IMAP_MAILBOX: str = "INBOX"
    IMAP_VERIFY_TLS: bool = True
    IMAP_TLS_SERVERNAME: str = ""

    # LLM (OpenAI only)
    # Support both our preferred name (`LLM_API_KEY`) and the common OpenAI name (`OPENAI_API_KEY`).
    # This avoids confusion when users paste keys using the standard OpenAI env var.
    LLM_PROVIDER: Literal["openai"] = "openai"
    LLM_API_KEY: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("LLM_API_KEY", "OPENAI_API_KEY"),
    )
    LLM_MODEL: str = "gpt-4o-mini"
    LLM_ENDPOINT: Optional[str] = None
    LLM_TEMPERATURE: float = 0.2

    # Embeddings + Vector DB (Postgres + pgvector)
    VECTOR_DB_DSN: str = ""  # e.g. postgresql://user:pass@localhost:5432/email_agent
    EMBEDDING_MODEL: str = "text-embedding-3-small"
    EMBEDDING_DIM: int = 1536

    # Optional admin auth for endpoints (simple header check)
    ADMIN_API_KEY: Optional[SecretStr] = None

    WORKER_ONCE: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def _split_csv(self, raw: str) -> list[str]:
        return [p.strip() for p in (raw or "").replace("\n", ",").split(",") if p.strip()]

    def service_keywords(self) -> list[str]:
        # Allow space-separated phrases too by splitting on commas only.
        return [k.strip().lower() for k in self._split_csv(self.SERVICE_KEYWORDS)]

    def sender_allowlist(self) -> set[str]:
        return {d.lower() for d in self._split_csv(self.SERVICE_SENDER_DOMAIN_ALLOWLIST)}

    def sender_blocklist(self) -> set[str]:
        return {d.lower() for d in self._split_csv(self.SERVICE_SENDER_DOMAIN_BLOCKLIST)}

    def brand_tokens(self) -> list[str]:
        return [t.strip().lower() for t in self._split_csv(self.SERVICE_BRAND_TOKENS)]

    def gmail_scopes(self) -> list[str]:
        # Default scopes: read/modify labels + send messages + create drafts.
        default_scopes = [
            "https://www.googleapis.com/auth/gmail.modify",
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
        ]
        if not self.GOOGLE_SCOPES:
            return default_scopes
        # Allow passing space/comma separated scopes.
        raw = self.GOOGLE_SCOPES.replace(",", " ").split()
        return [s.strip() for s in raw if s.strip()]

    def outbound_from_email(self) -> str:
        if self.SEND_TRANSPORT == "smtp":
            # Prefer explicit From, then the SMTP login identity (must match many providers),
            # then legacy Gmail field — not the other way around (wrong From breaks send).
            return (
                (self.SMTP_FROM_EMAIL or "").strip()
                or (self.SMTP_USERNAME or "").strip()
                or (self.GMAIL_ADDRESS or "").strip()
            )
        return (self.GMAIL_ADDRESS or "").strip()

