import sys
from pathlib import Path
import os
import unittest

# Ensure `src/` is importable when running tests directly.
_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
sys.path.insert(0, str(_SRC))

from email_automation.email_types import InboundEmail
from email_automation.relevance import is_website_related
from email_automation.settings import Settings


def make_settings(**overrides) -> Settings:
    base_env = {
        "GMAIL_ADDRESS": "tareqazuday11@gmail.com",
        "IMAP_POLL_SECONDS": "120",
        "FLASK_HOST": "127.0.0.1",
        "FLASK_PORT": "5000",
        "FLASK_DEBUG": "false",
        "GOOGLE_CLIENT_SECRET_FILE": "client_secret.json",
        "GOOGLE_TOKEN_FILE": "data/token.json",
        "REPLY_MODE": "send",
        "LLM_PROVIDER": "openai",
    }
    base_env.update({k: str(v) for k, v in overrides.items()})
    os.environ.update(base_env)
    return Settings()


class TestRelevance(unittest.TestCase):
    def test_relevant_when_service_keywords_present(self):
        settings = make_settings(RELEVANCE_THRESHOLD=2, SERVICE_KEYWORDS="website, pricing", SERVICE_BRAND_TOKENS="example.com")
        email = InboundEmail(
            gmail_message_id="m1",
            gmail_thread_id="t1",
            from_email="user@random.com",
            subject="Issue with example.com hosting",
            message_id="<x>",
            body_text="Please help with the website.",
        )
        ok, breakdown = is_website_related(email, settings)
        self.assertTrue(ok)
        self.assertGreaterEqual(breakdown["score"], breakdown["threshold"])

    def test_reply_thread_gets_score_boost(self):
        settings = make_settings(RELEVANCE_THRESHOLD=1, SERVICE_KEYWORDS="website")
        email = InboundEmail(
            gmail_message_id="m3",
            gmail_thread_id="t3",
            from_email="user@random.com",
            subject="Re: hello there",
            message_id="<z>",
            body_text="No service keywords in body.",
        )
        ok, breakdown = is_website_related(email, settings)
        self.assertTrue(ok)
        self.assertIn("reply_thread", " ".join(breakdown["matches"]))

    def test_not_relevant_for_random_chat(self):
        settings = make_settings(RELEVANCE_THRESHOLD=3, SERVICE_KEYWORDS="website, service", SERVICE_BRAND_TOKENS="mybrand.com")
        email = InboundEmail(
            gmail_message_id="m2",
            gmail_thread_id="t2",
            from_email="user@random.com",
            subject="Hello",
            message_id="<y>",
            body_text="Just saying hi.",
        )
        ok, breakdown = is_website_related(email, settings)
        self.assertFalse(ok)
        self.assertLess(breakdown["score"], breakdown["threshold"])


if __name__ == "__main__":
    unittest.main()

