import sys
from pathlib import Path
import os
import tempfile
import unittest

# Ensure `src/` is importable when running tests directly.
_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
sys.path.insert(0, str(_SRC))

from email_automation.state_store import StateStore


class TestStateStore(unittest.TestCase):
    def test_mark_and_has_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "state.db")
            store = StateStore(db_path=db_path)

            self.assertFalse(store.has_processed("msg-1"))
            store.mark_processed(message_id="msg-1", action="send", reply_subject="subj")
            self.assertTrue(store.has_processed("msg-1"))

            store.close()


if __name__ == "__main__":
    unittest.main()
