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

    # Reply behavior
    REPLY_MODE: Literal["draft", "send", "both"] = "send"
    DRAFTS_FOLDER_LABEL: str = "Drafts"  # informational; Gmail API drafts are separate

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

    # Optional admin auth for endpoints (simple header check)
    ADMIN_API_KEY: Optional[SecretStr] = None

    WORKER_ONCE: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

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

