from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from ntu_cool_materials.storage import (
    ManifestStore, atomic_write_text, hide_dot_entries, sanitize_component, sha256_file,
)


class ManifestLocationTests(unittest.TestCase):
    def test_record_follows_the_course_folder_to_another_computer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            first, second = Path(temp) / "a" / "Course (1)", Path(temp) / "b" / "Course (1)"
            (first / "week1").mkdir(parents=True)
            (first / "week1" / "x.pdf").write_bytes(b"abc")
            with ManifestStore(first / "manifest.sqlite3") as store:
                store.record_artifact("k", store.artifact_path("k", first / "week1", "x.pdf"), "v")
            shutil.copytree(first, second)
            moved = second.resolve() / "week1" / "x.pdf"
            with ManifestStore(second / "manifest.sqlite3") as store:
                self.assertEqual(Path(store.artifact("k")["path"]), moved)
                # The reservation survives, so nothing is downloaded again.
                self.assertEqual(store.artifact_path("k", moved.parent, "x.pdf"), moved)
                self.assertTrue(store.artifact_current("k", moved, "v", verify_hash=True))

    def test_record_from_before_the_root_was_saved_follows_a_renamed_library(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            first, second = Path(temp) / "old-library" / "Course (1)", Path(temp) / "gcm_material" / "Course (1)"
            (first / "week1").mkdir(parents=True)
            (first / "week1" / "x.pdf").write_bytes(b"abc")
            with ManifestStore(first / "manifest.sqlite3") as store:
                store.record_artifact("k", store.artifact_path("k", first / "week1", "x.pdf"), "v")
                store._connection.execute("DELETE FROM meta")  # as written by older versions
                store._connection.commit()
            second.parent.mkdir()
            first.rename(second)
            with ManifestStore(second / "manifest.sqlite3") as store:
                self.assertEqual(Path(store.artifact("k")["path"]), second.resolve() / "week1" / "x.pdf")

    def test_windows_record_rebases_and_cloud_copy_counts_when_its_bytes_match(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Course (1)"
            old = "C:\\Users\\x\\drive-staging\\Course (1)"
            old_file = old + "\\week1\\x.pdf"
            with ManifestStore(root / "manifest.sqlite3") as store:
                store._connection.execute("UPDATE meta SET v = ?", (old,))
                store._connection.execute(
                    "INSERT INTO artifacts(key, path, path_fold, version, size, sha256) VALUES('k', ?, ?, 'v', 3, 'h')",
                    (old_file, old_file.casefold()))
                store._connection.commit()
            target = root / "week1" / "x.pdf"
            with ManifestStore(root / "manifest.sqlite3", remote={"week1/x.pdf": (3, "h")}) as store:
                self.assertEqual(Path(store.artifact("k")["path"]), target.resolve())
                self.assertTrue(store.artifact_current("k", target, "v", verify_hash=True))
            with ManifestStore(root / "manifest.sqlite3", remote={"week1/x.pdf": (3, "other")}) as store:
                self.assertTrue(store.artifact_current("k", target, "v"))
                self.assertFalse(store.artifact_current("k", target, "v", verify_hash=True))
            with ManifestStore(root / "manifest.sqlite3") as store:
                self.assertFalse(store.artifact_current("k", target, "v"))


class StorageTests(unittest.TestCase):
    def test_legacy_skipped_row_is_not_a_download_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "file.pdf"
            target.write_bytes(b"old")
            info = {"id": 1, "size": 3, "updated_at": "current"}
            with ManifestStore(root / "manifest.sqlite3") as store:
                store.upsert_file(file_info=info, course_id="1", course_name="Test", local_path=target,
                                  sha256=None, skipped_reason="locked")
                for verify in (False, True):
                    self.assertTrue(store.needs_download(info, target, verify_hash=verify))

    def test_sanitize_component_replaces_unsafe_chars(self) -> None:
        self.assertEqual(sanitize_component('week:1/intro?.pdf'), "week_1_intro_.pdf")
        self.assertEqual(sanitize_component("CON"), "_CON")
        self.assertEqual(sanitize_component("   "), "untitled")

    def test_manifest_detects_changed_file_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "file.pdf"
            target.write_bytes(b"hello")

            store = ManifestStore(root / "manifest.sqlite3")
            try:
                file_info = {
                    "id": "10",
                    "display_name": "file.pdf",
                    "size": 5,
                    "updated_at": "2026-01-01T00:00:00Z",
                    "url": "https://cool.ntu.edu.tw/files/10/download",
                }

                self.assertTrue(store.needs_download(file_info, target))
                store.upsert_file(
                    file_info=file_info,
                    course_id="1",
                    course_name="Course",
                    local_path=target,
                    sha256=sha256_file(target),
                )
                self.assertFalse(store.needs_download(file_info, target))

                changed = dict(file_info, updated_at="2026-01-02T00:00:00Z")
                self.assertTrue(store.needs_download(changed, target))
            finally:
                store.close()


@unittest.skipUnless(os.name == "nt", "hidden attribute is Windows-only")
class HiddenFileTests(unittest.TestCase):
    def assert_hidden(self, path: Path, hidden: bool = True) -> None:
        self.assertEqual(bool(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN), hidden)

    def test_dot_files_stay_hidden_across_rewrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / ".state.json"
            atomic_write_text(state, "1")
            self.assert_hidden(state)
            atomic_write_text(state, "2")  # replacing must not leave it visible
            self.assertEqual(state.read_text(encoding="utf-8"), "2")
            self.assert_hidden(state)

            visible = Path(tmp) / "notes.md"
            atomic_write_text(visible, "x")
            self.assert_hidden(visible, hidden=False)

    def test_manifest_database_is_hidden_and_reopenable(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / ".manifest.sqlite3"
            ManifestStore(db).close()
            self.assert_hidden(db)
            ManifestStore(db).close()

    def test_hide_dot_entries_covers_folders_and_old_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / ".media-cache"
            (cache / "youtube").mkdir(parents=True)
            old_state = root / ".notebooklm-import.json"
            old_state.write_text("{}", encoding="utf-8")
            week = root / "week1"
            week.mkdir()

            hide_dot_entries(root)

            self.assert_hidden(cache)
            self.assertTrue((cache / "youtube").is_dir())
            self.assert_hidden(old_state)
            self.assert_hidden(week, hidden=False)


if __name__ == "__main__":
    unittest.main()
