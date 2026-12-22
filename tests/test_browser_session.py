from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ntu_cool_materials.browser_session import _cookie_header, _looks_like_login, refresh_headers_file
from ntu_cool_materials.session_client import CanvasSessionClient, read_headers_file


class BrowserSessionTests(unittest.TestCase):
    def test_browser_export_binds_custom_origin(self) -> None:
        base_url = "https://canvas.example"
        with tempfile.TemporaryDirectory() as temp, patch("playwright.sync_api.sync_playwright"), \
                patch("ntu_cool_materials.browser_session.launch_persistent_context") as launch:
            context = launch.return_value
            context.pages = []
            page = context.new_page.return_value
            page.url = base_url + "/courses"
            page.request.get.return_value.status = 200
            context.cookies.return_value = [{"name": "canvas_session", "value": "synthetic"}]
            path = Path(temp) / "headers.txt"
            self.assertTrue(refresh_headers_file(course_id=None, base_url=base_url,
                                                 profile_dir=Path(temp) / "profile", headers_path=path).logged_in)
            self.assertEqual(read_headers_file(path, base_url=base_url)["cookie"], "canvas_session=synthetic")
            with self.assertRaisesRegex(ValueError, "origin"):
                read_headers_file(path)

    def test_cookie_header(self) -> None:
        self.assertEqual(
            _cookie_header(
                [
                    {"name": "a", "value": "1"},
                    {"name": "b", "value": "2"},
                    {"name": "", "value": "ignored"},
                ]
            ),
            "a=1; b=2",
        )

    def test_looks_like_login(self) -> None:
        self.assertTrue(_looks_like_login("https://cool.ntu.edu.tw/login"))
        self.assertTrue(_looks_like_login("https://cool.ntu.edu.tw/oauth2/login"))
        self.assertFalse(_looks_like_login("https://cool.ntu.edu.tw/courses/57544/announcements"))

    def test_session_client_builds_course_url(self) -> None:
        client = CanvasSessionClient(base_url="https://cool.ntu.edu.tw", headers={"cookie": "a=b"})

        url = client._build_url(
            "/api/v1/courses",
            params=[("per_page", "100"), ("include[]", "term"), ("enrollment_state", "active")],
        )

        self.assertEqual(
            url,
            "https://cool.ntu.edu.tw/api/v1/courses?per_page=100&include%5B%5D=term&enrollment_state=active",
        )


if __name__ == "__main__":
    unittest.main()


class ChromeFallbackTests(unittest.TestCase):
    @patch("sys.platform", "win32")
    def test_spawn_unknown_uses_edge_if_chrome_missing(self):
        from ntu_cool_materials.browser_session import launch_persistent_context

        pw = Mock()
        launch = pw.chromium.launch_persistent_context
        launch.side_effect = [
            Exception("BrowserType.launch_persistent_context: spawn UNKNOWN\nCall log:\n - <launching> chrome.exe"),
            Exception("Chromium distribution 'chrome' is not found"),
            "edge context",
        ]
        with patch("builtins.print"):
            result = launch_persistent_context(pw, Path("p/profile"), headless=False, accept_downloads=False)
        self.assertEqual(result, "edge context")
        for call, channel in zip(launch.call_args_list[1:], ["chrome", "msedge"], strict=True):
            self.assertEqual(call.kwargs["channel"], channel)
            self.assertEqual(Path(call.kwargs["user_data_dir"]), Path("p/profile_" + channel))
            self.assertTrue(call.kwargs["chromium_sandbox"])
            self.assertFalse(call.kwargs["headless"])
            self.assertFalse(call.kwargs["accept_downloads"])

    @patch("sys.platform", "win32")
    def test_launch_failure_reports_each_cause_without_call_logs(self):
        from ntu_cool_materials.browser_session import BrowserSessionError, launch_persistent_context

        pw = Mock()
        pw.chromium.launch_persistent_context.side_effect = [
            Exception(reason + "\nCall log:\n - <launching> ...")
            for reason in ["spawn UNKNOWN", "chrome missing", "edge missing"]
        ]
        with patch("builtins.print"), self.assertRaises(BrowserSessionError) as error:
            launch_persistent_context(pw, Path("profile"))
        for reason in ["spawn UNKNOWN", "chrome missing", "edge missing"]:
            self.assertIn(reason, str(error.exception))
        self.assertNotIn("Call log", str(error.exception))

    def test_failed_relogin_does_not_repeat_original_401(self):
        from argparse import Namespace
        from io import StringIO
        from ntu_cool_materials import cli

        with tempfile.TemporaryDirectory() as temp, patch.object(cli, "auto_update_dependencies"), \
                patch.object(cli, "ensure_ready"), \
                patch("ntu_cool_materials.ntu_credentials.offer_credentials"), \
                patch.object(cli, "CanvasSessionClient") as client, patch.object(cli, "read_headers_file"), \
                patch.object(cli, "open_browser_session", side_effect=RuntimeError("spawn UNKNOWN")), \
                patch("sys.stdout", new_callable=StringIO) as output:
            headers = Path(temp) / "headers"
            headers.touch()
            args = Namespace(headers_file=headers, youtube_cookies="yt", profile_dir=temp, lang=cli.get_lang(),
                             storage="local", refresh_session=False, state="active")
            client.return_value.list_courses.side_effect = cli.CanvasAPIError("HTTP 401", status_code=401)
            self.assertEqual(cli._cmd_pick(cli.DEFAULT_BASE_URL, args), 1)
            self.assertIn("spawn UNKNOWN", output.getvalue())
            self.assertNotIn("HTTP 401", output.getvalue())

    def test_blocked_chromium_falls_back_to_chrome_with_own_profile(self) -> None:
        from unittest import mock
        from ntu_cool_materials.browser_session import launch_persistent_context

        pw = mock.Mock()
        pw.chromium.launch_persistent_context.side_effect = [
            Exception("<process did exit: exitCode=3236495362, signal=null>"), "ctx"]
        with mock.patch("builtins.print"):
            ctx = launch_persistent_context(pw, Path("p/profile"), headless=False)
        self.assertEqual(ctx, "ctx")
        self.assertTrue(pw.chromium.launch_persistent_context.call_args_list[0].kwargs["chromium_sandbox"])
        retry = pw.chromium.launch_persistent_context.call_args_list[1].kwargs
        self.assertTrue(retry["chromium_sandbox"])
        self.assertEqual(retry["channel"], "chrome")
        self.assertEqual(Path(retry["user_data_dir"]), Path("p/profile_chrome"))

    def test_blocked_chrome_dll_falls_back_to_chrome(self) -> None:
        from ntu_cool_materials.browser_session import launch_persistent_context

        pw = Mock()
        pw.chromium.launch_persistent_context.side_effect = [
            Exception("BrowserType.launch_persistent_context: Target page, context or browser has been closed\n"
                      "Browser logs:\nFailed to load Chrome DLL from chrome.dll: 應用程式控制原則已封鎖此檔案。 (0x11C7)\n"
                      "<process did exit: exitCode=7, signal=null>"), "ctx"]
        with patch("builtins.print"):
            self.assertEqual(launch_persistent_context(pw, Path("p/profile")), "ctx")
        self.assertEqual(pw.chromium.launch_persistent_context.call_args.kwargs["channel"], "chrome")

    def test_other_launch_errors_are_not_retried(self) -> None:
        from unittest import mock
        from ntu_cool_materials.browser_session import launch_persistent_context

        pw = mock.Mock()
        pw.chromium.launch_persistent_context.side_effect = Exception("boom")
        with self.assertRaisesRegex(Exception, "boom"):
            launch_persistent_context(pw, Path("p/profile"))
        self.assertEqual(pw.chromium.launch_persistent_context.call_count, 1)
