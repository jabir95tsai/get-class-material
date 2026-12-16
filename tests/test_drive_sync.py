from __future__ import annotations

import contextlib
import hashlib
import io
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from ntu_cool_materials import cli, drive_sync
from ntu_cool_materials.drive_sync import FOLDER, ROOT_NAME, Drive, DriveCourse, course_folders, pull


class FakeDrive(Drive):
    """In-memory Drive: id -> metadata, with bytes kept beside it."""

    def __init__(self, email: str | None = "student@example.com") -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.data: dict[str, bytes] = {}
        self.email = email

    def account_email(self) -> str | None:
        return self.email

    def add(self, parent: str, name: str, mime: str, data: bytes | None = None, mtime: float = 0) -> str:
        file_id = f"id{len(self.items)}"
        self.items[file_id] = {"id": file_id, "name": name, "mimeType": mime, "parent": parent}
        if data is not None:
            self._write(file_id, data, mtime)
        return file_id

    def _write(self, file_id: str, data: bytes, mtime: float) -> None:
        self.data[file_id] = data
        self.items[file_id].update(size=str(len(data)), md5Checksum=hashlib.md5(data).hexdigest(),
                                   sha256Checksum=hashlib.sha256(data).hexdigest(),
                                   modifiedTime=datetime.fromtimestamp(int(mtime), UTC).isoformat())

    def children(self, folder_id: str) -> list[dict[str, Any]]:
        return [{k: v for k, v in item.items() if k != "parent"}
                for item in self.items.values() if item["parent"] == folder_id]

    def create_folder(self, parent_id: str, name: str) -> str:
        return self.add(parent_id, name, FOLDER)

    def move(self, file_id: str, old_parent: str, new_parent: str) -> None:
        assert self.items[file_id]["parent"] == old_parent
        self.items[file_id]["parent"] = new_parent

    def upload(self, path: Path, parent_id: str, file_id: str | None) -> dict[str, Any]:
        file_id = file_id or self.add(parent_id, path.name, "application/octet-stream")
        self._write(file_id, path.read_bytes(), path.stat().st_mtime)
        return self.items[file_id].copy()

    def download(self, file_id: str, target: Path, modified: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.data[file_id])
        stamp = datetime.fromisoformat(modified).timestamp()
        os.utime(target, (stamp, stamp))


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


class DriveSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.course = self.root / "a" / "Course (1)"
        (self.course / "week1").mkdir(parents=True)
        (self.course / "week1" / "slides.pdf").write_bytes(b"pdf")
        (self.course / ".notebooklm-import.json").write_text("{}", encoding="utf-8")
        (self.course / "week1" / "video.mp4.part").write_bytes(b"partial")
        (self.course / "week1" / "lecture.mp4.part.json").write_text("{}", encoding="utf-8")
        (self.course / ".notebooklm-import.guard").write_bytes(b"")
        (self.course / ".notebooklm-import.lock").mkdir()
        (self.course / ".notebooklm-import.lock.stale-20261124-134918").write_bytes(b"")
        (self.course / ".media-cache").mkdir()
        (self.course / ".media-cache" / "cached.mp4").write_bytes(b"cache")
        self.drive = FakeDrive()

    def test_round_trip_skips_transient_files_and_unchanged_ones(self) -> None:
        with quiet():
            course = DriveCourse.open(self.drive, "Course (1)")
            self.assertEqual(course.push(self.course), 2)
            self.assertEqual(course.push(self.course), 0)
            other = self.root / "b" / "Course (1)"
            DriveCourse(self.drive, course_folders(self.drive)["Course (1)"]).pull(other)
        self.assertEqual(set(course.index()), {"week1/slides.pdf", ".notebooklm-import.json"})
        self.assertEqual(course.index()["week1/slides.pdf"]["sha256Checksum"], hashlib.sha256(b"pdf").hexdigest())
        self.assertEqual((other / "week1" / "slides.pdf").read_bytes(), b"pdf")
        self.assertFalse((other / "week1" / "video.mp4.part").exists())
        self.assertFalse((other / ".media-cache").exists())

    def test_pull_filter_leaves_chosen_files_in_drive(self) -> None:
        with quiet():
            course = DriveCourse.open(self.drive, "Course (1)")
            course.push(self.course)
            other = self.root / "b" / "Course (1)"
            course.pull(other, include=lambda relative, _item: not relative.endswith(".pdf"))
        self.assertTrue((other / ".notebooklm-import.json").is_file())
        self.assertFalse((other / "week1" / "slides.pdf").exists())

    def test_newer_copy_wins_and_same_bytes_are_never_sent(self) -> None:
        slides = self.course / "week1" / "slides.pdf"
        with quiet():
            course = DriveCourse.open(self.drive, "Course (1)")
            course.push(self.course)
            # Same bytes with a different clock (a fresh download on another computer).
            os.utime(slides, (5000, 5000))
            self.assertEqual(course.push(self.course), 0)
            # An older local edit must not replace the Drive copy, and pull brings the newer one back.
            slides.write_bytes(b"old edit")
            os.utime(slides, (1, 1))
            self.assertEqual(course.push(self.course), 0)
            self.assertEqual(course.pull(self.course), 1)
        self.assertEqual(slides.read_bytes(), b"pdf")

    def test_moves_are_mirrored_into_new_folders(self) -> None:
        with quiet():
            course = DriveCourse.open(self.drive, "Course (1)")
            course.push(self.course)
        course.move([("week1/slides.pdf", ".previous-course-files/ab12/slides.pdf"), ("missing.pdf", "x/missing.pdf")])
        self.assertEqual(set(course.index()), {".previous-course-files/ab12/slides.pdf", ".notebooklm-import.json"})

    def test_pull_ignores_names_that_are_not_one_path_component(self) -> None:
        root = self.drive.create_folder("root", ROOT_NAME)
        course = self.drive.create_folder(root, "Course (2)")
        self.drive.add(course, "../escape.txt", "text/plain", b"x")
        self.drive.add(course, "ok.txt", "text/plain", b"y")
        target = self.root / "lib" / "Course (2)"
        with quiet():
            self.assertEqual(pull(self.drive, course, target), 1)
        self.assertEqual(sorted(p.name for p in target.parent.parent.rglob("*.txt")), ["ok.txt"])
        self.assertEqual(set(DriveCourse(self.drive, course).index()), {"ok.txt"})

    def test_saved_storage_and_staging_cleanup_stay_in_the_tool_folder(self) -> None:
        with mock.patch.object(drive_sync, "_home", return_value=self.root / "home"):
            self.assertIsNone(drive_sync.saved_storage())
            drive_sync.save_storage("drive")
            self.assertEqual(drive_sync.saved_storage(), "drive")
            staged = drive_sync.staging_root() / "Course (1)"
            staged.mkdir(parents=True)
            drive_sync.mark_uploaded(staged, True)
            drive_sync.mark_uploaded(self.course, True)  # outside staging: never removed
            drive_sync._remove_uploaded()
        self.assertFalse(staged.exists())
        self.assertTrue(self.course.is_dir())


class TwoComputersBothStorageTests(unittest.TestCase):
    """Computer A imported into Gemini Notebook; computer B (storage 'both') must see that record."""

    def setUp(self) -> None:
        from ntu_cool_materials import cli
        self.cli = cli
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        computer_a, self.course = root / "a" / "Course (1)", root / "b" / "Course (1)"
        for course, record in ((computer_a, '{"from": "A"}'), (self.course, "{}")):
            (course / "week1").mkdir(parents=True)
            (course / "week1" / "slides.pdf").write_bytes(b"pdf")
            (course / ".notebooklm-import.json").write_text(record, encoding="utf-8")
        os.utime(self.course / ".notebooklm-import.json", (1000, 1000))
        self.drive = FakeDrive()
        with quiet():
            DriveCourse.open(self.drive, "Course (1)").push(computer_a)
        self.args = mock.Mock(storage="both", dry_run=False, verify_only=False)
        cli._drive_courses[self.course] = DriveCourse(self.drive, course_folders(self.drive)["Course (1)"])
        self.addCleanup(cli._drive_courses.pop, self.course, None)

    def record(self) -> str:
        return (self.course / ".notebooklm-import.json").read_text(encoding="utf-8")

    def test_download_takes_the_newer_record_and_keeps_files_local(self) -> None:
        with quiet():
            self.assertIsNone(self.cli._download_prepare(self.args)(self.course))
        self.assertEqual(self.record(), '{"from": "A"}')

    def test_both_backfills_missing_materials_before_download_and_pushes_only_local_changes(self):
        cloud = self.cli._drive_courses[self.course]
        week = self.drive.create_folder(cloud.folder_id, "week14")
        self.drive.add(week, "Lecture 10.pdf", "application/pdf", b"lecture", 5000)
        self.drive.add(week, "answer.pdf", "application/pdf", b"old", 5000)
        self.drive.add(week, "movie.mp4.part", "video/mp4", b"incomplete")
        local = self.course / "week14"
        local.mkdir()
        (local / "new.pdf").write_bytes(b"local")
        (local / "answer.pdf").write_bytes(b"new")
        (local / "Lecture 10.pdf.part").write_bytes(b"resume")
        with quiet(), mock.patch.object(self.drive, "download", wraps=self.drive.download) as download, \
                mock.patch.object(self.drive, "upload", wraps=self.drive.upload) as upload:
            self.cli._download_prepare(self.args)(self.course)
            self.assertEqual((local / "Lecture 10.pdf").read_bytes(), b"lecture")
            self.assertEqual((local / "Lecture 10.pdf.part").read_bytes(), b"resume")
            self.assertFalse((local / "movie.mp4.part").exists())
            self.assertEqual((local / "answer.pdf").read_bytes(), b"new")
            self.assertEqual(self.cli._finish_drive(self.course, [], self.args), 0)
            self.assertEqual({call.args[0].name for call in upload.call_args_list}, {"new.pdf", "answer.pdf"})
            download.reset_mock()
            upload.reset_mock()
            self.cli._download_prepare(self.args)(self.course)
            self.assertEqual(self.cli._finish_drive(self.course, [], self.args), 0)
            download.assert_not_called()
            upload.assert_not_called()

    def test_bad_remote_download_preserves_original_and_resume_file(self):
        cloud = self.cli._drive_courses[self.course]
        item = self.drive.add(cloud.folder_id, "old.pdf", "application/pdf", b"cloud", 5000)
        self.drive.data[item] = b"wrong"
        path = self.course / "old.pdf"
        path.write_bytes(b"original")
        os.utime(path, (10, 10))
        with quiet(), self.assertRaises(drive_sync.DriveError):
            cloud.pull(self.course)
        self.assertEqual(path.read_bytes(), b"original")

    def test_local_edit_during_pull_survives(self):
        cloud = self.cli._drive_courses[self.course]
        busy_id = self.drive.add(cloud.folder_id, "busy.pdf", "application/pdf", b"cloud", 5000)
        path = self.course / "busy.pdf"
        path.write_bytes(b"old")
        os.utime(path, (10, 10))
        original = self.drive.download
        def download(*args):
            original(*args)
            if args[0] == busy_id:
                path.write_bytes(b"recent")
        with quiet(), mock.patch.object(self.drive, "download", side_effect=download), \
                self.assertRaises(drive_sync.DriveError):
            cloud.pull(self.course)
        self.assertEqual(path.read_bytes(), b"recent")

    def test_same_second_different_materials_do_not_overwrite_either_copy(self):
        cloud = self.cli._drive_courses[self.course]
        item = self.drive.add(cloud.folder_id, "same.pdf", "application/pdf", b"abc", 5000)
        path = self.course / "same.pdf"
        path.write_bytes(b"xyz")
        os.utime(path, (5000, 5000))
        with quiet():
            cloud.pull(self.course)
            with self.assertRaises(drive_sync.DriveError):
                cloud.push(self.course)
        self.assertEqual(path.read_bytes(), b"xyz")
        self.assertEqual(self.drive.data[item], b"abc")

    def test_both_respects_disabled_media_and_skips_caches(self):
        cloud = self.cli._drive_courses[self.course]
        self.drive.add(cloud.folder_id, "movie.mp4", "video/mp4", b"movie")
        self.drive.add(cloud.folder_id, "notes.pdf", "application/pdf", b"notes")
        cache = self.drive.create_folder(cloud.folder_id, ".media-cache")
        self.drive.add(cache, "extra.pdf", "application/pdf", b"extra")
        self.args.skip_youtube = self.args.skip_cool_videos = True
        with quiet():
            self.cli._download_prepare(self.args)(self.course)
        self.assertTrue((self.course / "notes.pdf").is_file())
        self.assertFalse((self.course / "movie.mp4").exists())
        self.assertFalse((self.course / ".media-cache").exists())

    def test_remote_newer_copy_restored_and_not_reuploaded(self):
        cloud = self.cli._drive_courses[self.course]
        target = self.course / "notes.pdf"
        target.write_bytes(b"old")
        os.utime(target, (100, 100))
        self.drive.add(cloud.folder_id, "notes.pdf", "application/pdf", b"new", 5000)
        with quiet(), mock.patch.object(self.drive, "upload", wraps=self.drive.upload) as upload:
            self.cli._download_prepare(self.args)(self.course)
            self.assertEqual(target.read_bytes(), b"new")
            self.assertEqual(self.cli._finish_drive(self.course, [], self.args), 0)
            upload.assert_not_called()

    def test_partial_listing_failure_does_not_push_stale_data(self):
        broken = mock.Mock(pull=mock.Mock(side_effect=OSError("network")))
        self.cli._drive_courses[self.course] = broken
        with quiet():
            self.cli._download_prepare(self.args)(self.course)
            self.assertEqual(self.cli._finish_drive(self.course, [], self.args), 1)
        broken.push.assert_not_called()

    def test_import_reads_the_other_computers_record_first(self) -> None:
        seen = []
        with quiet(), mock.patch.object(self.cli, "_run_gemini_notebook",
                                        side_effect=lambda *a, **k: seen.append(self.record()) or 0), \
                mock.patch.object(self.cli, "_finish_drive", return_value=0):
            self.assertEqual(self.cli._cmd_gemini_notebook(self.course, self.args), 0)
        self.assertEqual(seen, ['{"from": "A"}'])

    def test_unreadable_drive_lets_the_download_go_on_but_stops_the_import(self) -> None:
        broken = mock.Mock(pull=mock.Mock(side_effect=OSError("offline")))
        self.cli._drive_courses[self.course] = broken
        with quiet(), mock.patch.object(self.cli, "_run_gemini_notebook") as run:
            self.assertIsNone(self.cli._download_prepare(self.args)(self.course))
            self.assertEqual(self.cli._cmd_gemini_notebook(self.course, self.args), 1)
        run.assert_not_called()
        self.assertEqual(self.record(), "{}")


class ConsentPageTests(unittest.TestCase):
    def test_only_google_sign_in_pages_send_the_user_to_the_default_browser(self) -> None:
        from ntu_cool_materials.drive_consent import needs_sign_in
        self.assertFalse(needs_sign_in(
            "https://accounts.google.com/o/oauth2/auth?code_challenge=x&login_hint=a%40b.c"))
        self.assertFalse(needs_sign_in("https://accounts.google.com/signin/oauth/v2/consentsummary?x=1"))
        self.assertTrue(needs_sign_in("https://accounts.google.com/v3/signin/identifier?flowName=x"))
        self.assertTrue(needs_sign_in("https://accounts.google.com/v3/signin/rejected?x=1"))
        self.assertTrue(needs_sign_in("https://accounts.google.com/v3/signin/challenge/pwd"))
        self.assertFalse(needs_sign_in("https://example.test/identifier"))


class SharedSignInTests(unittest.TestCase):
    """Drive consent reuses the Gemini Notebook sign-in: its browser profile and its account."""

    def setUp(self) -> None:
        self.flow = mock.Mock()
        self.flow.run_local_server.return_value = "credentials"
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def sign_in(self, profile, email):
        with mock.patch("ntu_cool_materials.gemini_notebook_api.shared_google_login", return_value=(profile, email)):
            return drive_sync._sign_in(self.flow)

    def test_consent_opens_in_the_gemini_profile_for_the_gemini_account(self) -> None:
        self.assertEqual(self.sign_in(Path("profile"), "student@example.com"), "credentials")
        options = self.flow.run_local_server.call_args.kwargs
        self.assertEqual(options["login_hint"], "student@example.com")
        self.assertIsInstance(drive_sync.webbrowser.get(options["browser"]), drive_sync._ProfileBrowser)

    def test_without_gemini_the_default_browser_is_used(self) -> None:
        self.sign_in(None, None)
        options = self.flow.run_local_server.call_args.kwargs
        self.assertNotIn("browser", options)
        self.assertNotIn("login_hint", options)

    def test_unfinished_sign_in_hides_the_library_error(self) -> None:
        self.flow.run_local_server.side_effect = RuntimeError("https://accounts.google.com/o/oauth2/auth?secret")
        with self.assertRaises(drive_sync.DriveError) as caught:
            self.sign_in(None, None)
        self.assertNotIn("accounts.google.com", str(caught.exception))

    def test_headless_download_never_opens_a_drive_sign_in(self) -> None:
        for storage in ("drive", "both"):
            with self.subTest(storage), tempfile.TemporaryDirectory() as tmp:
                args = cli._build_parser().parse_args(
                    ["download-course", "--course-id=1", "--headless", f"--storage={storage}"])
                course_dir = Path(tmp) / "course (1)"
                course_dir.mkdir()
                modules = {name: mock.MagicMock() for name in (
                    "google", "google.auth", "google.auth.exceptions", "google.auth.transport",
                    "google.auth.transport.requests", "google.oauth2", "google.oauth2.credentials",
                    "google_auth_oauthlib", "google_auth_oauthlib.flow", "googleapiclient", "googleapiclient.discovery")}
                with mock.patch.dict(sys.modules, modules), \
                     mock.patch.object(drive_sync, "_home", return_value=Path(tmp) / "config"), \
                     mock.patch.object(drive_sync, "drive_available", return_value=True), \
                     mock.patch.object(drive_sync, "token_file", return_value=Path(tmp) / "no-token.json"), \
                     mock.patch.object(drive_sync, "client_file", return_value=Path(__file__)), \
                     mock.patch.object(drive_sync, "_sign_in") as sign_in:
                    with self.assertRaisesRegex(drive_sync.DriveError, "get-class-material"):
                        cli._download_prepare(args)(course_dir)
                    sign_in.assert_not_called()

    def test_profile_browser_falls_back_to_the_default_browser(self) -> None:
        browser = drive_sync._ProfileBrowser(Path("profile"))
        helper = mock.Mock()
        with mock.patch.object(drive_sync.subprocess, "Popen", return_value=helper), \
             mock.patch.object(drive_sync.webbrowser, "open", return_value=True) as default:
            helper.wait.return_value = 0
            self.assertTrue(browser.open("https://example.test/consent"))
            default.assert_not_called()
            helper.wait.return_value = 1  # e.g. no Chrome, Edge or Chromium could open the profile
            self.assertTrue(browser.open("https://example.test/consent"))
            default.assert_called_once()


if __name__ == "__main__":
    unittest.main()
