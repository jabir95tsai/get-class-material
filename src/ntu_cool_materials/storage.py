from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO

from .core.naming import (
    WINDOWS_RESERVED_NAMES as WINDOWS_RESERVED_NAMES,
    course_directory_name as course_directory_name,
    sanitize_component,
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def lock_file(path: Path) -> BinaryIO:
    """Take an exclusive lock and hold it until the returned file is closed or the process exits.

    Raises BlockingIOError while another holder has it. Keep the file on disk, so everyone locks the same one.
    """
    guard = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        guard.close()
        if exc.errno not in {errno.EACCES, errno.EAGAIN}:
            raise
        raise BlockingIOError(exc.errno, "Already locked", str(path)) from exc
    return guard


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    if path.name.startswith("."):
        hide_file(path)


def hide_file(path: Path) -> None:
    """Best-effort Windows hidden attribute; a leading dot already hides it elsewhere.

    Replacing a file drops its attributes, so callers re-apply this after every write.
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        attributes = path.stat().st_file_attributes
        if not attributes & stat.FILE_ATTRIBUTE_HIDDEN:
            # FILE_ATTRIBUTE_NORMAL is only valid on its own and DIRECTORY cannot be set,
            # so drop both before combining.
            settable = attributes & ~(stat.FILE_ATTRIBUTE_NORMAL | stat.FILE_ATTRIBUTE_DIRECTORY)
            ctypes.windll.kernel32.SetFileAttributesW(str(path), settable | stat.FILE_ATTRIBUTE_HIDDEN)
    except (OSError, AttributeError):
        pass


def hide_dot_entries(directory: Path) -> None:
    """Hide every dot-prefixed file or folder directly inside ``directory``.

    Catches bookkeeping that was created by plain mkdir (``.media-cache``) or written
    before files were hidden on write.
    """
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            hide_file(entry)


@dataclass(frozen=True)
class StoredFile:
    file_id: str
    course_id: str
    updated_at: str | None
    size: int | None
    local_path: Path
    sha256: str | None


class ManifestStore:
    def __init__(self, db_path: Path, remote: Mapping[str, tuple[int, str | None]] | None = None) -> None:
        """``remote`` maps a course-relative POSIX path to the (size, sha256) of its cloud copy."""
        self.db_path = db_path
        self.remote = remote or {}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.db_path)
        self._connection.row_factory = sqlite3.Row
        self._ensure_schema()
        self._rebase()
        if self.db_path.name.startswith("."):
            hide_file(self.db_path)

    def _rebase(self) -> None:
        """Rows hold absolute paths; move them along when the folder moved (another computer, a new location)."""
        root = str(self.db_path.parent.resolve())
        row = self._connection.execute("SELECT v FROM meta WHERE k = 'root'").fetchone()
        artifacts = self._connection.execute("SELECT key, path FROM artifacts").fetchall()
        old = row["v"] if row is not None else _recorded_root(artifacts, Path(root).name)
        if old is not None and old != root:
            # The record may come from the other operating system, so parse with that one's rules.
            pure = PureWindowsPath if "\\" in old else PurePosixPath
            try:
                for artifact in artifacts:
                    try:
                        relative = pure(artifact["path"]).relative_to(pure(old))
                    except ValueError:
                        continue
                    moved = str(Path(root, *relative.parts))
                    self._connection.execute("UPDATE artifacts SET path = ?, path_fold = ? WHERE key = ?",
                                             (moved, moved.casefold(), artifact["key"]))
            except sqlite3.IntegrityError:
                # New paths overlapping old ones (a folder moved into itself): keep the rows; files re-download.
                self._connection.rollback()
        if row is None or row["v"] != root:
            self._connection.execute("INSERT INTO meta(k, v) VALUES('root', ?) "
                                     "ON CONFLICT(k) DO UPDATE SET v = excluded.v", (root,))
            self._connection.commit()

    def remote_copy(self, path: Path) -> tuple[int, str | None] | None:
        try:
            relative = path.resolve().relative_to(self.db_path.parent.resolve()).as_posix()
        except ValueError:
            return None
        return self.remote.get(relative)

    def close(self) -> None:
        self._connection.close()

    def get_file(self, file_id: str) -> StoredFile | None:
        row = self._connection.execute(
            """
            SELECT file_id, course_id, updated_at, size, local_path, sha256
            FROM files
            WHERE file_id = ?
            """,
            (str(file_id),),
        ).fetchone()
        if row is None:
            return None

        return StoredFile(
            file_id=row["file_id"],
            course_id=row["course_id"],
            updated_at=row["updated_at"],
            size=row["size"],
            local_path=Path(row["local_path"]),
            sha256=row["sha256"],
        )

    def needs_download(self, file_info: dict[str, Any], target_path: Path, *, verify_hash: bool = False) -> bool:
        file_id = str(file_info.get("id") or "")
        if not file_id or not target_path.exists():
            return True

        stored = self.get_file(file_id)
        if stored is None or not stored.sha256:
            return True

        updated_at = file_info.get("updated_at")
        size = _to_int(file_info.get("size"))
        if stored.updated_at != updated_at or stored.size != size:
            return True
        if not target_path.is_file() or (size is not None and target_path.stat().st_size != size):
            return True
        return verify_hash and sha256_file(target_path) != stored.sha256

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def artifact(self, key: str):
        return self._connection.execute("SELECT * FROM artifacts WHERE key = ?", (key,)).fetchone()

    def has_artifact_path(self, path: Path) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM artifacts WHERE path_fold = ?", (str(path.resolve()).casefold(),)
        ).fetchone() is not None

    def artifact_path(self, key: str, directory: Path, name: str) -> Path:
        """Reserve a stable, case-insensitive path before any worker writes bytes."""
        row = self.artifact(key)
        if row is not None and Path(row["path"]).parent == directory.resolve():
            return Path(row["path"])
        name = sanitize_component(name, max_length=180)
        candidate = directory.resolve() / name
        stem, suffix = candidate.stem, candidate.suffix
        index = 1
        while self._connection.execute(
            "SELECT key FROM artifacts WHERE path_fold = ? AND key != ?",
            (str(candidate).casefold(), key),
        ).fetchone():
            index += 1
            tag = hashlib.sha256(key.encode()).hexdigest()[:8]
            candidate = directory.resolve() / f"{stem[:145]} [{tag}{'-' + str(index) if index > 2 else ''}]{suffix}"
        self._connection.execute(
            "INSERT INTO artifacts(key, path, path_fold) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET path=excluded.path, path_fold=excluded.path_fold, version=NULL, size=NULL, sha256=NULL",
            (key, str(candidate), str(candidate).casefold()),
        )
        self._connection.commit()
        return candidate

    def artifact_current(self, key: str, path: Path, version: str | None, *, verify_hash=False) -> bool:
        row = self.artifact(key)
        if row is None or row["size"] is None or row["version"] != version:
            return False
        if not path.is_file():
            # Cloud-only storage: the recorded bytes count as present when the cloud copy matches them.
            copy = self.remote_copy(path)
            return copy is not None and copy[0] == row["size"] and (not verify_hash or copy[1] == row["sha256"])
        if path.stat().st_size != row["size"]:
            return False
        return not verify_hash or sha256_file(path) == row["sha256"]

    def record_artifact(self, key: str, path: Path, version: str | None) -> None:
        self._connection.execute(
            "UPDATE artifacts SET version=?, size=?, sha256=? WHERE key=?",
            (version, path.stat().st_size, sha256_file(path), key),
        )
        self._connection.commit()

    def upsert_file(
        self,
        *,
        file_info: dict[str, Any],
        course_id: str,
        course_name: str,
        local_path: Path,
        sha256: str | None,
        skipped_reason: str | None = None,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO files (
                file_id, course_id, course_name, display_name, filename, content_type,
                size, updated_at, canvas_url, local_path, sha256, downloaded_at,
                skipped_reason
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET
                course_id = excluded.course_id,
                course_name = excluded.course_name,
                display_name = excluded.display_name,
                filename = excluded.filename,
                content_type = excluded.content_type,
                size = excluded.size,
                updated_at = excluded.updated_at,
                canvas_url = excluded.canvas_url,
                local_path = excluded.local_path,
                sha256 = excluded.sha256,
                downloaded_at = excluded.downloaded_at,
                skipped_reason = excluded.skipped_reason
            """,
            (
                str(file_info.get("id") or ""),
                str(course_id),
                course_name,
                file_info.get("display_name"),
                file_info.get("filename"),
                file_info.get("content-type") or file_info.get("content_type"),
                _to_int(file_info.get("size")),
                file_info.get("updated_at"),
                file_info.get("url"),
                str(local_path),
                sha256,
                utc_now_iso(),
                skipped_reason,
            ),
        )
        self._connection.commit()

    def _ensure_schema(self) -> None:
        self._connection.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS artifacts (key TEXT PRIMARY KEY, path TEXT NOT NULL, "
            "path_fold TEXT UNIQUE NOT NULL, version TEXT, size INTEGER, sha256 TEXT)"
        )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                file_id TEXT PRIMARY KEY,
                course_id TEXT NOT NULL,
                course_name TEXT NOT NULL,
                display_name TEXT,
                filename TEXT,
                content_type TEXT,
                size INTEGER,
                updated_at TEXT,
                canvas_url TEXT,
                local_path TEXT NOT NULL,
                sha256 TEXT,
                downloaded_at TEXT NOT NULL,
                skipped_reason TEXT
            )
            """
        )
        self._connection.commit()


def _recorded_root(artifacts: list[sqlite3.Row], course_folder: str) -> str | None:
    """Records from before the root was saved: the course folder keeps its name, so find it in a stored path."""
    for artifact in artifacts:
        old = artifact["path"]
        pure = PureWindowsPath if "\\" in old else PurePosixPath
        for parent in pure(old).parents:
            if parent.name == course_folder:
                return str(parent)
    return None


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
