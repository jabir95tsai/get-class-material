"""Keep courses in Google Drive (optional `drive` extra).

Courses live under My Drive/gcm_material with the same layout as the local
library. Downloads, resumes and video splits need real files, so cloud-only storage
works in a staging folder. Only verified copies are removed at exit.
When both sides have a file and they differ, the newer one wins. Sync never deletes.
"""
from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import webbrowser
from functools import lru_cache
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .i18n import t
from .session_paths import secrets_dir
from .storage import atomic_write_text, sha256_file

# drive.file only reaches files this app created, never the rest of the user's Drive.
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
ROOT_NAME = "gcm_material"
FOLDER = "application/vnd.google-apps.folder"
# Rebuilt by later runs, only present mid-transfer, or one computer's import lock.
SKIP_DIRS = {".media-cache", ".secrets", ".git"}
SKIP_SUFFIXES = (".part", ".part.json", ".tmp", ".notebooklm-import.guard", ".notebooklm-import.lock")


class DriveError(RuntimeError):
    pass


def drive_available() -> bool:
    return all(importlib.util.find_spec(name) is not None for name in ("googleapiclient", "google_auth_oauthlib"))


def install_hint() -> str:
    return f'  "{sys.executable}" -m pip install "get-class-material[drive]"'


STORAGE_CHOICES = ("local", "drive", "both")


def _home() -> Path:
    return Path.home() / ".ntu-cool-gcm"


def saved_storage() -> str | None:
    try:
        value = json.loads((_home() / "config.json").read_text(encoding="utf-8")).get("storage")
    except (OSError, ValueError, AttributeError):
        return None
    return value if value in STORAGE_CHOICES else None


def save_storage(choice: str) -> None:
    path = _home() / "config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            config = {}
    except (OSError, ValueError):
        config = {}
    atomic_write_text(path, json.dumps({**config, "storage": choice}, indent=1))


def staging_root() -> Path:
    """Cloud-only transfers and incomplete downloads live here."""
    return _home() / "drive-staging"


def _stamp(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino]


def _files(root: Path):
    def fail(error):
        raise error  # Incomplete snapshots could expose files excluded from migration.

    for directory, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if not _skipped(d) and not (Path(directory) / d).is_symlink()]
        for name in files:
            path = Path(directory) / name
            if not _skipped(name) and not path.is_symlink() and path.is_file():
                yield path


def _exclusion_path(library: Path) -> Path:
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(library.resolve())))).hexdigest()
    return _home() / "local-only" / f"{key}.json"


def remember_local_files(library: Path, courses: list[Path]) -> None:
    """Keep unchanged files from a declined migration off Drive across restarts."""
    snapshot = {course.name: {p.relative_to(course).as_posix(): _stamp(p) for p in _files(course)}
                for course in courses if not course.is_symlink()}
    atomic_write_text(_exclusion_path(library), json.dumps(snapshot))


def local_only(course: Path) -> dict:
    try:
        return json.loads(_exclusion_path(course.parent).read_text(encoding="utf-8")).get(course.name, {})
    except FileNotFoundError:
        return {}


# Only delete files whose bytes were confirmed on Drive and haven't changed since.
_uploaded: dict[Path, dict[Path, list[int]]] = {}
_cleanup_registered = False


def mark_uploaded(course_dir: Path, done: bool) -> None:
    global _cleanup_registered
    if not _cleanup_registered:
        atexit.register(_remove_uploaded)
        _cleanup_registered = True
    if done:
        _uploaded.setdefault(course_dir, {})
    else:
        _uploaded.pop(course_dir, None)


def confirm_staged(course_dir: Path, path: Path, item: dict, *, required: bool = True) -> None:
    if course_dir.resolve().parent != staging_root().resolve() or path.is_symlink():
        return
    stamp = _stamp(path)
    digest = item.get("sha256Checksum")
    if (int(item.get("size", -1)) != stamp[0] or not digest or sha256_file(path) != digest
            or stamp != _stamp(path)):
        if not required:
            return
        raise DriveError(t(f"無法確認雲端副本，保留本機檔案：{path.name}",
                           f"Cloud copy not verified. Kept local file: {path.name}"))
    mark_uploaded(course_dir, True)
    _uploaded[course_dir][path] = stamp


def _remove_uploaded() -> None:
    for course_dir, files in _uploaded.items():
        if course_dir.resolve().parent != staging_root().resolve() or course_dir.is_symlink():
            continue
        # YouTube cache hard links can be discarded together with the verified copy.
        identities = {tuple(stamp) for stamp in files.values() if stamp[-1]}
        for path in (course_dir / ".media-cache").rglob("*"):
            try:
                stamp = _stamp(path)
                if path.is_file() and tuple(stamp) in identities and not _skipped(path.name):
                    files[path] = stamp
            except OSError:
                continue
        for path, stamp in files.items():
            try:
                if not path.is_symlink() and path.resolve().is_relative_to(course_dir.resolve()) and _stamp(path) == stamp:
                    path.unlink()
            except OSError:
                continue
        for directory, _, _ in os.walk(course_dir, topdown=False):
            try:
                Path(directory).rmdir()  # Never remove unverified files, partial downloads or new writes.
            except OSError:
                pass
    _uploaded.clear()


def client_file() -> Path:
    """The maintainer's OAuth client ships in the package; a user-supplied file wins for testing."""
    custom = secrets_dir() / "google_drive_client.json"
    return custom if custom.is_file() else Path(__file__).with_name("google_drive_client.json")


def token_file() -> Path:
    return secrets_dir() / "google_drive_token.json"


def connect(*, allow_sign_in: bool = True) -> Drive:
    """Sign in (browser on first use, saved token afterwards) and return a Drive handle."""
    if not drive_available():
        raise DriveError(t("尚未安裝 Google 雲端硬碟功能，請執行：\n", "Google Drive support isn't installed. Run:\n")
                         + install_hint())
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token = token_file()
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.is_file() else None
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            creds = None  # revoked or expired grant: sign in again
    if not creds or not creds.valid:
        if not client_file().is_file():
            custom = secrets_dir() / "google_drive_client.json"
            raise DriveError(t(
                f"這個版本沒有附 Google 登入設定。請把「電腦版應用程式」OAuth 用戶端 JSON 存到：{custom}",
                f"This build ships no Google sign-in client. Save a 'Desktop app' OAuth client JSON at: {custom}"))
        if not allow_sign_in:
            raise DriveError(t("Google 雲端硬碟需要重新登入。請在終端機執行 get-class-material 下載一門課，並在瀏覽器完成登入。",
                               "Google Drive needs a new sign-in. Run get-class-material in a terminal, download a course "
                               "and sign in in the browser."))
        creds = _sign_in(InstalledAppFlow.from_client_secrets_file(str(client_file()), SCOPES))
        atomic_write_text(token, creds.to_json())
    return Drive(build("drive", "v3", credentials=creds, cache_discovery=False))


class _ProfileBrowser(webbrowser.BaseBrowser):
    """Opens a URL in the Gemini Notebook browser profile; the default browser if that fails."""

    def __init__(self, profile: Path) -> None:
        super().__init__("ntu-cool-gcm-google-profile")
        self.profile = profile

    def open(self, url: str, new: int = 0, autoraise: bool = True) -> bool:
        env = dict(os.environ)
        package_root = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (package_root, env.get("PYTHONPATH"))))
        try:
            helper = subprocess.Popen([sys.executable, "-m", "ntu_cool_materials.drive_consent",
                                       str(self.profile), url], env=env)
            if helper.wait(timeout=15) == 0:
                return True
        except subprocess.TimeoutExpired:
            return True  # still showing the consent page
        except OSError:
            pass
        return webbrowser.open(url, new=new, autoraise=autoraise)


def _sign_in(flow: Any) -> Any:
    """One Google sign-in for both: consent opens where Gemini Notebook is signed in, with its account."""
    from .gemini_notebook_api import shared_google_login

    profile, email = shared_google_login()
    options: dict[str, Any] = {"login_hint": email} if email else {}
    if profile is not None:
        webbrowser.register("ntu-cool-gcm-google-profile", None, _ProfileBrowser(profile))
        options["browser"] = "ntu-cool-gcm-google-profile"
        print(t("請在開啟的視窗按「允許」，讓工具存取它建立的雲端硬碟檔案。",
                "In the window that opens, click Allow so the tool can use the Drive files it creates."), flush=True)
    else:
        print(t("請在瀏覽器登入 Google 並允許存取雲端硬碟…", "Sign in to Google in the browser and allow Drive access…"),
              flush=True)
    try:
        # No printed URL: the browser opens on its own, and the message above says what to do.
        return flow.run_local_server(port=0, timeout_seconds=300, authorization_prompt_message=None, **options)
    except Exception:
        # The library's errors can carry the authorization URL.
        raise DriveError(t("Google 雲端硬碟登入未完成，請重試。", "Google Drive sign-in didn't finish; try again.")) from None


class Drive:
    """The few Drive v3 calls the sync needs; tests replace it with an in-memory fake."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._email: str | None = None

    def account_email(self) -> str | None:
        if self._email is None:
            try:
                about = self._service.about().get(fields="user(emailAddress)").execute()
                self._email = about["user"]["emailAddress"]
            except Exception:
                return None
        return self._email

    def children(self, folder_id: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        token = None
        while True:
            page = self._service.files().list(
                q=f"'{folder_id}' in parents and trashed = false", spaces="drive", pageSize=1000, pageToken=token,
                fields="nextPageToken, files(id, name, mimeType, size, md5Checksum, sha256Checksum, modifiedTime)",
            ).execute()
            found.extend(page.get("files", []))
            token = page.get("nextPageToken")
            if not token:
                return found

    def create_folder(self, parent_id: str, name: str) -> str:
        body = {"name": name, "mimeType": FOLDER, "parents": [parent_id]}
        return str(self._service.files().create(body=body, fields="id").execute()["id"])

    def move(self, file_id: str, old_parent: str, new_parent: str) -> None:
        self._service.files().update(fileId=file_id, addParents=new_parent, removeParents=old_parent,
                                     fields="id").execute()

    def upload(self, path: Path, parent_id: str, file_id: str | None) -> dict[str, Any]:
        from googleapiclient.http import MediaFileUpload

        stat = path.stat()
        # Resumable uploads reject empty files.
        media = MediaFileUpload(str(path), resumable=stat.st_size > 0)
        body = {"modifiedTime": _rfc3339(stat.st_mtime)}
        files = self._service.files()
        fields = "id,size,sha256Checksum"
        if file_id:
            return files.update(fileId=file_id, body=body, media_body=media, fields=fields).execute()
        return files.create(body={**body, "name": path.name, "parents": [parent_id]},
                            media_body=media, fields=fields).execute()

    def download(self, file_id: str, target: Path, modified: str) -> None:
        from googleapiclient.http import MediaIoBaseDownload

        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        try:
            with part.open("wb") as output:
                downloader = MediaIoBaseDownload(output, self._service.files().get_media(fileId=file_id))
                done = False
                while not done:
                    _, done = downloader.next_chunk()
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)
        stamp = _seconds(modified)
        os.utime(target, (stamp, stamp))


def _rfc3339(timestamp: float) -> str:
    return datetime.fromtimestamp(int(timestamp), UTC).isoformat()


def _seconds(rfc3339: str) -> int:
    return int(datetime.fromisoformat(rfc3339).timestamp())


@lru_cache(maxsize=2048)
def _md5(path: Path, stamp: tuple[int, ...]) -> str:
    """Reuse a digest across pull and push only for the same file version."""
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _newer(local: Path, remote: dict[str, Any]) -> str | None:
    """'local' or 'remote' for whichever copy wins when they differ; None when they match."""
    stat = local.stat()
    remote_time = _seconds(remote["modifiedTime"])
    if int(remote.get("size", -1)) == stat.st_size:
        stamp = tuple(_stamp(local))
        if remote.get("md5Checksum") == _md5(local, stamp) or (
                not remote.get("md5Checksum") and remote.get("sha256Checksum") == sha256_file(local)):
            return None
    # Drive timestamps are stored to whole seconds. Don't pick a winner
    # for two different materials saved in the same second.
    if int(stat.st_mtime) == remote_time and not local.name.startswith("."):
        return "conflict"
    return "local" if int(stat.st_mtime) >= remote_time else "remote"


def _linked(path: Path) -> bool:
    # Directory junctions on Windows are reparse points, not symlinks.
    return path.is_symlink() or (path.exists() and bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400))


def _receive(drive: Drive, item: dict, target: Path) -> None:
    """Verify an isolated transfer before publishing it, leaving any Canvas .part intact."""
    target.parent.mkdir(parents=True, exist_ok=True)
    before = _stamp(target) if target.exists() else None
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".drive-transfer-") as tmp:
        staged = Path(tmp) / target.name
        drive.download(item["id"], staged, item["modifiedTime"])
        digest = item.get("sha256Checksum")
        matches = sha256_file(staged) == digest if digest else (
            item.get("md5Checksum") == _md5(staged, tuple(_stamp(staged))))
        if staged.stat().st_size != int(item["size"]) or not matches:
            raise DriveError(t(f"下載校驗失敗，未替換檔案：{target.name}",
                               f"Download verification failed. File not replaced: {target.name}"))
        if _linked(target) or (before is not None and (not target.exists() or _stamp(target) != before)):
            raise DriveError(t(f"下載期間本機檔案已變更：{target.name}",
                               f"Local file changed during download: {target.name}"))
        if before is not None:
            staged.replace(target)
        else:
            # Publish exclusively if another download may have completed in parallel.
            try:
                if os.name == "nt":
                    staged.rename(target)  # Windows rename fails if the destination exists.
                else:
                    os.link(staged, target)
            except FileExistsError as exc:
                raise DriveError(t(f"本機已新增同名檔案：{target.name}",
                                   f"Local file appeared during download: {target.name}")) from exc
            except OSError:
                # FAT/exFAT do not support hard links. Never overwrite an existing file.
                import shutil
                with staged.open("rb") as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                os.utime(target, ns=(staged.stat().st_mtime_ns,) * 2)


def _skipped(name: str) -> bool:
    return (name in SKIP_DIRS or name.endswith(SKIP_SUFFIXES)
            or name.startswith((".drive-transfer-", ".notebooklm-import.lock.", ".notebooklm-upload-", ".notebooklm-state-")))


def _safe_name(name: str) -> bool:
    """Drive names are free text; only a plain single path component may become a local file."""
    if os.name == "nt":
        reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
        if ":" in name or name.rstrip(". ") != name or reserved:
            return False
    return name not in {"", ".", ".."} and "/" not in name and "\\" not in name and Path(name).name == name


def push(drive: Drive, local_dir: Path, folder_id: str, *, label: str = "",
         excluded: dict | None = None, only: set[str] | None = None, staged: Path | None = None) -> int:
    """Upload new and locally newer files under ``local_dir``; return how many were sent."""
    remote = drive.children(folder_id)
    folders = {r["name"]: r["id"] for r in remote if r["mimeType"] == FOLDER}
    files = {r["name"]: r for r in remote if r["mimeType"] != FOLDER}
    sent = 0
    paths = local_dir.iterdir() if only is None else (local_dir / name for name in only)
    for path in sorted(paths):
        if _skipped(path.name) or _linked(path):
            continue
        if path.is_dir():
            if excluded and path.name == ".previous-course-files":
                continue
            child = folders.get(path.name) or drive.create_folder(folder_id, path.name)
            sent += push(drive, path, child, label=f"{label}{path.name}/", excluded=excluded, staged=staged)
        elif path.is_file():
            if excluded and excluded.get(label + path.name) == _stamp(path):
                continue
            existing = files.get(path.name)
            direction = "local" if existing is None else _newer(path, existing)
            if direction == "conflict":
                raise DriveError(t(f"同時間的檔案內容不同，已保留兩份：{label}{path.name}",
                                   f"Different files with the same timestamp. Kept both: {label}{path.name}"))
            if direction == "local":
                print(f"  ↑ {label}{path.name}", flush=True)
                existing = drive.upload(path, folder_id, existing and existing["id"])
                sent += 1
            if staged is not None:
                confirm_staged(staged, path, existing or {})
    return sent


def pull(drive: Drive, folder_id: str, local_dir: Path, *, label: str = "",
         include: Callable[[str, dict[str, Any]], bool] | None = None) -> int:
    """Download new and remotely newer files into ``local_dir``; return how many arrived.

    ``include`` gets each course-relative path (folders end with "/") and may skip it.
    """
    received = 0
    for item in drive.children(folder_id):
        name = item["name"]
        if _skipped(name):
            continue
        if not _safe_name(name):
            print(t(f"  略過無法當作檔名的項目：{name!r}", f"  skipped an item that can't be a file name: {name!r}"))
            continue
        target = local_dir / name
        if _linked(target):
            continue
        folder = item["mimeType"] == FOLDER
        if include is not None and not include(f"{label}{name}{'/' if folder else ''}", item):
            continue
        if folder:
            received += pull(drive, item["id"], target, label=f"{label}{name}/", include=include)
        elif "size" in item and (not target.exists() or _newer(target, item) == "remote"):
            # Google Docs and other native files have no size and no bytes to download.
            print(f"  ↓ {label}{name}", flush=True)
            _receive(drive, item, target)
            received += 1
    return received


def _folder(drive: Drive, parent_id: str, name: str, *, create: bool) -> str | None:
    for item in drive.children(parent_id):
        if item["name"] == name and item["mimeType"] == FOLDER:
            return str(item["id"])
    return drive.create_folder(parent_id, name) if create else None


def course_folders(drive: Drive) -> dict[str, str]:
    """Course folder name -> Drive folder ID under My Drive/gcm_material."""
    root = _folder(drive, "root", ROOT_NAME, create=False)
    if root is None:
        return {}
    return {item["name"]: item["id"] for item in drive.children(root)
            if item["mimeType"] == FOLDER and _safe_name(item["name"]) and not item["name"].startswith(".")}


class DriveCourse:
    """One course folder in Drive, with a cached listing of every file under it."""

    def __init__(self, drive: Drive, folder_id: str) -> None:
        self.drive = drive
        self.folder_id = folder_id
        self._index: dict[str, dict[str, Any]] | None = None

    @classmethod
    def open(cls, drive: Drive, name: str) -> DriveCourse:
        root = _folder(drive, "root", ROOT_NAME, create=True)
        assert root is not None
        folder = _folder(drive, root, name, create=True)
        assert folder is not None
        return cls(drive, folder)

    def index(self) -> dict[str, dict[str, Any]]:
        """Course-relative POSIX path -> Drive metadata (plus ``parent``) for every file."""
        if self._index is None:
            found: dict[str, dict[str, Any]] = {}

            def walk(folder_id: str, prefix: str) -> None:
                for item in self.drive.children(folder_id):
                    if not _safe_name(item["name"]) or _skipped(item["name"]):
                        continue
                    if item["mimeType"] == FOLDER:
                        walk(item["id"], f"{prefix}{item['name']}/")
                    elif "size" in item:
                        found.setdefault(f"{prefix}{item['name']}", {**item, "parent": folder_id})

            walk(self.folder_id, "")
            self._index = found
        return self._index

    def remote_files(self) -> dict[str, tuple[int, str | None]]:
        return {path: (int(item["size"]), item.get("sha256Checksum")) for path, item in self.index().items()}

    def pull(self, course_dir: Path, include: Callable[[str, dict[str, Any]], bool] | None = None) -> int:
        return pull(self.drive, self.folder_id, course_dir, include=include)

    def push(self, course_dir: Path, *, only: set[str] | None = None) -> int:
        self._index = None
        staged = course_dir if course_dir.resolve().parent == staging_root().resolve() else None
        return push(self.drive, course_dir, self.folder_id, excluded=local_only(course_dir), only=only, staged=staged)

    def account_email(self) -> str | None:
        return self.drive.account_email()

    def fetch(self, relative: str, target: Path) -> None:
        item = self.index()[relative]
        self.drive.download(item["id"], target, item["modifiedTime"])
        if item.get("sha256Checksum"):
            root = target.parents[len(Path(relative).parts) - 1]
            confirm_staged(root, target, item)

    def move(self, moves: list[tuple[str, str]]) -> None:
        """Mirror local renames (course-relative POSIX paths) for files Drive already has."""
        for old, new in moves:
            item = self.index().get(old)
            if item is None:
                continue
            parent = self.folder_id
            for part in new.split("/")[:-1]:
                found = _folder(self.drive, parent, part, create=True)
                assert found is not None
                parent = found
            self.drive.move(item["id"], item["parent"], parent)
        self._index = None


def push_course(drive: Drive, course_dir: Path) -> int:
    return DriveCourse.open(drive, course_dir.name).push(course_dir)
