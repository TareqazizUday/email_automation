"""Gmail OAuth token validation — shared by Flask routes and run.py worker."""

from __future__ import annotations

import os
from typing import Optional

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials

from .settings import Settings


def gmail_oauth_try(settings: Settings) -> tuple[bool, Optional[str]]:
    """Return (connected, error_message_if_failed)."""
    token_path = settings.GOOGLE_TOKEN_FILE
    if not os.path.exists(token_path):
        return False, None
    try:
        creds = Credentials.from_authorized_user_file(token_path, scopes=settings.gmail_scopes())
        if creds.expired and creds.refresh_token:
            creds.refresh(GoogleAuthRequest())
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        ok = bool(creds and creds.valid)
        return ok, None
    except Exception as e:
        return False, str(e)


def gmail_oauth_ready(settings: Settings) -> bool:
    ok, _ = gmail_oauth_try(settings)
    return ok
