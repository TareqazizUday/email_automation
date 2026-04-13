from __future__ import annotations

import sys
from pathlib import Path

import pytest

# project src on path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from email_automation.imap_mailbox import effective_imap_host, imap_inbox_ready
from email_automation.settings import Settings


def test_effective_imap_derived_from_smtp() -> None:
    s = Settings.model_validate(
        {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_USERNAME": "a@example.com",
            "SMTP_PASSWORD": "x",
            "IMAP_HOST": "",
        }
    )
    assert effective_imap_host(s) == "imap.example.com"


def test_effective_imap_when_same_as_smtp_ignored() -> None:
    s = Settings.model_validate(
        {
            "SMTP_HOST": "smtp.timerni.com",
            "IMAP_HOST": "smtp.timerni.com",
        }
    )
    assert effective_imap_host(s) == "imap.timerni.com"


def test_effective_imap_smtp_prefix_rewritten() -> None:
    s = Settings.model_validate(
        {
            "SMTP_HOST": "smtp.other.com",
            "IMAP_HOST": "smtp.timerni.com",
        }
    )
    assert effective_imap_host(s) == "imap.timerni.com"


def test_imap_inbox_ready_requires_password() -> None:
    s = Settings.model_validate(
        {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_USERNAME": "a@example.com",
            "SMTP_PASSWORD": "",
            "IMAP_HOST": "",
        }
    )
    assert imap_inbox_ready(s) is False


def test_imap_inbox_ready_with_creds() -> None:
    s = Settings.model_validate(
        {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_USERNAME": "a@example.com",
            "SMTP_PASSWORD": "secret",
            "IMAP_HOST": "",
        }
    )
    assert imap_inbox_ready(s) is True
