from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ntu_cool_materials import cli
from ntu_cool_materials.storage import sha256_file
from ntu_cool_materials.gemini_notebook_journal import import_lock, save_state
from ntu_cool_materials.gemini_notebook_plan import PART_CACHE_NAME
from ntu_cool_materials.gemini_notebook import (
    STATE_NAME, GeminiNotebookError, build_import_plan, import_plan,
    validate_notebook_url,
)

URL = "https://notebooklm.google.com/notebook/test-notebook"
OTHER_URL = "https://notebooklm.google.com/notebook/other-notebook"


class FakeAdapter:
    def __init__(self):
        self.ready = {}
        self.failed_titles = set()
        self.calls = []
        self.open_calls = []
        self.fail = False
        self.extra_sources = 0

    def open_notebook(self, url, title):
        self.open_calls.append((url, title))
        return url or URL

    def ready_sources(self):
        return self.ready.copy()

    def check_pending(self, source, title, source_id):
        return True, None

    def source_count(self):
        return len(self.ready) + self.extra_sources

    def upload(self, path, title, *, on_created):
        self.calls.append((title, path.read_bytes()))
        source_id = f"source-{len(self.calls)}"
        on_created(source_id)
        if self.fail:
            raise RuntimeError("private-login-url-must-not-be-shown")
        self.ready[source_id] = title

    def delete_sources(self, source_ids, *, keep_source_id):
        for source_id in source_ids:
            self.ready.pop(source_id, None)


class GeminiNotebookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def file(self, name="week1/lecture.md", content=b"Lecture content"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_planner_filters_metadata_secrets_partial_files_and_media(self):
        self.file()
        for name in (".secrets/headers.txt", "metadata/private.md", "week1/raw.json",
                     "week1/file.pdf.part", "course_overview.md", "week1/video.mp4"):
            self.file(name)
        self.assertEqual([s.relative_path for s in build_import_plan(self.root).sources], ["week1/lecture.md"])

    def test_duplicate_content_skipped_but_same_name_different_content_kept(self):
        self.file("week1/lecture.md", b"First")
        self.file("week2/lecture.md", b"Second")
        self.file("week3/copy.md", b"First")
        plan = build_import_plan(self.root)
        self.assertEqual(len(plan.sources), 2)
        self.assertEqual({s.title for s in plan.sources}, {"week1 - lecture.md", "week2 - lecture.md"})
        self.assertIn(("week3/copy.md", "內容相同"), plan.skipped)

    def test_legacy_announcement_entry_is_replaced_not_duplicated(self):
        path = self.file("announcements/announcements.md", b"Old")
        adapter = FakeAdapter()
        adapter.restore_source_title = lambda source_id, title: adapter.ready.update({source_id: title}) or True
        import_plan(build_import_plan(self.root), adapter)
        state = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))
        for entry in state["notebooks"][URL]["sources"].values():
            entry.pop("announcement_path")  # Journals written by older versions.
        save_state(self.root / STATE_NAME, state)
        path.write_bytes(b"New")
        import_plan(build_import_plan(self.root), adapter)
        self.assertEqual(list(adapter.ready.values()), ["announcements"])

    def test_sources_do_not_contain_digest_hash_in_titles(self):
        self.file("announcements/announcements.md", b"Announce")
        self.file("module1/2026_1 上課前.pdf", b"Pre")
        plan = build_import_plan(self.root)
        titles = [s.title for s in plan.sources]
        self.assertIn("announcements", titles)
        self.assertIn("module1 - 2026_1 上課前.pdf", titles)
        for title in titles:
            self.assertNotRegex(title, r"\[[0-9a-fA-F]{8,64}\]")

    def test_media_included_by_default_and_empty_files_are_skipped(self):
        self.file("week1/video.mp4")
        self.file("week1/empty.pdf", b"")
        self.assertEqual(len(build_import_plan(self.root).sources), 1)
        plan = build_import_plan(self.root, include_media=False)
        self.assertEqual(len(plan.sources), 0)
        self.assertIn("--gemini-notebook-no-media", dict(plan.skipped)["week1/video.mp4"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_video_uploads_only_its_audio_track_and_resumes(self):
        video = self.root / "lecture.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264",
             "-g", "120", "-sc_threshold", "0", "-c:a", "aac", str(video)],
            check=True, capture_output=True,
        )
        original = video.read_bytes()
        adapter = FakeAdapter()
        # Over the limit too: the audio alone fits, so the video is never split.
        with patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", len(original) // 2):
            with contextlib.redirect_stdout(io.StringIO()) as progress:
                plan = build_import_plan(self.root)
            self.assertIn("正在從 lecture.mp4 抽出聲音", progress.getvalue())
            self.assertNotIn("正在分割", progress.getvalue())
            self.assertEqual([s.title for s in plan.sources], ["lecture.m4a"], plan.skipped)
            streams = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,codec_type",
                 "-of", "csv=p=0", str(plan.sources[0].path)],
                check=True, capture_output=True, text=True,
            ).stdout.split()
            self.assertEqual(streams, ["aac,audio"])
            self.assertEqual(import_plan(plan, adapter).uploaded, 1)
            self.assertEqual(adapter.calls[0][1], plan.sources[0].path.read_bytes())
            with patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run", wraps=subprocess.run) as run:
                again = build_import_plan(self.root)
                self.assertFalse(run.called)
                self.assertTrue(again.sources[0].placeholder)
                self.assertEqual(import_plan(again, adapter).unchanged, 1)
                # The audio vanished remotely: it is extracted again, byte for byte.
                adapter.ready.clear()
                self.assertEqual(import_plan(again, adapter).uploaded, 1)
                self.assertTrue(run.called)
        self.assertEqual(adapter.calls[-1][1], adapter.calls[0][1])
        self.assertEqual(video.read_bytes(), original)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_large_video_with_regular_keyframes_avoids_reencoding(self):
        video = self.root / "lecture.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
             "-t", "4", "-c:v", "libx264", "-g", "12", str(video)],
            check=True, capture_output=True,
        )
        limit = video.stat().st_size * 2 // 3
        with patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", limit), \
             patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run", wraps=subprocess.run) as run:
            plan = build_import_plan(self.root)
        self.assertGreaterEqual(len(plan.sources), 2, plan.skipped)
        ffmpeg = [call.args[0] for call in run.call_args_list if call.args[0][0] == "ffmpeg"]
        self.assertTrue(ffmpeg)
        self.assertTrue(all("copy" in cmd for cmd in ffmpeg))
        for source in plan.sources:
            self.assertLessEqual(source.path.stat().st_size, limit)
            subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-i", str(source.path), "-f", "null", "-"],
                check=True, capture_output=True,
            )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_silent_media_is_recorded_and_never_uploaded(self):
        for name, audio in (("quiet.mp4", "anullsrc=r=44100:cl=mono"), ("talk.mp4", "sine=frequency=440")):
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
                 "-f", "lavfi", "-i", audio, "-t", "2", "-c:v", "libx264", "-c:a", "aac", str(self.root / name)],
                check=True, capture_output=True,
            )
        adapter = FakeAdapter()
        plan = build_import_plan(self.root)
        result = import_plan(plan, adapter)
        self.assertEqual((result.uploaded, result.skipped), (1, 0))
        self.assertEqual([title for title, _ in adapter.calls], ["talk.m4a"])
        records = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))["notebooks"][URL]["sources"]
        self.assertEqual(sorted(e["status"] for e in records.values()), ["complete", "silent"])
        with patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run") as run:
            self.assertEqual(import_plan(plan, adapter).unchanged, 1)
        self.assertFalse(run.called)
        self.assertEqual(len(adapter.calls), 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_video_uploaded_whole_by_an_earlier_version_is_kept(self):
        video = self.root / "lecture.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-c:a", "aac", str(video)],
            check=True, capture_output=True,
        )
        adapter = FakeAdapter()
        with patch("ntu_cool_materials.gemini_notebook_plan._extract_audio", return_value=None):
            self.assertEqual(import_plan(build_import_plan(self.root), adapter).uploaded, 1)
        self.assertFalse((self.root / PART_CACHE_NAME).exists())
        with patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run", wraps=subprocess.run) as run:
            plan = build_import_plan(self.root)
        self.assertFalse(run.called)
        self.assertEqual([s.title for s in plan.sources], ["lecture.mp4"])
        self.assertEqual(import_plan(plan, adapter).unchanged, 1)
        self.assertEqual(len(adapter.calls), 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_uploaded_split_video_is_not_split_again_until_a_part_is_missing(self):
        video = self.root / "lecture.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-g", "12",
             "-c:a", "aac", str(video)],
            check=True, capture_output=True,
        )
        adapter = FakeAdapter()
        with patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", video.stat().st_size * 2 // 3):
            # Split by a version that uploaded video parts; a lost part must still come back as that part.
            with patch("ntu_cool_materials.gemini_notebook_plan._extract_audio", return_value=None):
                first = build_import_plan(self.root)
            self.assertGreaterEqual(len(first.sources), 2, first.skipped)
            self.assertEqual(import_plan(first, adapter).uploaded, len(first.sources))
            with patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run", wraps=subprocess.run) as run:
                plan = build_import_plan(self.root)
                self.assertFalse(run.called)
                self.assertEqual([s.digest for s in plan.sources], [s.digest for s in first.sources])
                self.assertTrue(all(s.placeholder for s in plan.sources))
                self.assertEqual(import_plan(plan, adapter).unchanged, len(plan.sources))
                self.assertFalse(run.called)
                # Part 1 vanished remotely: only that part is re-split and re-sent.
                del adapter.ready["source-1"]
                self.assertEqual(import_plan(plan, adapter).uploaded, 1)
                self.assertTrue(run.called)
        self.assertEqual(adapter.calls[-1][1], first.sources[0].path.read_bytes())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    def test_large_vp9_video_is_reencoded_to_h264_parts(self):
        video = self.root / "lecture.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24",
             "-t", "4", "-c:v", "libvpx-vp9", "-g", "12", str(video)],
            check=True, capture_output=True,
        )
        limit = video.stat().st_size * 2 // 3
        with patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", limit), \
             patch("ntu_cool_materials.gemini_notebook_plan.subprocess.run", wraps=subprocess.run) as run:
            plan = build_import_plan(self.root)
        self.assertGreaterEqual(len(plan.sources), 2, plan.skipped)
        ffmpeg = [call.args[0] for call in run.call_args_list if call.args[0][0] == "ffmpeg"]
        self.assertFalse(any("copy" in cmd for cmd in ffmpeg))
        for source in plan.sources:
            codec = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(source.path)],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(codec, "h264")

    def test_cli_media_flags(self):
        from ntu_cool_materials.cli import _build_parser
        parser = _build_parser()
        for argv, expected in ((["pick"], True), (["pick", "--gemini-notebook-no-media"], False),
                               (["download-course", "--course-id", "1"], True),
                               (["gemini-notebook", "--gemini-notebook-no-media"], False)):
            self.assertIs(parser.parse_args(argv).gemini_notebook_include_media, expected)

    def test_large_files_are_not_hashed_or_uploaded(self):
        self.file(content=b"12345")
        with patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", 4):
            self.assertFalse(build_import_plan(self.root).sources)

    def test_bad_urls_rejected_before_browser_use(self):
        for url in ("https://example.com/notebook/a", "http://notebooklm.google.com/notebook/a",
                    "https://notebooklm.google.com@evil.test/notebook/a",
                    "https://notebooklm.google.com:abc/notebook/a", "https://notebooklm.google.com/"):
            with self.subTest(url=url), self.assertRaises(GeminiNotebookError):
                validate_notebook_url(url)
        self.assertEqual(validate_notebook_url(URL + "?authuser=0#foo"), URL)

    def test_dry_run_prepares_temporary_video_parts_only_when_media_is_included(self):
        video = self.file("week1/video.mp4", b"123456789")
        notes = self.file("notes.md", b"notes")
        workbook = self.file("grades.xlsx", b"workbook")
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def split(source, output, size):
            self.assertEqual((source, size), (video, 9))
            self.assertTrue(output.is_relative_to(scratch))
            parts = [output / "part1.mp4", output / "part2.mp4"]
            for part in parts:
                part.write_bytes(b"part")
            return parts

        for media in (True, False):
            with (
                self.subTest(media=media),
                patch.object(tempfile, "tempdir", str(scratch)),
                patch("ntu_cool_materials.gemini_notebook_plan.MAX_FILE_BYTES", 8),
                patch("ntu_cool_materials.gemini_notebook_plan._split_video", side_effect=split) as splitter,
                patch("ntu_cool_materials.gemini_notebook_plan.sha256_file", wraps=sha256_file) as hash_file,
                patch("ntu_cool_materials.gemini_notebook_api.convert_spreadsheets") as convert,
                patch("ntu_cool_materials.gemini_notebook_api.GeminiNotebookAPIAdapter") as api,
                patch.object(cli, "_secrets_dir", return_value=scratch / ".secrets"),
                contextlib.redirect_stdout(io.StringIO()) as preview,
            ):
                args = ["gemini-notebook", "--course-dir", str(self.root), "--dry-run"]
                if not media:
                    args.append("--gemini-notebook-no-media")
                self.assertEqual(cli.main(args), 0)
                hashed_paths = [call.args[0] for call in hash_file.call_args_list]
                self.assertIn(notes, hashed_paths)
                self.assertEqual(video in hashed_paths, media)
                self.assertEqual(splitter.call_count, int(media))
                self.assertEqual("week1/video.mp4 (part 2)" in preview.getvalue(), media)
                api.assert_not_called()
                convert.assert_not_called()
                self.assertEqual({p for p in self.root.rglob("*") if p.is_file()}, {video, notes, workbook})
                self.assertEqual(video.read_bytes(), b"123456789")

    def test_dry_run_does_not_create_state_or_connect(self):
        self.file()
        with patch("ntu_cool_materials.gemini_notebook_api.api_client_context") as connect:
            self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root), "--dry-run"]), 0)
        connect.assert_not_called()
        self.assertFalse((self.root / STATE_NAME).exists())

    def test_success_and_rerun_do_not_duplicate_uploads(self):
        self.file()
        browser = FakeAdapter()
        plan = build_import_plan(self.root)
        self.assertEqual(import_plan(plan, browser).uploaded, 1)
        second = import_plan(plan, browser)
        self.assertEqual((second.uploaded, second.unchanged), (0, 1))
        self.assertEqual(len(browser.calls), 1)
        self.assertEqual(browser.open_calls[-1][0], URL)
        self.assertFalse(list(self.root.glob(".notebooklm-upload-*")))

    def test_timeout_is_pending_and_does_not_automatically_retry(self):
        self.file()
        browser = FakeAdapter()
        browser.fail = True
        plan = build_import_plan(self.root)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(import_plan(plan, browser).skipped, 1)
        self.assertNotIn("private-login", output.getvalue())
        state = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(state["notebooks"][URL]["sources"][plan.sources[0].digest]["status"], "pending")
        browser.fail = False
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(import_plan(plan, browser).skipped, 1)
        self.assertEqual(len(browser.calls), 1)
        # The server eventually finished; reconcile without reuploading.
        browser.ready["source-1"] = plan.sources[0].title
        self.assertEqual(import_plan(plan, browser).unchanged, 1)
        self.assertEqual(len(browser.calls), 1)

    def test_remote_deletion_and_local_edit_import_again(self):
        source = self.file()
        browser = FakeAdapter()
        import_plan(build_import_plan(self.root), browser)
        browser.ready.clear()
        self.assertEqual(import_plan(build_import_plan(self.root), browser).uploaded, 1)
        source.write_bytes(b"Revised lecture")
        self.assertEqual(import_plan(build_import_plan(self.root), browser).uploaded, 1)
        self.assertEqual(len(browser.ready), 2)  # Old remote version is preserved.

    def test_target_notebook_has_independent_journal(self):
        self.file()
        plan = build_import_plan(self.root)
        import_plan(plan, FakeAdapter())
        other = FakeAdapter()
        self.assertEqual(import_plan(plan, other, notebook_url=OTHER_URL).uploaded, 1)
        state = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(set(state["notebooks"]), {URL, OTHER_URL})

    def test_capacity_includes_existing_remote_sources(self):
        self.file()
        browser = FakeAdapter()
        browser.extra_sources = 50
        with self.assertRaises(GeminiNotebookError):
            import_plan(build_import_plan(self.root), browser)
        self.assertEqual(browser.calls, [])

    def test_corrupt_journal_and_concurrent_import_fail_closed(self):
        self.file()
        state = self.root / STATE_NAME
        state.write_text("not json", encoding="utf-8")
        browser = FakeAdapter()
        with self.assertRaises(GeminiNotebookError):
            import_plan(build_import_plan(self.root), browser)
        browser.open_calls.clear()
        state.unlink()
        (self.root / ".notebooklm-import.lock").touch()
        with self.assertRaises(GeminiNotebookError):
            import_plan(build_import_plan(self.root), browser)
        self.assertEqual(browser.open_calls, [])

    def test_import_lock_blocks_concurrent_import_and_recovers_after_exit(self):
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from ntu_cool_materials.gemini_notebook_journal import import_lock, save_state\n"
            "with import_lock(Path(sys.argv[1])):\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.read()\n"
            "    os._exit(0)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", script, str(self.root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as worker:
            try:
                self.assertEqual(worker.stdout.readline().strip(), "locked")
                with self.assertRaises(GeminiNotebookError), import_lock(self.root):
                    self.fail("An active import must hold the lock")
            finally:
                worker.stdin.close()
                self.assertEqual(worker.wait(timeout=10), 0)

        with import_lock(self.root):
            pass
        self.assertFalse((self.root / ".notebooklm-import.lock").exists())

    def test_changed_file_since_planning_is_not_uploaded(self):
        source = self.file()
        plan = build_import_plan(self.root)
        source.write_bytes(b"Changed after planning")
        browser = FakeAdapter()
        with self.assertRaises(GeminiNotebookError):
            import_plan(plan, browser)
        self.assertEqual(browser.calls, [])

    def test_standalone_cli_dry_run_needs_no_canvas_auth(self):
        self.file()
        self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root), "--dry-run"]), 0)
        self.assertEqual(cli.main(["gemini-notebook", "--course-dir", str(self.root / "missing"), "--dry-run"]), 1)

    def test_download_cli_imports_returned_course_and_propagates_error(self):
        headers = self.file("headers.stub")
        args = cli._build_parser().parse_args(["download-course", "--course-id", "123",
                                               "--headers-file", str(headers), "--gemini-notebook"])
        with patch.object(cli, "download_course", return_value=SimpleNamespace(course_dir=self.root)), \
             patch.object(cli, "_cmd_gemini_notebook", return_value=1) as importer:
            self.assertEqual(cli._cmd_download_course("https://cool.ntu.edu.tw", args), 1)
            importer.assert_called_once_with(self.root, args)

    def test_download_without_flag_keeps_import_disabled(self):
        headers = self.file("headers.stub")
        args = cli._build_parser().parse_args(["download-course", "--course-id", "123", "--headers-file", str(headers)])
        with patch.object(cli, "download_course"), patch.object(cli, "_cmd_gemini_notebook") as importer:
            self.assertEqual(cli._cmd_download_course("https://cool.ntu.edu.tw", args), 0)
            importer.assert_not_called()

    def test_legacy_notebooklm_cli_aliases_remain_supported(self):
        self.file()
        self.assertEqual(cli.main(["notebooklm", "--course-dir", str(self.root), "--dry-run"]), 0)
        parser = cli._build_parser()
        legacy = parser.parse_args([
            "pick", "--notebooklm", "--notebooklm-url", URL,
            "--notebooklm-storage", "auth.json", "--notebooklm-no-media",
            "--notebooklm-max-sources", "12",
        ])
        modern = parser.parse_args([
            "pick", "--gemini-notebook", "--gemini-notebook-url", URL,
            "--gemini-notebook-storage", "auth.json", "--gemini-notebook-no-media",
            "--gemini-notebook-max-sources", "12",
        ])
        for attr in (
            "gemini_notebook", "no_gemini_notebook", "gemini_notebook_url",
            "gemini_notebook_storage", "gemini_notebook_include_media", "gemini_notebook_max_sources",
        ):
            self.assertEqual(getattr(legacy, attr), getattr(modern, attr))
        self.assertTrue(parser.parse_args(["pick", "--no-notebooklm"]).no_gemini_notebook)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["pick", "--gemini-notebook-url", URL, "--no-notebooklm"])
            with self.assertRaises(SystemExit):
                cli.main(["pick", "--notebooklm", "--no-gemini-notebook"])


class DriveAdapter(FakeAdapter):
    def __init__(self):
        super().__init__()
        self.linked = []
        self.refreshed = []
        self.link_fails = False

    def add_drive(self, file_id, title, *, on_created):
        if self.link_fails:
            raise RuntimeError("the Gemini account can't read this Drive file")
        self.linked.append(file_id)
        on_created(f"drive-{file_id}")
        self.ready[f"drive-{file_id}"] = title

    def refresh(self, source_id):
        self.refreshed.append(source_id)

    def check_pending(self, source, title, source_id):
        return any(t == title for t in self.ready.values()), None


class DriveImportTests(unittest.TestCase):
    """The course is in Google Drive; only notes.md was brought down to plan with."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        (self.root / "week1").mkdir()
        (self.root / "week1" / "notes.md").write_bytes(b"notes")
        self.cloud = {"week1/notes.md": b"notes", "week1/slides.pdf": b"pdf v1", "week1/talk.mp4": b"video"}
        self.fetched = []
        silent = patch("ntu_cool_materials.gemini_notebook.is_silent", return_value=False)
        silent.start()
        self.addCleanup(silent.stop)

    def remote(self):
        return {relative: {"id": f"d-{Path(relative).stem}", "size": str(len(data)),
                           "sha256Checksum": hashlib.sha256(data).hexdigest()}
                for relative, data in self.cloud.items()}

    def fetch(self, relative):
        self.fetched.append(relative)
        (self.root / relative).write_bytes(self.cloud[relative])

    def plan(self):
        return build_import_plan(self.root, remote=self.remote(), fetch=self.fetch)

    def test_pdf_is_linked_and_cloud_video_is_downloaded_only_until_uploaded(self):
        plan = self.plan()
        self.assertEqual(self.fetched, ["week1/talk.mp4"])  # its audio is extracted while planning
        adapter = DriveAdapter()
        self.assertEqual(import_plan(plan, adapter).uploaded, 3)
        self.assertEqual(adapter.linked, ["d-slides"])
        self.assertEqual(sorted(title for title, _ in adapter.calls), ["week1 - notes.md", "week1 - talk.mp4"])
        self.assertEqual(self.fetched, ["week1/talk.mp4"])
        record = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))["notebooks"][URL]["sources"]
        pdf = record[hashlib.sha256(b"pdf v1").hexdigest()]
        self.assertEqual((pdf["drive_id"], pdf["status"]), ("d-slides", "complete"))
        # Nothing new: no download, no upload, no link.
        self.fetched.clear()
        self.assertEqual(import_plan(self.plan(), adapter).unchanged, 3)
        self.assertEqual((self.fetched, len(adapter.calls), adapter.linked), ([], 2, ["d-slides"]))

    def test_changed_pdf_refreshes_the_linked_source_instead_of_adding_one(self):
        adapter = DriveAdapter()
        import_plan(self.plan(), adapter)
        self.cloud["week1/slides.pdf"] = b"pdf v2"  # the same Drive file, overwritten in place
        result = import_plan(self.plan(), adapter)
        self.assertEqual((result.uploaded, adapter.refreshed, adapter.linked), (1, ["drive-d-slides"], ["d-slides"]))
        record = json.loads((self.root / STATE_NAME).read_text(encoding="utf-8"))["notebooks"][URL]["sources"]
        self.assertNotIn(hashlib.sha256(b"pdf v1").hexdigest(), record)
        self.assertEqual(record[hashlib.sha256(b"pdf v2").hexdigest()]["source_id"], "drive-d-slides")

    def test_link_failure_uploads_the_pdf_instead(self):
        adapter = DriveAdapter()
        adapter.link_fails = True
        plan = self.plan()
        self.assertEqual(import_plan(plan, adapter).uploaded, 3)
        self.assertIn(("week1 - slides.pdf", b"pdf v1"), adapter.calls)
        self.assertFalse(plan.drive_links)

    def test_different_google_accounts_upload_pdfs_with_a_warning(self):
        from ntu_cool_materials.gemini_notebook_api import _check_same_account
        for drive_email, gemini_email, links in (("a@example.com", "A@example.com", True),
                                                 ("school@example.edu", "me@example.com", False),
                                                 (None, "me@example.com", True)):
            plan = self.plan()
            drive = SimpleNamespace(account_email=lambda e=drive_email: e)
            adapter = SimpleNamespace(account_email=lambda e=gemini_email: e)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                _check_same_account(plan, drive, adapter)
            self.assertEqual(plan.drive_links, links, (drive_email, gemini_email))
            self.assertEqual("school@example.edu" in out.getvalue(), not links)


def setUpModule():
    # A Google Drive choice saved on the developer's machine must not reach these tests.
    patcher = unittest.mock.patch("ntu_cool_materials.drive_sync.saved_storage", return_value="local")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


if __name__ == "__main__":
    unittest.main()
