import contextlib
import io
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

from ntu_cool_materials import cli
from ntu_cool_materials.gemini_notebook import GeminiNotebookError
from ntu_cool_materials.gemini_notebook_api import api_client_context
from ntu_cool_materials.gemini_notebook_flow import guided_import, select_course_folder


class PublicFlowTests(unittest.TestCase):
    def test_guide_routes_directly_to_api_without_mode_prompt(self):
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), \
             patch("builtins.input") as ask, \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", return_value=0) as run:
            self.assertEqual(guided_import(self.root), 0)
        ask.assert_not_called()
        self.assertEqual(run.call_args.args[0], self.root)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        for i in range(3):
            (self.root / f"lecture{i}.md").write_text(f"Lecture {i}", encoding="utf-8")
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))

    def test_removed_modes_are_rejected(self):
        for flag in ("--manual", "--extension", "--browser"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                cli.main(["gemini-notebook", "--course-dir", str(self.root), flag])

    def test_failed_import_keeps_materials_and_prints_retry_command(self):
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=False), \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", side_effect=GeminiNotebookError("API failed")):
            self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root)]), 1)
        self.assertIn("API failed", self.output.getvalue())
        self.assertIn(f'gemini-notebook --course-dir "{self.root}"', self.output.getvalue())

    def test_missing_package_explains_how_to_install(self):
        with patch.dict(sys.modules, {"notebooklm": None}):
            with self.assertRaises(GeminiNotebookError) as caught:
                api_client_context()
        self.assertIn("get-class-material[gemini-notebook]", str(caught.exception))
        self.assertIn(sys.executable, str(caught.exception))

    def test_guide_passes_source_options_to_api(self):
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", return_value=0) as run:
            guided_import(self.root, include_media=True, max_sources=17)
        self.assertTrue(run.call_args.kwargs["include_media"])
        self.assertEqual(run.call_args.kwargs["max_sources"], 17)

    def test_skipped_files_are_grouped_in_preview_and_empty_guided_import(self):
        for path in self.root.glob("*.md"):
            path.unlink()
        for name in ("a.pdf", "b.pdf"):
            (self.root / name).touch()
        (self.root / "slides.xyz").write_text("slides", encoding="utf-8")

        for mode, extra in (("--dry-run", []), ("--dry-run", ["--show-skipped"]),
                            ("--guide", ["--show-skipped"])):
            with self.subTest(mode=mode, extra=extra), contextlib.redirect_stdout(io.StringIO()) as output, \
                 patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True):
                self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root), mode, *extra]), 0)
                lines = output.getvalue()
                self.assertEqual(lines.count("略過的檔案（共 3 個）"), 1)
                if extra:
                    self.assertIn("空檔案（2 個）\n    - a.pdf\n    - b.pdf", lines)
                    self.assertIn("Gemini Notebook 不支援的格式（1 個）\n    - slides.xyz", lines)
                else:
                    self.assertIn("--show-skipped", lines)
                    self.assertNotIn("a.pdf", lines)
                    self.assertNotIn("slides.xyz", lines)

    def test_guide_hashes_each_file_only_once(self):
        from ntu_cool_materials import gemini_notebook_api, gemini_notebook_plan
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), \
             patch.object(gemini_notebook_plan, "sha256_file", wraps=gemini_notebook_plan.sha256_file) as hashed, \
             patch.object(gemini_notebook_api, "GeminiNotebookAPIAdapter") as adapter:
            session = adapter.return_value.__enter__.return_value
            session.open_notebook.return_value = "https://notebook.google.com/notebook/x"
            session.source_count.return_value = 0
            session.ready_sources.return_value = {}
            session.failed_titles = set()
            guided_import(self.root, max_sources=10)
        adapter.assert_called_once()
        self.assertEqual(hashed.call_count, 3)

    def test_english_ui_covers_gemini_notebook_messages(self):
        from ntu_cool_materials.i18n import set_lang
        self.addCleanup(set_lang, "zh")
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=False), \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", side_effect=GeminiNotebookError("API failed")):
            self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root), "--lang", "en"]), 1)
        self.assertIn("Gemini Notebook import incomplete: API failed", self.output.getvalue())
        (self.root / "slides.xyz").write_text("x", encoding="utf-8")
        from ntu_cool_materials.gemini_notebook import build_import_plan
        self.assertIn(("slides.xyz", "format Gemini Notebook doesn't support"), build_import_plan(self.root).skipped)

    def test_existing_notebook_url_passed_to_api(self):
        url = "https://notebooklm.google.com/notebook/example"
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", return_value=0) as automatic:
            self.assertEqual(guided_import(self.root, notebook_url=url), 0)
        self.assertEqual(automatic.call_args.kwargs["notebook_url"], url)

    def test_api_failure_propagates_without_extra_prompt(self):
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), patch("builtins.input") as ask, \
             patch("ntu_cool_materials.gemini_notebook_api.run_api_import", side_effect=GeminiNotebookError("API failed")):
            with self.assertRaises(GeminiNotebookError):
                guided_import(self.root)
        ask.assert_not_called()

    def test_noninteractive_no_folder_fails_without_prompt(self):
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=False), patch("builtins.input") as ask:
            self.assertEqual(cli.main(["gemini-notebook"]), 1)
        ask.assert_not_called()

    def test_picker_ignores_hidden_folders(self):
        (self.root / ".secrets").mkdir()
        course = self.root / "My course"
        course.mkdir()
        with patch("ntu_cool_materials.console.stdin_is_interactive", return_value=True), patch("builtins.input", return_value="1"):
            self.assertEqual(select_course_folder(self.root), course)


def setUpModule():
    # A Google Drive choice saved on the developer's machine must not reach these tests.
    patcher = unittest.mock.patch("ntu_cool_materials.drive_sync.saved_storage", return_value="local")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


if __name__ == "__main__":
    unittest.main()
