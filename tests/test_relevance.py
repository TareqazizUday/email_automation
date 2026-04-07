import os
import unittest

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
    def test_recent_mail_always_relevant(self):
        settings = make_settings()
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
        self.assertGreaterEqual(breakdown["score"], 1)
        self.assertEqual(breakdown["matches"], ["all_recent_mail"])

    def test_any_content_is_relevant(self):
        settings = make_settings()
        email = InboundEmail(
            gmail_message_id="m2",
            gmail_thread_id="t2",
            from_email="user@random.com",
            subject="Hello",
            message_id="<y>",
            body_text="Just saying hi.",
        )
        ok, breakdown = is_website_related(email, settings)
        self.assertTrue(ok)
        self.assertGreaterEqual(breakdown["score"], breakdown["threshold"])


if __name__ == "__main__":
    unittest.main()

