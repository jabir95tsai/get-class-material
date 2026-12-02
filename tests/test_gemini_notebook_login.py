import sys
import unittest
from unittest.mock import patch

from playwright.sync_api import BrowserType

from ntu_cool_materials import gemini_notebook_login


class GeminiNotebookLoginTests(unittest.TestCase):
    def test_login_launch_is_sandboxed_without_bound_sessions(self) -> None:
        seen = {}

        def fake_cli():
            BrowserType.launch_persistent_context(None, user_data_dir="p", args=["--keep"])

        def record(self, **kwargs):
            seen.update(kwargs)

        with patch.object(BrowserType, "launch_persistent_context", record), \
             patch("notebooklm.notebooklm_cli.main", fake_cli), \
             patch.object(sys, "argv", ["prog"]):
            gemini_notebook_login.main()
            self.assertEqual(sys.argv, ["prog"])
        self.assertTrue(seen["chromium_sandbox"])
        self.assertEqual(seen["args"], ["--keep", gemini_notebook_login.DISABLE_BOUND_SESSIONS])


if __name__ == "__main__":
    unittest.main()
