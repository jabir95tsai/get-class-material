import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from test_drive_sync import FakeDrive, quiet
from ntu_cool_materials import cli, drive_sync as ds, gemini_notebook_api as api
from ntu_cool_materials.gemini_notebook_models import GeminiNotebookError


class TransferOrderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(quiet())
        self.enterContext(patch.object(ds, "_home", return_value=self.root / "config"))
        self.enterContext(patch.object(cli, "_drive_courses", {}))
        self.drive = FakeDrive()
        self.connect = self.enterContext(patch.object(ds, "connect", return_value=self.drive))
        self.local = self.root / "library" / "Course (1)"
        self.local.mkdir(parents=True)
        (self.local / "local.pdf").write_bytes(b"original")
        self.staged = ds.staging_root() / self.local.name
        self.addCleanup(ds._remove_uploaded)

    def test_no_local_upload_before_or_after_failed_verification(self):
        for storage in ("local", "drive", "both"):
            with self.subTest(storage=storage), patch.object(cli, "_run_gemini_notebook", return_value=1):
                args = Namespace(storage=storage, verify_only=True, dry_run=False)
                self.assertEqual(cli._cmd_gemini_notebook(self.local, args), 1)
                self.assertFalse(self.drive.items)
        self.connect.assert_not_called()

    def test_preview_remote_video_uses_metadata_only(self):
        course = ds.DriveCourse.open(self.drive, self.local.name)
        self.drive.add(course.folder_id, "lecture.mp4", "video/mp4", b"movie")
        self.drive.add(course.folder_id, ".record", "application/octet-stream", b"file")
        with patch.object(self.drive, "download", wraps=self.drive.download) as download, \
                patch("ntu_cool_materials.gemini_notebook_plan._split_into_plan", return_value=[]) as split:
            rc = cli.main(["gemini-notebook", "--storage", "drive", "--course-id", "1", "--dry-run"])
        self.assertEqual(rc, 0)
        download.assert_not_called()
        split.assert_not_called()
        self.assertFalse(self.staged.exists())

    def test_cancel_before_media_and_excel_processing(self):
        (self.local / "lecture.mp4").write_bytes(b"movie")
        (self.local / "book.xlsx").write_bytes(b"workbook")
        with patch.object(api, "GeminiNotebookAPIAdapter") as adapter, \
                patch.object(api, "convert_spreadsheets") as convert, \
                patch("ntu_cool_materials.gemini_notebook_plan._split_into_plan", return_value=[]) as split:
            adapter.return_value.__enter__.return_value.open_notebook.side_effect = GeminiNotebookError("cancel")
            with self.assertRaisesRegex(GeminiNotebookError, "cancel"):
                api.run_api_import(self.local, interactive=True, max_sources=10)
        convert.assert_not_called()
        split.assert_not_called()

    def test_declined_migration_excludes_old_files_on_later_sync(self):
        with patch.object(ds, "drive_available", return_value=True), \
                patch.object(cli.console, "stdin_is_interactive", return_value=True), \
                patch.object(cli.console, "choose", return_value="n"):
            self.assertEqual(cli._set_storage("both", str(self.local.parent)), 0)
        self.connect.assert_not_called()
        args = Namespace(storage=None)
        (self.local / "new.pdf").write_bytes(b"new")
        self.assertEqual(cli._finish_drive(self.local, [], args), 0)
        self.assertEqual(list(self.drive.data.values()), [b"new"])
        (self.local / "local.pdf").write_bytes(b"updated")
        self.assertEqual(cli._finish_drive(self.local, [], args), 0)
        self.assertCountEqual(self.drive.data.values(), [b"updated", b"new"])

    def test_cleanup_preserves_partial_and_changed_files(self):
        self.staged.mkdir(parents=True)
        for name in ("video.part", "video.part.json", "finished.pdf", "edited.md"):
            (self.staged / name).write_bytes(b"example")
        self.assertEqual(cli._finish_drive(self.staged, [], Namespace(storage="drive")), 0)
        (self.staged / "edited.md").write_bytes(b"more recent")
        ds._remove_uploaded()
        self.assertEqual(sorted(p.name for p in self.staged.iterdir()),
                         ["edited.md", "video.part", "video.part.json"])

    def test_upload_without_confirmed_bytes_cannot_remove_staging(self):
        self.staged.mkdir(parents=True)
        file = self.staged / "notes.pdf"
        file.write_bytes(b"abc")
        with patch.object(self.drive, "upload", return_value=None):
            self.assertEqual(cli._finish_drive(self.staged, [], Namespace(storage="drive")), 1)
        ds._remove_uploaded()
        self.assertTrue(file.exists())

    def test_import_only_syncs_changed_journal(self):
        course = ds.DriveCourse.open(self.drive, self.local.name)
        cli._drive_courses[self.local] = course
        def run(*args, **kw):
            (self.local / ".notebooklm-import.json").write_bytes(b"record")
            return 0
        with patch.object(cli, "_run_gemini_notebook", side_effect=run):
            self.assertEqual(cli._cmd_gemini_notebook(self.local, Namespace(storage="both")), 0)
        self.assertEqual(list(self.drive.data.values()), [b"record"])

    def test_no_media_setup_when_skipping_videos(self):
        from ntu_cool_materials import doctor
        with patch.object(doctor, "check_yt_dlp") as yt, patch.object(doctor, "check_node") as node, \
                patch.object(doctor, "check_ffmpeg") as ffmpeg, patch.object(doctor, "check_playwright_chromium"), \
                patch.object(doctor, "check_scripts_on_path"):
            doctor.ensure_ready(scope="base")
        for tool in (yt, node, ffmpeg):
            tool.assert_not_called()

    def test_full_notebook_does_not_download_or_convert_remote_video(self):
        course = ds.DriveCourse.open(self.drive, self.local.name)
        self.drive.add(course.folder_id, "video.mp4", "video/mp4", b"lecture")
        with patch.object(api, "GeminiNotebookAPIAdapter") as adapter, \
                patch.object(self.drive, "download") as download, \
                patch("ntu_cool_materials.gemini_notebook_plan._split_into_plan") as split:
            session = adapter.return_value.__enter__.return_value
            session.open_notebook.return_value = "https://notebooklm.google.com/notebook/example"
            session.source_count.return_value = 1
            with self.assertRaisesRegex(GeminiNotebookError, "上限|full"):
                api.run_api_import(self.local, drive=course, max_sources=1)
        download.assert_not_called()
        split.assert_not_called()

    def test_cloud_verification_never_downloads_media_or_creates_folders(self):
        course = ds.DriveCourse.open(self.drive, self.local.name)
        self.drive.add(course.folder_id, "lecture.mp4", "video/mp4", b"movie")
        self.drive.add(course.folder_id, "grades.xlsx", "application/octet-stream", b"excel")
        with patch.object(api, "GeminiNotebookAPIAdapter") as adapter, \
                patch.object(self.drive, "download") as download, patch.object(self.drive, "upload") as upload, \
                patch.object(self.drive, "create_folder") as create, patch.object(api, "convert_spreadsheets") as convert:
            session = adapter.return_value.__enter__.return_value
            session.open_notebook.side_effect = GeminiNotebookError("no mapping")
            self.assertEqual(cli.main(["gemini-notebook", "--storage", "drive", "--course-id", "1", "--verify-only"]), 1)
            session.open_notebook.assert_called_once()
        for action in (download, upload, create, convert):
            action.assert_not_called()
        self.assertFalse(self.staged.exists())

    def test_cancelled_notebook_selection_cannot_push_local_course(self):
        with patch.object(cli, "_run_gemini_notebook", return_value=1):
            self.assertEqual(cli._cmd_gemini_notebook(self.local, Namespace(storage="both")), 1)
        self.assertFalse(self.drive.items)

    def test_staging_uses_upload_checksum_without_second_tree_walk(self):
        self.staged.mkdir(parents=True)
        (self.staged / "slides.pdf").write_bytes(b"slides")
        course = ds.DriveCourse.open(self.drive, self.local.name)
        with patch.object(self.drive, "children", wraps=self.drive.children) as listing:
            self.assertEqual(course.push(self.staged), 1)
            self.assertEqual(listing.call_count, 1)
        ds._remove_uploaded()
        self.assertFalse(self.staged.exists())

    def test_reject_wrong_checksum_with_correct_size(self):
        self.staged.mkdir(parents=True)
        file = self.staged / "slides.pdf"
        file.write_bytes(b"slides")
        with patch.object(self.drive, "upload", return_value={"size": "6", "sha256Checksum": "0" * 64}):
            self.assertEqual(cli._finish_drive(self.staged, [], Namespace(storage="drive")), 1)
        ds._remove_uploaded()
        self.assertEqual(file.read_bytes(), b"slides")

    def test_fully_cached_video_requires_no_media_setup(self):
        from ntu_cool_materials import course_pipeline as pipeline
        from unittest.mock import Mock
        setup = Mock()
        item = {"title": "A", "type": "ExternalUrl", "external_url": "https://youtu.be/aaaaaaaaaaa"}
        week = pipeline.WeekPlan("week", {"id": 1, "items": [item]}, self.local / "week")
        week.week_dir.mkdir()
        plan = pipeline.CoursePlan({}, "1", self.local, [week], prepare_media=setup)
        (week.week_dir / "A.mp4").write_bytes(b"test video")
        with patch.object(pipeline, "_valid_video", side_effect=lambda p: p.is_file()):
            stats = pipeline.download_youtube(plan, cookies_path=self.root / "cookies")
        setup.assert_not_called()
        self.assertEqual(stats.skipped, 1)

    def test_repeated_drive_notebook_import_transfers_only_once(self):
        from test_gemini_notebook_api import FakeAPI, STATUS, URL
        from types import SimpleNamespace
        course = ds.DriveCourse.open(self.drive, self.local.name)
        self.drive.add(course.folder_id, "lecture.md", "text/plain", b"lesson")
        notebook = FakeAPI()
        args = ["gemini-notebook", "--storage", "drive", "--course-id", "1", "--gemini-notebook-url", URL]
        with patch.dict("sys.modules", {"notebooklm.types": SimpleNamespace(SourceStatus=STATUS)}), \
                patch.object(api, "api_client_context", return_value=notebook), \
                patch.object(self.drive, "upload", wraps=self.drive.upload) as sent, \
                patch.object(self.drive, "download", wraps=self.drive.download) as received:
            self.assertEqual(cli.main(args), 0)
            ds._remove_uploaded()
            self.assertFalse((self.staged / "lecture.md").exists())
            self.assertEqual(cli.main(args), 0)
            ds._remove_uploaded()
        self.assertEqual(notebook.uploads, 1)
        self.assertEqual([c.args[0].name for c in sent.call_args_list], [".notebooklm-import.json"])
        self.assertEqual([c.args[1].name for c in received.call_args_list], ["lecture.md", ".notebooklm-import.json"])
        self.assertFalse((self.staged / ".notebooklm-import.json").exists())
