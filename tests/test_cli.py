"""Tests for the main CLI and picker, including Windows stream handling."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

from ntu_cool_materials import cli


@contextlib.contextmanager
def _chdir(path: str):
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


class OutputDirectoryTests(unittest.TestCase):
    def test_documents_takes_priority_as_soon_as_its_library_exists(self):
        with tempfile.TemporaryDirectory() as tmp, _chdir(tmp):
            old = Path("ntu-cool-gcm_material")
            documents = Path(tmp) / "Documents"
            with mock.patch.object(cli, "_default_documents_root", return_value=documents):
                self.assertEqual(cli._resolve_output_dir(None), documents / "gcm_material")
                old.mkdir()
                self.assertEqual(cli._resolve_output_dir(None), old)
                (documents / old).mkdir(parents=True)  # library from before the rename
                self.assertEqual(cli._resolve_output_dir(None), documents / old)
                (documents / "gcm_material").mkdir()
                self.assertEqual(cli._resolve_output_dir(None), documents / "gcm_material")
                self.assertEqual(cli._resolve_output_dir("custom"), Path("custom"))


class VersionTests(unittest.TestCase):
    """The main CLI and picker aliases report the installed package version."""

    def test_version_string_matches_package_metadata(self) -> None:
        from importlib.metadata import version
        self.assertEqual(cli._version_string(), version("get-class-material"))

    def test_top_level_version_flag_prints_and_exits_zero(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn(cli._version_string(), buf.getvalue())

    def test_pick_main_intercepts_long_version(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.pick_main(["--version"])
        self.assertEqual(rc, 0)
        self.assertIn("get-class-material", buf.getvalue())
        self.assertIn(cli._version_string(), buf.getvalue())

    def test_pick_main_intercepts_short_V(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.pick_main(["-V"])
        self.assertEqual(rc, 0)
        self.assertIn(cli._version_string(), buf.getvalue())


class SecretsDirTests(unittest.TestCase):
    """Regression for the `WinError 5 存取被拒: '.secrets'` crash: launching
    from a non-writable dir (C:\\WINDOWS\\system32) used to fail because
    .secrets was created relative to the CWD. Secrets now anchor to home
    unless a ./.secrets already exists (existing users / repo devs)."""

    def test_no_local_secrets_uses_home(self) -> None:
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as home:
            with _chdir(cwd), mock.patch.object(cli.Path, "home", return_value=Path(home)):
                result = cli._secrets_dir()
            self.assertEqual(result, Path(home) / ".ntu-cool-gcm" / ".secrets")

    def test_existing_local_secrets_wins(self) -> None:
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as home:
            (Path(cwd) / ".secrets").mkdir()
            with _chdir(cwd), mock.patch.object(cli.Path, "home", return_value=Path(home)):
                result = cli._secrets_dir()
            self.assertEqual(result, Path(".secrets"))

    def test_parser_defaults_resolve_under_home_when_no_local_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as home:
            with _chdir(cwd), mock.patch.object(cli.Path, "home", return_value=Path(home)):
                parser = cli._build_parser()
                args = parser.parse_args(["pick"])
            base = str(Path(home) / ".ntu-cool-gcm" / ".secrets")
            self.assertTrue(args.headers_file.startswith(base), args.headers_file)
            self.assertTrue(args.profile_dir.startswith(base), args.profile_dir)
            self.assertTrue(args.youtube_cookies.startswith(base), args.youtube_cookies)


class ParentShellTests(unittest.TestCase):
    """Quitting `pick` closes the terminal by killing its shell. Anything else
    (Windows Terminal, explorer.exe) must never be the target."""

    def test_console_script_shim_closes_the_shell_above_it(self) -> None:
        procs = {10: (5, "ntu-cool-gcm.exe"), 5: (2, "powershell.exe"), 2: (1, "windowsterminal.exe")}
        self.assertEqual(cli._find_parent_shell(10, procs.get), 5)

    def test_python_dash_m_closes_the_shell_itself(self) -> None:
        procs = {5: (2, "pwsh.exe"), 2: (1, "explorer.exe")}
        self.assertEqual(cli._find_parent_shell(5, procs.get), 5)

    def test_never_targets_terminal_host_or_explorer(self) -> None:
        procs = {7: (3, "code.exe"), 3: (2, "explorer.exe"), 2: (1, "windowsterminal.exe")}
        self.assertIsNone(cli._find_parent_shell(7, procs.get))

    def test_unknown_process_is_left_alone(self) -> None:
        self.assertIsNone(cli._find_parent_shell(7, {}.get))


class LoginBrowserLifetimeTests(unittest.TestCase):
    def test_completed_login_closes_visible_browser(self) -> None:
        browser = mock.MagicMock()
        self.assertIsNone(cli._close_completed_login(browser))
        browser.close.assert_called_once_with()

    def test_no_login_browser_is_a_noop(self) -> None:
        self.assertIsNone(cli._close_completed_login(None))


class PickGeminiNotebookBatchTests(unittest.TestCase):
    """Multi-course picks must ask about Gemini Notebook once, after every
    download, and still offer courses that had a few failed items."""

    COURSES = [{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"}, {"id": 3, "name": "Gamma"}]

    def _run_pick(self, answers: list[str]) -> tuple[list[Path], list[str]]:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(cli, "_secrets_dir", return_value=tmp / ".secrets"))
        headers = tmp / "headers.txt"
        headers.write_text("cookie: x\n", encoding="utf-8")
        args = cli._build_parser().parse_args([
            "pick", "--headers-file", str(headers), "--out", str(tmp / "out"), "--keep-terminal",
        ])

        def fake_download_course(*, course_id, **_kwargs):
            stats = mock.Mock(successful=course_id != "1")  # Alpha has a failed item
            return mock.Mock(course_dir=tmp / course_id, stats=stats)

        client = mock.Mock()
        client.check_auth.return_value = "ok"
        client.list_courses.return_value = self.COURSES
        imported: list[Path] = []
        prompts: list[str] = []

        def fake_input(prompt: str = "") -> str:
            prompts.append(prompt)
            return answers.pop(0)

        with mock.patch.object(cli, "ensure_ready", return_value=True), \
                mock.patch("ntu_cool_materials.ntu_credentials.offer_credentials"), \
                mock.patch.object(cli, "check_for_update", return_value=None), \
                mock.patch.object(cli, "auto_update_dependencies"), \
                mock.patch.object(cli, "CanvasSessionClient", return_value=client), \
                mock.patch.object(cli, "read_headers_file", return_value={}), \
                mock.patch.object(cli, "download_course", side_effect=fake_download_course), \
                mock.patch.object(cli, "_cmd_gemini_notebook",
                                  side_effect=lambda d, *_a, **_k: imported.append(d) or 0), \
                mock.patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), \
                mock.patch("ntu_cool_materials.gemini_notebook_api.api_available", return_value=True), \
                mock.patch("builtins.input", side_effect=fake_input), \
                contextlib.redirect_stdout(io.StringIO()):
            cli._cmd_pick("https://cool.ntu.edu.tw", args)
        return imported, prompts

    def test_batch_asks_once_after_all_downloads(self) -> None:
        imported, prompts = self._run_pick(["1 2 3", "1 3", "q"])
        tmp = imported[0].parent
        self.assertEqual(imported, [tmp / "1", tmp / "3"])
        notebook_prompts = [p for p in prompts if "Gemini Notebook" in p]
        self.assertEqual(len(notebook_prompts), 1)

    def test_batch_all_imports_every_course(self) -> None:
        imported, _ = self._run_pick(["a", "a", "q"])
        self.assertEqual([p.name for p in imported], ["1", "2", "3"])

    def test_batch_enter_skips_import(self) -> None:
        imported, _ = self._run_pick(["1 2", "", "q"])
        self.assertEqual(imported, [])

    def test_single_course_with_failed_item_is_still_offered(self) -> None:
        imported, _ = self._run_pick(["1", "y", "q"])
        self.assertEqual([p.name for p in imported], ["1"])

    def test_invalid_indices_reprompt_and_mixed_separators_preserve_selection_order(self):
        imported, _ = self._run_pick(["0", "1,4", "-1", "x", "３, 1 ３", "a", "q"])
        self.assertEqual([p.name for p in imported], ["3", "1"])

    def test_non_decimal_digit_reprompts_before_next_valid_selection(self):
        imported, _ = self._run_pick(["²", "2", "y", "q"])
        self.assertEqual([p.name for p in imported], ["2"])

    def test_excessively_long_course_number_reprompts(self):
        imported, _ = self._run_pick(["9" * 5000, "2", "y", "q"])
        self.assertEqual([p.name for p in imported], ["2"])


class ForceUtf8StreamsTests(unittest.TestCase):
    def test_reconfigures_stdout_and_stderr_to_utf8(self) -> None:
        # TextIOWrapper exposes reconfigure() the same way real sys.stdout does.
        # Starting from cp1252 mirrors what GitHub's Windows runner gives us.
        fake_stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        fake_stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with mock.patch.object(cli.sys, "stdout", fake_stdout), mock.patch.object(cli.sys, "stderr", fake_stderr):
            cli._force_utf8_streams()
            self.assertEqual(fake_stdout.encoding.lower().replace("-", ""), "utf8")
            self.assertEqual(fake_stderr.encoding.lower().replace("-", ""), "utf8")

    def test_can_write_check_glyph_after_reconfigure(self) -> None:
        # The exact regression we're guarding: 'charmap' codec can't encode '✓'.
        buf = io.BytesIO()
        fake_stdout = io.TextIOWrapper(buf, encoding="cp1252")
        with mock.patch.object(cli.sys, "stdout", fake_stdout):
            cli._force_utf8_streams()
            cli.sys.stdout.write("✓ ready\n")
            cli.sys.stdout.flush()
        self.assertIn("✓ ready", buf.getvalue().decode("utf-8"))

    def test_handles_streams_without_reconfigure(self) -> None:
        """Some launch contexts (Windows services, captured pipes in unusual
        test rigs) hand back stream objects that lack `reconfigure`. Helper
        must no-op silently rather than AttributeError."""
        class NoReconfigure:
            encoding = "ascii"
        with (
            mock.patch.object(cli.sys, "stdout", NoReconfigure()),
            mock.patch.object(cli.sys, "stderr", NoReconfigure()),
        ):
            cli._force_utf8_streams()  # should not raise

    def test_swallows_reconfigure_errors(self) -> None:
        """A pipe error during stream setup leaves the CLI free to continue."""
        class RaisingStream:
            encoding = "ascii"
            def reconfigure(self, **kwargs):
                raise OSError("pipe closed")
        with (
            mock.patch.object(cli.sys, "stdout", RaisingStream()),
            mock.patch.object(cli.sys, "stderr", RaisingStream()),
        ):
            cli._force_utf8_streams()  # should not raise


def setUpModule():
    # A Google Drive choice saved on the developer's machine must not reach these tests.
    patcher = unittest.mock.patch("ntu_cool_materials.drive_sync.saved_storage", return_value="local")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


if __name__ == "__main__":
    unittest.main()
