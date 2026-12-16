from __future__ import annotations

import argparse
import os
import sys
import tempfile
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from typing import Any

from .http_io import DownloadError, origin
from .canvas_client import CanvasAPIError, CanvasClient
from .announcements import announcement_markdown, write_announcements
from .browser_session import refresh_headers_file
from .course_pipeline import (
    BrowserSession,
    _dump_cookies_to_headers_file,
    download_course,
    open_browser_session,
)
from .core.selection import _course_label, _parse_multi_indices, _select_courses, _split_course_ids
from .doctor import ensure_ready, run_doctor
from .i18n import get_lang, set_lang, t
from .session_client import AUTH_EXPIRED, DEFAULT_BASE_URL, CanvasSessionClient, read_headers_file
from .session_paths import secrets_dir as _secrets_dir
from .spinner import spinner
from .storage import ManifestStore
from .update_check import auto_update_dependencies
from .startup import _force_utf8_streams, pick_main as pick_main
from .sync import SyncStats, sync_course_materials
from . import console


def main(argv: list[str] | None = None) -> int:
    _force_utf8_streams()
    console.ensure_ca_bundle()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    if getattr(args, "lang", None):
        set_lang(args.lang)

    if args.command == "mcp":
        try:
            from .mcp_server import run
        except ImportError:
            # stdout carries the MCP protocol.
            print("The MCP server needs:", console.pip_install_hint('"get-class-material[mcp]"'), file=sys.stderr)
            return 1
        return run()

    if hasattr(args, "gemini_notebook_max_sources"):
        if args.gemini_notebook_max_sources is not None and args.gemini_notebook_max_sources < 1:
            parser.error("--gemini-notebook-max-sources must be greater than zero")
        if args.gemini_notebook_url:
            if getattr(args, "no_gemini_notebook", False):
                parser.error("--gemini-notebook-url cannot be combined with --no-gemini-notebook")
            from .gemini_notebook_models import GeminiNotebookError, validate_notebook_url
            try:
                args.gemini_notebook_url = validate_notebook_url(args.gemini_notebook_url)
            except GeminiNotebookError as exc:
                parser.error(str(exc))
            if args.command in {"pick", "download-course"}:
                args.gemini_notebook = True

    base_url = args.base_url or os.environ.get("NTU_COOL_BASE_URL") or DEFAULT_BASE_URL

    try:
        if args.command == "courses":
            client = _courses_client(base_url, args)
            if client is None:
                return 2
            return _cmd_courses(client, args)
        if args.command == "announcements":
            if args.refresh_session:
                try:
                    refresh_headers_file(
                        course_id=args.course_id,
                        base_url=base_url,
                        profile_dir=Path(args.profile_dir),
                        headers_path=Path(args.headers_file),
                        headless=args.headless_refresh,
                    )
                except Exception as exc:
                    print(f"Could not refresh browser session: {exc}")
                    return 1
            client = _announcements_client(base_url, args)
            if client is None:
                return 2
            return _cmd_announcements(client, args)
        if args.command == "sync":
            token = _require_token(args)
            if not token:
                return 2
            client = CanvasClient(base_url=base_url, token=token)
            return _cmd_sync(client, args)
        if args.command == "download-course":
            return _cmd_download_course(base_url, args)
        if args.command == "pick":
            return _cmd_pick(base_url, args)
        if args.command == "storage":
            return _cmd_storage(args)
        if args.command in {"gemini-notebook", "notebooklm"}:
            if _storage(args) == "drive" and not args.course_dir:
                inspect = args.dry_run or args.verify_only
                with tempfile.TemporaryDirectory() if inspect else nullcontext() as scratch:
                    try:
                        folder = _drive_course(args.course_id, scratch=scratch, preview=args.dry_run)
                    except Exception as exc:
                        return _drive_failed(exc)
                    if folder is None:
                        return 0
                    try:
                        return _cmd_gemini_notebook(folder, args, guided=not (args.course_id or inspect))
                    finally:
                        if inspect:
                            _drive_courses.pop(folder, None)
            if args.course_id:
                from .gemini_notebook_flow import resolve_course_folder
                try:
                    folder = resolve_course_folder(_resolve_output_dir(args.out), args.course_id)
                except RuntimeError as exc:
                    print(str(exc))
                    return 1
            else:
                folder = Path(args.course_dir) if args.course_dir else None
            return _cmd_gemini_notebook(folder, args)
        if args.command == "doctor":
            return run_doctor(
                headers_path=Path(args.headers_file),
                youtube_cookies_path=Path(args.youtube_cookies),
                fix=args.fix,
            )
    except (CanvasAPIError, DownloadError, OSError, ValueError) as exc:
        print(f"Download error: {exc}")
        return 1

    parser.print_help()
    return 2


def _version_string() -> str:
    """Installed package version (single source of truth = pyproject.toml)."""
    from . import __version__
    return __version__


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ntu-cool-materials",
        description="Sync NTU COOL / Canvas course materials.",
    )
    # `--version` / `-V`: argparse's version action prints and exits 0. This is
    # the first thing to ask a user in a bug report, so make it trivially
    # discoverable. (pick_main intercepts it too, so `ntu-cool-gcm -V` works.)
    parser.add_argument(
        "--version", "-V", action="version",
        version=f"%(prog)s {_version_string()}",
    )
    # Resolve once so all subcommands use the same default secrets directory.
    secrets = _secrets_dir()
    default_headers = str(secrets / "ntu_cool_headers.txt")
    default_profile = str(secrets / "ntu_cool_browser_profile")
    default_cookies = str(secrets / "youtube_cookies.txt")
    parser.add_argument("--base-url", default=os.environ.get("NTU_COOL_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--token", default=None, help="Canvas access token. Prefer env var instead.")
    parser.add_argument("--token-env", default="NTU_COOL_TOKEN", help="Environment variable for token.")

    subparsers = parser.add_subparsers(dest="command")

    courses = subparsers.add_parser("courses", help="List visible courses.")
    courses.add_argument("--state", default="active", help="Canvas enrollment_state filter.")
    courses.add_argument(
        "--headers-file",
        default=None,
        help="Use logged-in browser request headers copied from DevTools.",
    )
    courses.add_argument(
        "--refresh-session",
        action="store_true",
        help="Open/reuse a Playwright browser profile and update --headers-file before listing courses.",
    )
    courses.add_argument(
        "--profile-dir",
        default=default_profile,
        help="Persistent browser profile for --refresh-session.",
    )
    courses.add_argument(
        "--headless-refresh",
        action="store_true",
        help="Refresh session without showing a browser window.",
    )

    announcements = subparsers.add_parser("announcements", help="Fetch course announcements.")
    announcements.add_argument("--course-id", required=True, help="Canvas course id.")
    announcements.add_argument("--out", default="materials", help="Output directory.")
    announcements.add_argument(
        "--api",
        choices=["topics", "announcements"],
        default="topics",
        help="Use discussion_topics or announcements endpoint.",
    )
    announcements.add_argument("--start-date", default=None, help="For --api announcements.")
    announcements.add_argument("--end-date", default=None, help="For --api announcements.")
    announcements.add_argument("--include-inactive", action="store_true", help="For --api announcements.")
    announcements.add_argument("--print", action="store_true", help="Print markdown to stdout.")
    announcements.add_argument(
        "--headers-file",
        default=None,
        help="Use logged-in browser request headers copied from DevTools.",
    )
    announcements.add_argument(
        "--refresh-session",
        action="store_true",
        help="Open/reuse a Playwright browser profile and update --headers-file before fetching.",
    )
    announcements.add_argument(
        "--profile-dir",
        default=default_profile,
        help="Persistent browser profile for --refresh-session.",
    )
    announcements.add_argument(
        "--headless-refresh",
        action="store_true",
        help="Refresh session without showing a browser window.",
    )

    doctor = subparsers.add_parser(
        "doctor",
        help="Check that everything (Python, yt-dlp, node, ffmpeg, Chromium, cookies) is ready to go.",
    )
    doctor.add_argument("--headers-file", default=default_headers)
    doctor.add_argument("--youtube-cookies", default=default_cookies)
    doctor.add_argument("--fix", action="store_true",
                        help="Try to auto-install missing pieces (pip, Chromium, winget/brew).")

    pick = subparsers.add_parser(
        "pick",
        help="Interactive: list your active courses, you pick one, it downloads everything.",
    )
    pick.add_argument("--out", default=None,
                      help="Output directory. Default: ~/Documents/gcm_material "
                           "(uses an existing local materials folder only if the Documents materials folder is absent).")
    pick.add_argument("--headers-file", default=default_headers)
    pick.add_argument("--refresh-session", action="store_true",
                      help="Open the browser to refresh login before listing.")
    pick.add_argument("--profile-dir", default=default_profile)
    pick.add_argument("--youtube-cookies", default=default_cookies)
    pick.add_argument("--yt-dlp", default="yt-dlp")
    pick.add_argument("--state", default="active",
                      help="enrollment_state filter (default: active).")
    pick.add_argument("--skip-pdfs", action="store_true")
    pick.add_argument("--skip-pages", action="store_true")
    pick.add_argument("--skip-announcements", action="store_true", help="Skip course announcements.")
    pick.add_argument("--skip-youtube", action="store_true")
    pick.add_argument("--skip-cool-videos", action="store_true")
    pick.add_argument(
        "--keep-terminal", action="store_true",
        help="Don't close the PowerShell window on quit (Windows only).",
    )
    pick.add_argument(
        "--lang", choices=["zh", "en"], default="zh",
        help="UI language (default: zh / Traditional Chinese).",
    )

    course = subparsers.add_parser(
        "download-course",
        help="Download every PDF, Page, YouTube link and NTU CDN video for a course.",
    )
    course.add_argument("--course-id", required=True, help="Canvas course id (e.g. 60804).")
    course.add_argument("--headless", action="store_true", help="Never open a visible browser window; fail instead of asking to log in when the saved login has expired.")
    course.add_argument("--out", default=None,
                        help="Output directory. Default: ~/Documents/gcm_material "
                             "(uses an existing local materials folder only if the Documents materials folder is absent).")
    course.add_argument(
        "--headers-file",
        default=default_headers,
        help="Logged-in browser request headers (Canvas session cookie).",
    )
    course.add_argument(
        "--refresh-session",
        action="store_true",
        help="Open the Playwright browser and refresh --headers-file before starting.",
    )
    course.add_argument(
        "--profile-dir",
        default=default_profile,
        help="Persistent Playwright Chromium profile directory.",
    )
    course.add_argument(
        "--youtube-cookies",
        default=default_cookies,
        help="Netscape cookies.txt for yt-dlp.",
    )
    course.add_argument("--yt-dlp", default="yt-dlp", help="yt-dlp executable.")
    course.add_argument("--skip-pdfs", action="store_true")
    course.add_argument("--skip-pages", action="store_true")
    course.add_argument("--skip-announcements", action="store_true", help="Skip course announcements.")
    course.add_argument("--skip-youtube", action="store_true")
    course.add_argument("--skip-cool-videos", action="store_true")

    notebook = subparsers.add_parser(
        "gemini-notebook",
        aliases=["notebooklm"],
        help="Import an existing course folder into personal Gemini Notebook.",
    )
    notebook_course = notebook.add_mutually_exclusive_group()
    notebook_course.add_argument("--course-dir", help="One course folder; omit to open the interactive course picker.")
    notebook_course.add_argument("--course-id", help="Import exactly one downloaded course by ID without any selection prompts.")
    notebook.add_argument("--out", default=None, help="Materials root to list in the interactive picker.")
    notebook_mode = notebook.add_mutually_exclusive_group()
    notebook_mode.add_argument("--dry-run", action="store_true", help="Preview candidates without downloading materials or opening Notebook. Drive listings require Drive access.")
    notebook_mode.add_argument("--guide", action="store_true", help="Interactive notebook selection before importing.")
    notebook_mode.add_argument("--verify-only", action="store_true", help="Read-only API check of remote sources and local journal; never upload or create notebooks.")
    for target in (pick, course, notebook):
        if target is not notebook:
            import_mode = target.add_mutually_exclusive_group()
            import_mode.add_argument("--gemini-notebook", "--notebooklm", dest="gemini_notebook", action="store_true",
                                     help="Import course documents after downloading.")
            import_mode.add_argument("--no-gemini-notebook", "--no-notebooklm", dest="no_gemini_notebook", action="store_true",
                                     help="Skip the Gemini Notebook offer after downloading.")
        target.add_argument("--gemini-notebook-url", "--notebooklm-url", dest="gemini_notebook_url", default=None,
                            help="Existing notebook URL; otherwise reuse the course mapping or create a notebook.")
        target.add_argument("--gemini-notebook-storage", "--notebooklm-storage", dest="gemini_notebook_storage", default=None,
                            help="API storage_state.json path; otherwise use NOTEBOOKLM_HOME / notebooklm-py profile settings.")
        target.add_argument("--gemini-notebook-no-media", "--notebooklm-no-media", dest="gemini_notebook_include_media", action="store_false",
                            help="Skip local audio/video files (imported by default).")
        target.add_argument("--show-skipped", action="store_true",
                            help="List skipped Gemini Notebook files by reason (default: show only the count).")
        target.add_argument("--gemini-notebook-max-sources", "--notebooklm-max-sources", dest="gemini_notebook_max_sources", type=int,
                            help="Override the detected sources-per-notebook limit (fallback: 50).")

    for target in (pick, course, notebook):
        target.add_argument("--storage", choices=["local", "drive", "both"], default=None,
                            help="Where materials live for this run: this computer, Google Drive "
                                 "(My Drive/gcm_material), or both. Default: the saved choice, else local.")

    storage = subparsers.add_parser("storage", help="Show or change where materials are kept by default.")
    storage.add_argument("choice", nargs="?", choices=["local", "drive", "both"])
    storage.add_argument("--out", default=None, help="Local materials folder to offer for upload when switching.")

    for target in (course, notebook):
        target.add_argument("--lang", choices=["zh", "en"], default="zh",
                            help="UI language (default: zh / Traditional Chinese).")

    subparsers.add_parser("mcp", help="Run the MCP server for local AI clients (started by the client).")

    sync = subparsers.add_parser("sync", help="Download course files and module metadata.")
    sync.add_argument("--state", default="active", help="Canvas enrollment_state filter.")
    sync.add_argument("--all", action="store_true", help="Sync all courses returned by Canvas.")
    sync.add_argument(
        "--course-id",
        action="append",
        default=[],
        help="Canvas course id. Repeat or pass comma-separated ids.",
    )
    sync.add_argument("--name-contains", default=None, help="Sync courses whose names contain this text.")
    sync.add_argument("--out", default="materials", help="Output directory.")
    sync.add_argument("--dry-run", action="store_true", help="Show what would be downloaded.")
    sync.add_argument("--no-modules", action="store_true", help="Skip modules.json snapshots.")

    for download_parser in (pick, course):
        download_parser.add_argument("--workers", type=int, choices=range(1, 5), default=3,
                                     help="Maximum simultaneous file transfers (1-4, default 3).")
        download_parser.add_argument("--verify-files", action="store_true",
                                     help="Verify local SHA-256 checksums before skipping downloads.")
    sync.add_argument("--verify-files", action="store_true", help="Verify local SHA-256 checksums.")
    return parser


def _cmd_courses(client: CanvasClient, args: argparse.Namespace) -> int:
    courses = client.list_courses(enrollment_state=args.state)
    if not courses:
        print("No courses found.")
        return 0

    rows = [
        (
            str(course.get("id", "")),
            str(course.get("course_code") or ""),
            str(course.get("name") or ""),
        )
        for course in courses
    ]
    _print_table(("id", "code", "name"), rows)
    return 0


def _cmd_sync(client: CanvasClient, args: argparse.Namespace) -> int:
    course_ids = _split_course_ids(args.course_id)
    if not args.all and not args.name_contains and not course_ids:
        print("Choose what to sync: --all, --course-id, or --name-contains.")
        return 2

    available_courses = client.list_courses(enrollment_state=args.state)
    selected_courses = _select_courses(available_courses, all_courses=args.all, course_ids=course_ids, name_contains=args.name_contains)
    if not selected_courses:
        print("No matching courses found.")
        return 0

    # Even a sync preview opens the manifest to count changed files.
    output_dir = Path(args.out)
    store = ManifestStore(output_dir / ".ntu_cool_materials.sqlite3")
    try:
        stats = [
            sync_course_materials(
                client=client,
                course=course,
                output_dir=output_dir,
                store=store,
                include_modules=not args.no_modules,
                dry_run=args.dry_run,
                verify_files=args.verify_files,
            )
            for course in selected_courses
        ]
    finally:
        store.close()

    _print_sync_summary(stats, dry_run=args.dry_run)
    return 1 if any(item.failed for item in stats) else 0


def _windows_process_info(pid: int) -> tuple[int, str] | None:
    """(parent PID, lower-cased exe name) of `pid` from Windows' process snapshot."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_char * 260),
        ]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID = ctypes.c_void_p(-1).value
    h = ctypes.windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if h == INVALID or h == 0:
        return None
    try:
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if ctypes.windll.kernel32.Process32First(h, ctypes.byref(pe)):
            while True:
                if pe.th32ProcessID == pid:
                    name = pe.szExeFile.decode("mbcs", errors="replace").lower()
                    return int(pe.th32ParentProcessID), name
                if not ctypes.windll.kernel32.Process32Next(h, ctypes.byref(pe)):
                    break
    finally:
        ctypes.windll.kernel32.CloseHandle(h)
    return None


_WINDOWS_SHELLS = {"powershell.exe", "pwsh.exe", "cmd.exe"}


def _find_parent_shell(pid: int, process_info) -> int | None:
    """`pid` or one of its next two ancestors if it is a shell, else None."""
    for _ in range(3):
        info = process_info(pid)
        if info is None:
            return None
        parent_pid, name = info
        if name in _WINDOWS_SHELLS:
            return pid
        pid = parent_pid
    return None


def _close_parent_terminal_on_quit() -> None:
    """On Windows, close the surrounding terminal window when the user quits.

    Skipped when stdin isn't a tty (piped input / tests) so we never kill the
    caller's shell unintentionally.

    Implementation note: previous attempts spawned `cmd /c timeout && taskkill`
    detached, which briefly flashed two console windows. This version calls
    `TerminateProcess` directly via Win32 — no subprocess, no flashes, no cmd.
    The shell dies immediately; ConPTY / Windows Terminal notice and close
    the tab. Our own Python process dies along with the shell (we're its
    grandchild), but by this point we've already printed 'Bye.' and have
    nothing left to do.

    We walk up from our parent to the nearest shell, because pip's
    console-script wrapper (and the `py` launcher) can sit in between:
      powershell.exe  ←  what we kill
        └─ ntu-cool-gcm.exe   (= os.getppid())
            └─ python.exe     (= os.getpid())
    Only a known shell is ever terminated. Under `python -m ...` the
    grandparent is the terminal host or explorer.exe, which must never be
    killed — so if no shell is found within a few hops, do nothing.
    """
    if os.name != "nt":
        return
    if not console.stdin_is_interactive():
        return
    try:
        target_pid = _find_parent_shell(os.getppid(), _windows_process_info)
        if not target_pid:
            return
        import ctypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_TERMINATE = 0x0001
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(target_pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 0)
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        pass


def _windows_documents_folder() -> Path | None:
    """Ask Windows itself where the user's Documents folder really is.

    `~/Documents` works on most installs but breaks in two real cases:
      - OneDrive sync redirects "Documents" to ~/OneDrive/<localized>/...
        Often that's ~/OneDrive/文件/ on a Traditional Chinese system.
      - User moved Documents to D drive via Properties → Location.

    Windows' SHGetKnownFolderPath returns the actual filesystem path for
    FOLDERID_Documents, transparent to OneDrive redirect, locale, and any
    user customization. Returns None on non-Windows or if the call fails
    (caller falls back to ~/Documents)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Documents = {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
        folderid_documents = _GUID(
            0xFDD39AD0, 0x238F, 0x46AF,
            (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
        )

        SHGetKnownFolderPath = ctypes.windll.shell32.SHGetKnownFolderPath
        SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        SHGetKnownFolderPath.restype = ctypes.HRESULT

        path_ptr = ctypes.c_wchar_p()
        hr = SHGetKnownFolderPath(
            ctypes.byref(folderid_documents), 0, None, ctypes.byref(path_ptr),
        )
        if hr != 0 or not path_ptr.value:
            return None
        result = Path(path_ptr.value)
        ctypes.windll.ole32.CoTaskMemFree(path_ptr)
        return result
    except Exception:
        return None


def _default_documents_root() -> Path:
    """Where to put the materials folder by default (parent of gcm_material).

    Windows: SHGetKnownFolderPath if available (handles OneDrive + locale),
             else ~/Documents.
    Mac/Linux: ~/Documents.
    """
    win_docs = _windows_documents_folder()
    if win_docs is not None:
        return win_docs
    return Path.home() / "Documents"


def _resolve_output_dir(arg_value: str | None) -> Path:
    """Use --out when supplied. Otherwise the first existing library, Documents first; new ones go in Documents."""
    if arg_value:
        return Path(arg_value).expanduser()
    documents = _default_documents_root()
    # Libraries made before the rename to gcm_material keep working where they are.
    for library in (documents / "gcm_material", documents / "ntu-cool-gcm_material", Path("ntu-cool-gcm_material")):
        if library.is_dir():
            return library
    return documents / "gcm_material"


def _close_completed_login(browser: BrowserSession | None) -> None:
    """Close the visible SSO browser once its cookies have been persisted."""
    if browser is not None:
        browser.close()
    return None


def _cmd_pick(base_url: str, args: argparse.Namespace) -> int:
    """Check dependencies, select courses interactively and download them.

    Setup attempts to install missing required components that have an installer.
    The picker saves any fresh SSO login and closes its window after listing
    courses. Downloads use the saved headers and can recover the session.
    """
    set_lang(args.lang)
    headers_path = Path(args.headers_file)
    youtube_cookies = Path(args.youtube_cookies)

    @cache
    def setup(scope: str) -> bool:
        # Never upgrade Playwright while a browser is running. Media tools
        # are needed only if a selected course has a missing video.
        packages = ("playwright",) if scope == "base" else ("yt-dlp",)
        auto_update_dependencies(_secrets_dir(), packages=packages)
        return ensure_ready(headers_path=headers_path, youtube_cookies_path=youtube_cookies,
                            state_path=_secrets_dir() / "setup_state.json", scope=scope)

    if not setup("base"):
        return 1

    if args.storage is None and console.stdin_is_interactive():
        from .drive_sync import saved_storage
        if saved_storage() is None:
            if _set_storage(_ask_storage(), args.out):
                return 1

    if origin(base_url) == origin(DEFAULT_BASE_URL):
        from .ntu_credentials import offer_credentials
        offer_credentials()

    browser: BrowserSession | None = None

    def _open_login_browser() -> bool:
        """Open Playwright, complete SSO, dump cookies. Updates the outer
        `browser` reference. Returns True on success."""
        nonlocal browser
        if origin(base_url) != origin(DEFAULT_BASE_URL):
            print(t("自訂 Canvas 網址請用 ntu-cool-session 重新登入。",
                    "For a custom Canvas origin, refresh login with ntu-cool-session."))
            return False
        try:
            new_browser = open_browser_session(
                profile_dir=Path(args.profile_dir), headless=False, course_id=None,
            )
        except PermissionError as exc:
            # e.g. launched from C:\WINDOWS\system32 (elevated PowerShell) where
            # the profile/secrets dir can't be created. With the home-anchored
            # default this is rare, but a custom --profile-dir on a read-only
            # path can still hit it. Tell the user how to recover instead of
            # dumping a traceback.
            print(t(
                f"無法建立登入資料夾(存取被拒): {exc}",
                f"Could not create the login folder (access denied): {exc}",
            ))
            print(t(
                "  → 請改在可寫入的資料夾執行,例如先打 `cd $HOME` 再跑 `get-class-material`。",
                "  → Run from a writable folder, e.g. `cd $HOME` then `get-class-material`.",
            ))
            return False
        except Exception as exc:  # RuntimeError from SSO, or Playwright's own Error
            print(t(f"無法啟動瀏覽器: {exc}", f"Could not start browser: {exc}"))
            return False
        if not _dump_cookies_to_headers_file(new_browser.context, headers_path):
            new_browser.close()
            print(t("瀏覽器內沒有 NTU COOL 的 cookies。", "No NTU COOL cookies found in browser context."))
            return False
        print(t(f"  已寫入登入憑證 → {headers_path}", f"  saved login → {headers_path}"))
        if browser is not None:
            browser.close()
        browser = new_browser
        return True

    just_refreshed = False
    if args.refresh_session or not headers_path.exists():
        if not headers_path.exists() and not args.refresh_session:
            print(t(
                f"找不到登入憑證 ({headers_path}),開啟瀏覽器登入...",
                f"No saved login at {headers_path}; opening browser to log in...",
            ))
        if not _open_login_browser():
            return 1
        just_refreshed = True

    try:
        client = CanvasSessionClient(base_url=base_url, headers=read_headers_file(headers_path, base_url=base_url))
    except (OSError, ValueError) as exc:
        if browser is not None:
            browser.close()
        print(t(f"無法讀取登入憑證: {exc}", f"Could not read saved login: {exc}"))
        return 1

    # A timeout leaves the login status unknown. Only the expired result opens SSO here.
    if not just_refreshed:
        with spinner(t("連線 NTU COOL 中…", "Connecting to NTU COOL…")):
            preflight = client.check_auth()
    else:
        preflight = None
    if preflight == AUTH_EXPIRED:
        print(t(
            "登入已過期,開啟瀏覽器重新登入...",
            "Login expired; opening browser to re-authenticate...",
        ))
        if not _open_login_browser():
            if browser is not None:
                browser.close()
            print(t("無法重新登入。", "Could not re-authenticate."))
            return 1
        client = CanvasSessionClient(base_url=base_url, headers=read_headers_file(headers_path, base_url=base_url))

    def _list_courses_with_auto_refresh(enrollment_state: str) -> list[dict[str, Any]] | None:
        """Retry a 401 once after a successful login if no browser is already open."""
        nonlocal client
        loading = t("讀取課程清單中…", "Loading your courses…")
        try:
            with spinner(loading):
                return client.list_courses(enrollment_state=enrollment_state)
        except CanvasAPIError as exc:
            if exc.status_code != 401 or browser is not None:
                raise
            print(t(
                "登入已過期,開啟瀏覽器重新登入...",
                "Login expired; opening browser to re-authenticate...",
            ))
            if not _open_login_browser():
                # The login error was already reported. The original 401 is stale.
                return None
            client = CanvasSessionClient(base_url=base_url, headers=read_headers_file(headers_path, base_url=base_url))
            with spinner(loading):
                return client.list_courses(enrollment_state=enrollment_state)

    try:
        courses = _list_courses_with_auto_refresh(args.state)
        if courses is None:
            return 1
    except CanvasAPIError as exc:
        if browser is not None:
            browser.close()
        print(t(f"無法列出課程: {exc}", f"Could not list courses: {exc}"))
        return 1

    if not courses:
        if browser is not None:
            browser.close()
        print(t(
            "找不到課程。可以試試 --refresh-session 重新登入,或用 --state 改變過濾條件。",
            "No courses found. Try --refresh-session, or --state to change the filter.",
        ))
        return 0

    # The header file and saved cookies let later stages resume this session
    # after the visible login window closes.
    if browser is not None:
        _close_completed_login(browser)
        browser = None
        print(t(
            "NTU COOL 登入完成；登入頁面已關閉。",
            "NTU COOL login complete; the login window has been closed.",
        ))

    def _import_gemini_notebook(course_dir: Path) -> None:
        nonlocal gemini_notebook_failed
        if _cmd_gemini_notebook(course_dir, args):
            gemini_notebook_failed = True

    def _gemini_notebook_prompt_enabled() -> bool:
        nonlocal gemini_notebook_hint_shown
        if getattr(args, "no_gemini_notebook", False) or not console.stdin_is_interactive():
            return False
        from .gemini_notebook_api import api_available, install_hint
        if api_available():
            return True
        # Offering an import that can only fail is worse than not asking.
        if not gemini_notebook_hint_shown:
            gemini_notebook_hint_shown = True
            print(t(
                "\n提示：安裝 notebooklm-py 後，下載完成時可直接匯入 Gemini Notebook：\n",
                "\nTip: install notebooklm-py to import into Gemini Notebook after downloading:\n",
            ) + install_hint())
        return False

    def _run_download(course: dict[str, Any], *, offer_gemini_notebook: bool = True) -> bool:
        """Download one course. Any course folder produced (even with some
        failed items) is recorded in `course_dirs` so a batch can offer the
        Gemini Notebook import once at the end instead of per course."""
        nonlocal client
        course_id = str(course["id"])
        course_dirs.pop(course_id, None)
        print(t(
            f"\n→ {course.get('name')!r} (課程 ID {course_id})\n",
            f"\n→ {course.get('name')!r} (course id {course_id})\n",
        ))
        try:
            # A previous course may have refreshed the saved session internally.
            client = CanvasSessionClient(base_url=base_url, headers=read_headers_file(headers_path, base_url=base_url))
            plan = download_course(
                course_id=course_id,
                output_dir=_download_root(args), prepare=_download_prepare(args),
                base_url=base_url,
                headers_path=headers_path,
                refresh_session=False,
                client=client,
                browser=browser,
                prepare_media=lambda: setup("media"),
                yt_cookies=Path(args.youtube_cookies),
                yt_dlp=args.yt_dlp,
                profile_dir=Path(args.profile_dir),
                skip_pdfs=args.skip_pdfs,
                skip_pages=args.skip_pages,
                skip_announcements=args.skip_announcements,
                skip_youtube=args.skip_youtube,
                skip_cool_videos=args.skip_cool_videos,
                verify_files=args.verify_files, workers=args.workers,
            )
            successful = getattr(plan, "stats", None) is None or plan.stats.successful
            course_dirs[course_id] = plan.course_dir
            successful = not _finish_drive(plan.course_dir, getattr(plan, "retired", []), args) and successful
            # A few failed items (e.g. one unavailable YouTube video) must not
            # hide the Gemini Notebook offer: the rest of the materials are on disk.
            if offer_gemini_notebook:
                if getattr(args, "gemini_notebook", False):
                    _import_gemini_notebook(plan.course_dir)
                elif _gemini_notebook_prompt_enabled():
                    if console.choose(t("\n要將這門課匯入 Gemini Notebook 嗎？[y/N]：",
                                        "\nImport this course into Gemini Notebook? [y/N]: "), {"y", "n"}, "n") == "y":
                        _import_gemini_notebook(plan.course_dir)
            return successful
        except (RuntimeError, OSError, ValueError) as exc:
            print(t(f"下載失敗: {exc}", f"download failed: {exc}"))
            return False

    gemini_notebook_failed = False
    gemini_notebook_hint_shown = False
    course_dirs: dict[str, Path] = {}
    n = len(courses)
    downloaded_in_session: set[str] = set()
    failed_courses: set[str] = set()

    def _quit(_message: str = "") -> int:
        if not args.keep_terminal:
            _close_parent_terminal_on_quit()
        return 1 if gemini_notebook_failed or failed_courses else 0

    def _print_course_list() -> None:
        print(t(
            f"\n找到 {len(courses)} 門課程:\n",
            f"\nFound {len(courses)} course(s):\n",
        ))
        for i, c in enumerate(courses, 1):
            name = c.get("name") or c.get("course_code") or str(c.get("id"))
            code = c.get("course_code")
            suffix = f"  [{code}]" if code and code != name else ""
            mark = "  ✓" if str(c.get("id")) in downloaded_in_session else ""
            print(f"  {i}) {name}{suffix}{mark}")

    def _confirm_redownload(course: dict[str, Any]) -> bool:
        try:
            ans = input(t(
                f"⚠ 剛剛已經下載過「{_course_label(course)}」。\n"
                f"  再跑一次只會檢查是否有新檔案,要繼續嗎? [y/N]: ",
                f"⚠ You already downloaded \"{_course_label(course)}\" this session.\n"
                f"  Re-running just checks for new files. Continue? [y/N]: ",
            )).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in {"y", "yes"}

    def _wrap_download(course: dict[str, Any], *, force: bool = False,
                       offer_gemini_notebook: bool = True) -> bool:
        """Returns False only when the user declined a re-download."""
        if not force and str(course.get("id")) in downloaded_in_session:
            if not _confirm_redownload(course):
                return False
        cid = str(course["id"])
        if _run_download(course, offer_gemini_notebook=offer_gemini_notebook):
            downloaded_in_session.add(cid)
            failed_courses.discard(cid)
        else:
            failed_courses.add(cid)
            downloaded_in_session.discard(cid)
        return True

    def _offer_gemini_notebook_batch(targets: list[dict[str, Any]]) -> None:
        """After a multi-course batch, ask once which courses to import."""
        ready = [c for c in targets if str(c["id"]) in course_dirs]
        if not ready:
            return
        if getattr(args, "gemini_notebook", False):
            for course in ready:
                _import_gemini_notebook(course_dirs[str(course["id"])])
            return
        if not _gemini_notebook_prompt_enabled():
            return
        print(t("\n已下載的課程:\n", "\nDownloaded courses:\n"))
        for i, course in enumerate(ready, 1):
            print(f"  {i}) {_course_label(course)}")
        while True:
            try:
                raw = input(t(
                    f"\n要將哪些課程匯入 Gemini Notebook? (1-{len(ready)} 可空格多選, a = 全部, 直接 Enter = 不匯入)\n> ",
                    f"\nImport which courses into Gemini Notebook? (1-{len(ready)} space-separated, a = all, Enter = none)\n> ",
                )).strip().lower()
            except (EOFError, KeyboardInterrupt):
                return
            if raw in {"", "n", "no", "q"}:
                return
            if raw in {"a", "all", "y", "yes"}:
                chosen = ready
                break
            indices = _parse_multi_indices(raw, len(ready))
            if indices is not None:
                chosen = [ready[i] for i in indices]
                break
            print(t(
                f"無效輸入: {raw!r}。請輸入 1-{len(ready)}(可空格多選)、a、或直接 Enter。",
                f"Invalid choice: {raw!r}. Enter 1-{len(ready)} (space-separated OK), a, or Enter.",
            ))
        for i, course in enumerate(chosen, 1):
            print(f"\n=========== Gemini Notebook [{i}/{len(chosen)}] {_course_label(course)} ===========")
            _import_gemini_notebook(course_dirs[str(course["id"])])

    class _UserQuit(Exception):
        """Leave the course picker when a selection menu receives a quit request."""

    def _pick_historical_course() -> list[dict[str, Any]] | None:
        """Two-step picker for past semesters: pick semester, then pick course(s).

        Returns a list with 1+ courses (single pick = 1 course, 'a' = every course
        in that semester), or None when the user backs out at the TOP level of
        this picker (b/empty from the semester prompt). 'b' from the
        course-in-semester prompt goes back to the semester prompt only.
        Raises _UserQuit if 'q' is typed anywhere."""
        try:
            historical = client.list_courses(enrollment_state="completed")
        except CanvasAPIError as exc:
            print(t(f"無法取得過去課程: {exc}", f"Could not fetch past courses: {exc}"))
            return None
        historical = [c for c in historical if c.get("name") or c.get("course_code")]
        if not historical:
            print(t("找不到任何過去的課程。", "No past courses found."))
            return None

        groups: dict[str, list[dict[str, Any]]] = {}
        for c in historical:
            term = c.get("term") or {}
            term_name = str(term.get("name") or "(未指定學期)")
            groups.setdefault(term_name, []).append(c)
        # Term names are free-form. NTU's year-prefixed labels generally sort newest first.
        term_names = sorted(groups.keys(), reverse=True)

        while True:  # semester picker (re-entered if course-level user picks 'b')
            print(t(
                f"\n找到 {len(historical)} 門過去課程,分布在 {len(term_names)} 個學期:\n",
                f"\nFound {len(historical)} past course(s) across {len(term_names)} semester(s):\n",
            ))
            for i, name in enumerate(term_names, 1):
                print(t(
                    f"  {i}) {name}  ({len(groups[name])} 門課)",
                    f"  {i}) {name}  ({len(groups[name])} courses)",
                ))
            try:
                raw = input(t(
                    f"\n選擇學期 (1-{len(term_names)}, b = 返回, q = 離開)\n> ",
                    f"\nPick semester (1-{len(term_names)}, b = back, q = quit)\n> ",
                )).strip()
            except (EOFError, KeyboardInterrupt):
                raise _UserQuit()
            cmd = raw.lower()
            if cmd in {"q", "quit", "exit"}:
                raise _UserQuit()
            if cmd in {"b", "back", ""}:
                return None
            try:
                idx = int(raw) - 1
                if idx < 0:
                    raise IndexError
                term_name = term_names[idx]
                term_courses = groups[term_name]
            except (ValueError, IndexError):
                print(t(
                    f"無效輸入: {raw!r}。請輸入 1-{len(term_names)}、b、或 q。",
                    f"Invalid choice: {raw!r}. Enter 1-{len(term_names)}, b, or q.",
                ))
                continue

            while True:  # course-in-semester picker
                print(t(f"\n{term_name} 的課程:\n", f"\nCourses in {term_name}:\n"))
                for i, c in enumerate(term_courses, 1):
                    name = c.get("name") or c.get("course_code") or str(c.get("id"))
                    code = c.get("course_code")
                    suffix = f"  [{code}]" if code and code != name else ""
                    mark = "  ✓" if str(c.get("id")) in downloaded_in_session else ""
                    print(f"  {i}) {name}{suffix}{mark}")
                try:
                    raw = input(t(
                        f"\n選擇課程 (1-{len(term_courses)} 可空格多選, a = 下載全部, b = 返回, q = 離開)\n> ",
                        f"\nPick course(s) (1-{len(term_courses)} space-separated OK, a = all, b = back, q = quit)\n> ",
                    )).strip()
                except (EOFError, KeyboardInterrupt):
                    raise _UserQuit()
                cmd = raw.lower()
                if cmd in {"q", "quit", "exit"}:
                    raise _UserQuit()
                if cmd in {"b", "back", ""}:
                    break  # back to semester picker (outer loop)
                if cmd in {"a", "all"}:
                    return list(term_courses)
                indices = _parse_multi_indices(raw, len(term_courses))
                if indices is not None:
                    return [term_courses[i] for i in indices]
                print(t(
                    f"無效輸入: {raw!r}。請輸入 1-{len(term_courses)}(可空格多選)、a、b、或 q。",
                    f"Invalid choice: {raw!r}. Enter 1-{len(term_courses)} (space-separated OK), a, b, or q.",
                ))
                continue

    def _ask_pick_number() -> list[dict[str, Any]] | None:
        """Show the course list and ask the user to pick. Returns:
          - [single course]            if user typed a number
          - [course_a, course_b, ...]  if user typed several numbers (e.g. "1 3 5")
          - [all courses]              if user typed 'a'
          - [chosen from history]      if user took the 'h' branch
        Raises _UserQuit on 'q'."""
        _print_course_list()
        while True:
            try:
                raw = input(t(
                    f"\n選擇課程 (1-{n} 可空格多選如 \"1 3 5\", h = 過去課程, a = 下載全部, en = English, q = 離開)\n> ",
                    f"\nPick course(s) (1-{n} space-separated for multi like \"1 3 5\", h = past, a = all, zh = 中文, q = quit)\n> ",
                )).strip()
            except (EOFError, KeyboardInterrupt):
                raise _UserQuit()
            cmd = raw.lower()
            if cmd in {"q", "quit", "exit", ""}:
                raise _UserQuit()
            if cmd in {"en", "zh"} and cmd != get_lang():
                set_lang(cmd)
                _print_course_list()
                continue
            if cmd in {"a", "all"}:
                return list(courses)
            if cmd in {"h", "history"}:
                chosen_list = _pick_historical_course()
                if chosen_list:
                    return chosen_list
                _print_course_list()
                continue
            indices = _parse_multi_indices(raw, n)
            if indices is not None:
                return [courses[i] for i in indices]
            print(t(
                f"無效輸入: {raw!r}。請輸入 1-{n}(可空格多選)、h、a、en、或 q。",
                f"Invalid choice: {raw!r}. Enter 1-{n} (space-separated OK), h, a, zh, or q.",
            ))

    def _download_each(targets: list[dict[str, Any]]) -> None:
        """Download a single course (1-element list) or many in sequence."""
        if len(targets) > 1:
            print(t(
                f"\n→ 開始依序下載全部 {len(targets)} 門課程...",
                f"\n→ Downloading all {len(targets)} courses sequentially...",
            ))
            ran: list[dict[str, Any]] = []
            for i, course in enumerate(targets, 1):
                print(f"\n=========== [{i}/{len(targets)}] ===========")
                if _wrap_download(course, offer_gemini_notebook=False):
                    ran.append(course)
            _offer_gemini_notebook_batch(ran)
        else:
            _wrap_download(targets[0])

    try:
        try:
            _download_each(_ask_pick_number())
            # Subsequent iterations: small action menu, list shown only after 'c'/'h'.
            while True:
                try:
                    raw = input(t(
                        "\n下一個動作: c = 繼續下載別的 / a = 下載全部 / h = 過去課程 / en = English / q = 離開\n> ",
                        "\nNext: c = pick another / a = all / h = past courses / zh = 中文 / q = quit\n> ",
                    )).strip()
                except (EOFError, KeyboardInterrupt):
                    return _quit()
                cmd = raw.lower()
                if cmd in {"q", "quit", "exit", ""}:
                    return _quit()
                if cmd in {"en", "zh"} and cmd != get_lang():
                    set_lang(cmd)
                    continue
                if cmd in {"a", "all"}:
                    _download_each(list(courses))
                    continue
                if cmd in {"c", "continue"}:
                    _download_each(_ask_pick_number())
                    continue
                if cmd in {"h", "history"}:
                    chosen_list = _pick_historical_course()
                    if chosen_list:
                        _download_each(chosen_list)
                    continue
                print(t(
                    f"無效輸入: {raw!r}。請輸入 c、a、h、en、或 q。",
                    f"Invalid choice: {raw!r}. Enter c, a, h, zh, or q.",
                ))
        except _UserQuit:
            return _quit()
    finally:
        if browser is not None:
            browser.close()


def _cmd_download_course(base_url: str, args: argparse.Namespace) -> int:
    headers_path = Path(args.headers_file)
    if not args.refresh_session and not headers_path.exists():
        print(f"No headers file at {headers_path}.")
        print("Tip: pass --refresh-session to open the browser and create one.")
        return 2
    try:
        plan = download_course(
            course_id=args.course_id,
            output_dir=_download_root(args), prepare=_download_prepare(args),
            base_url=base_url,
            headless=getattr(args, "headless", False),
            headers_path=headers_path,
            refresh_session=args.refresh_session,
            yt_cookies=Path(args.youtube_cookies),
            yt_dlp=args.yt_dlp,
            profile_dir=Path(args.profile_dir),
            skip_pdfs=args.skip_pdfs,
            skip_pages=args.skip_pages,
            skip_announcements=args.skip_announcements,
            skip_youtube=args.skip_youtube,
            skip_cool_videos=args.skip_cool_videos,
            verify_files=args.verify_files, workers=args.workers,
        )
        result = 0 if getattr(plan, "stats", None) is None or plan.stats.successful else 1
        result = max(result, _finish_drive(plan.course_dir, getattr(plan, "retired", []), args))
        # Like `pick`, one failed item (e.g. a private YouTube video) must not
        # block importing everything else that did download.
        if getattr(args, "gemini_notebook", False):
            result = max(result, _cmd_gemini_notebook(plan.course_dir, args))
        return result
    except RuntimeError as exc:
        print(f"download-course aborted: {exc}")
        return 1


def _drive_failed(exc: Exception, course_dir: Path | None = None) -> int:
    from .drive_sync import DriveError
    # Library errors can echo OAuth URLs or tokens, so only our own messages are shown in full.
    detail = str(exc) if isinstance(exc, DriveError) else t(
        f"連線或權限錯誤（{type(exc).__name__}）", f"connection or permission error ({type(exc).__name__})")
    print(t(f"Google 雲端硬碟同步未完成：{detail}", f"Google Drive sync incomplete: {detail}"))
    if course_dir is not None:
        print(t(f"教材仍保留在本機：{course_dir}", f"The materials are still on disk: {course_dir}"))
    return 1


_drive_courses: dict[Path, Any] = {}


def _storage(args: argparse.Namespace) -> str:
    from .drive_sync import saved_storage
    return getattr(args, "storage", None) or saved_storage() or "local"


def _download_root(args: argparse.Namespace) -> Path:
    if _storage(args) == "drive":
        from .drive_sync import staging_root
        return staging_root()
    return _resolve_output_dir(args.out)


def _connect_drive(args: argparse.Namespace):
    from .drive_sync import connect
    return connect(allow_sign_in=getattr(args, "headless", False) is not True)


def _drive_course_for(course_dir: Path, args: argparse.Namespace):
    from .drive_sync import DriveCourse
    if course_dir not in _drive_courses:
        _drive_courses[course_dir] = DriveCourse.open(_connect_drive(args), course_dir.name)
    return _drive_courses[course_dir]


def _prepare_cloud_course(course_dir: Path, args: argparse.Namespace) -> dict[str, tuple[int, str | None]] | None:
    """Cloud-only download: bring down the download record and announcements; the rest stays in Drive."""
    from .drive_sync import DriveError
    try:
        return _pull_bookkeeping(course_dir, args)
    except DriveError:
        raise
    except Exception as exc:
        # The download stages only report RuntimeError cleanly; library errors may carry request URLs.
        raise DriveError(t(f"無法讀取 Google 雲端硬碟（{type(exc).__name__}）",
                           f"Couldn't read Google Drive ({type(exc).__name__})")) from None


def _bookkeeping(relative: str, _item) -> bool:
    """Download and import records plus announcements: all that planning needs; Drive checksums cover the rest."""
    if relative.startswith("announcements/"):
        return relative.count("/") == 1 and not relative.endswith("/")
    return relative == "announcements/" or ("/" not in relative and relative.startswith("."))


def _pull_bookkeeping(course_dir: Path, args: argparse.Namespace) -> dict[str, tuple[int, str | None]] | None:
    course = _drive_course_for(course_dir, args)
    print(t("正在從 Google 雲端硬碟讀取下載紀錄…", "Reading the download record from Google Drive…"), flush=True)
    course.pull(course_dir, include=_bookkeeping)
    return course.remote_files()


def _prepare_both_course(course_dir: Path, args: argparse.Namespace) -> None:
    """Restore selected materials before Canvas checks local files against the manifest."""
    from .drive_sync import DriveError, local_only

    def include(relative: str, _item) -> bool:
        if relative in excluded and (course_dir / relative).exists():
            return False
        if relative.startswith("announcements/"):
            return getattr(args, "skip_announcements", False) is not True
        if relative.endswith("/") or relative.startswith("."):
            return not relative.startswith(".previous-course-files/")
        suffix = Path(relative).suffix.lower()
        if suffix in {".mp4", ".webm", ".mkv"}:
            return not (getattr(args, "skip_youtube", False) is True and getattr(args, "skip_cool_videos", False) is True)
        if suffix == ".md":
            return getattr(args, "skip_pages", False) is not True
        return getattr(args, "skip_pdfs", False) is not True

    args.drive_pull_failed = False
    try:
        excluded = local_only(course_dir)
        print(t("正在從 Google 雲端硬碟補齊教材…", "Restoring materials from Google Drive…"), flush=True)
        _drive_course_for(course_dir, args).pull(course_dir, include=include)
    except Exception as exc:
        # If the listing was incomplete, do not publish a potentially stale local manifest.
        args.drive_pull_failed = True
        _drive_failed(exc)
        if isinstance(exc, DriveError):
            raise
        print(t("這次只下載至本機，暫停上傳。", "Downloading locally only. Upload paused for this course."))


def _download_prepare(args: argparse.Namespace):
    storage = _storage(args)
    if storage == "both":
        return lambda course_dir: _prepare_both_course(course_dir, args)
    if storage == "drive":
        return lambda course_dir: _prepare_cloud_course(course_dir, args)
    return None


def _finish_drive(course_dir: Path, retired: list[tuple[Path, Path]], args: argparse.Namespace) -> int:
    """Sync downloads. Only verified files in cloud staging are eligible for cleanup."""
    storage = _storage(args)
    if storage == "local" or getattr(args, "dry_run", False) or getattr(args, "verify_only", False):
        return 0
    if storage == "both" and getattr(args, "drive_pull_failed", False) is True:
        return 1
    from .drive_sync import mark_uploaded
    print(t("正在同步到 Google 雲端硬碟…", "Syncing to Google Drive…"), flush=True)
    try:
        course = _drive_course_for(course_dir, args)
        root = course_dir.resolve()
        course.move([(old.resolve().relative_to(root).as_posix(), new.resolve().relative_to(root).as_posix())
                     for old, new in retired])
        sent = course.push(course_dir)
    except Exception as exc:
        mark_uploaded(course_dir, False)
        return _drive_failed(exc, course_dir)
    mark_uploaded(course_dir, storage == "drive")
    print(t(f"Google 雲端硬碟：上傳 {sent} 個檔案。", f"Google Drive: {sent} file(s) uploaded."))
    return 0


def _ask_storage() -> str:
    print(t("\n教材要存在哪裡？\n1) 這台電腦\n2) Google 雲端硬碟（本機只暫存）\n3) 兩邊都存",
            "\nWhere should materials be kept?\n1) This computer\n2) Google Drive (only staged locally)\n3) Both"))
    answer = console.choose(t("選擇 [1/2/3，預設 1]：", "Choose [1/2/3, default 1]: "), {"1", "2", "3"}, "1")
    return {"2": "drive", "3": "both"}.get(answer, "local")


def _set_storage(choice: str, out: str | None) -> int:
    """Save the default storage; when moving to Drive, offer to upload the local library (kept on disk)."""
    from .drive_sync import connect, drive_available, install_hint, push_course, save_storage, remember_local_files
    if choice != "local" and not drive_available():
        print(t("要使用 Google 雲端硬碟，請先安裝：\n", "To use Google Drive, install first:\n") + install_hint())
        return 1
    library = _resolve_output_dir(out)
    courses = sorted(p for p in library.iterdir() if p.is_dir() and not p.is_symlink()
                     and not p.name.startswith(".")) if choice != "local" and library.is_dir() else []
    migrate = bool(courses and console.stdin_is_interactive() and console.choose(t(
        f"要把本機現有的 {len(courses)} 門課上傳到 Google 雲端硬碟嗎？選 n 則只同步新增或變更的檔案。[Y/n]：",
        f"Upload {len(courses)} existing course(s) to Drive? Choose n to sync only new or changed files. [Y/n]: "),
        {"y", "n"}, "y") == "y")
    if courses:
        remember_local_files(library, [] if migrate else courses)
    save_storage(choice)
    print(t(f"已設定預設存放位置：{choice}", f"Default storage set to: {choice}"))
    if not migrate:
        return 0
    for course_dir in courses:
        print(t(f"上傳 {course_dir.name}…", f"Uploading {course_dir.name}…"), flush=True)
        try:
            push_course(connect(), course_dir)
        except Exception as exc:
            return _drive_failed(exc, course_dir)
    return 0


def _cmd_storage(args: argparse.Namespace) -> int:
    if args.choice:
        return _set_storage(args.choice, args.out)
    from .drive_sync import saved_storage
    print(saved_storage() or t("local（尚未設定）", "local (not set yet)"))
    return 0


def _drive_course(course_id: str | None, *, scratch: str | None = None, preview: bool = False) -> Path | None:
    """Pick a Drive course and bring down its records; None when the user cancels the menu.

    Materials stay in Drive: PDFs are added by link, other files are fetched only when uploaded.
    """
    from .drive_sync import DriveCourse, DriveError, connect, course_folders, staging_root
    drive = connect()
    folders = course_folders(drive)
    if course_id:
        names = [name for name in folders if name.endswith(f"({course_id})")]
        if len(names) != 1:
            raise DriveError(t(f"Google 雲端硬碟裡課程 {course_id} 有 {len(names)} 個資料夾。",
                               f"Found {len(names)} Google Drive folders for course {course_id}."))
        name = names[0]
    else:
        if not console.stdin_is_interactive():
            raise DriveError(t("非互動模式請提供 --course-id。", "Pass --course-id when not running interactively."))
        names = sorted(folders)
        print(t("\n選擇 Google 雲端硬碟上的課程：", "\nPick a course in Google Drive:"))
        for index, folder_name in enumerate(names, 1):
            print(f"{index}) {folder_name}")
        print(t("q) 返回", "q) Back"))
        answer = console.choose(t("選擇：", "Choice: "), {str(i) for i in range(1, len(names) + 1)}, "q")
        if answer == "q":
            return None
        name = names[int(answer) - 1]

    course_dir = ((Path(scratch) if scratch else staging_root()) / name).resolve()
    course_dir.mkdir(parents=True, exist_ok=True)
    course = DriveCourse(drive, folders[name])
    if not preview:
        _pull_import_records(course, course_dir)
    _drive_courses[course_dir] = course
    return course_dir


def _import_records() -> set[str]:
    from .gemini_notebook_journal import STATE_NAME
    from .gemini_notebook_plan import PART_CACHE_NAME
    return {STATE_NAME, PART_CACHE_NAME}


def _pull_import_records(course, course_dir: Path) -> None:
    from .drive_sync import confirm_staged, staging_root
    names = _import_records()
    course.pull(course_dir, include=lambda name, _: name in names)
    if course_dir.parent == staging_root().resolve():
        for name in names:
            path = course_dir / name
            if path.is_file() and name in course.index():
                item = course.index()[name]
                # A newer local journal may still need uploading. Keep it
                # until its bytes match Drive.
                confirm_staged(course_dir, path, item, required=False)


def _cmd_gemini_notebook(course_dir: Path | None, args: argparse.Namespace, *, guided: bool = False) -> int:
    if course_dir is None:
        from .gemini_notebook_flow import select_course_folder
        from .gemini_notebook_models import GeminiNotebookError
        try:
            course_dir = select_course_folder(_resolve_output_dir(args.out))
        except GeminiNotebookError as exc:
            print(t(f"Gemini Notebook 匯入未完成：{exc}", f"Gemini Notebook import incomplete: {exc}"))
            return 1
        if course_dir is None:
            return 0
        # Explicit preview/check modes are respected after folder selection.
        guided = not (getattr(args, "dry_run", False) or getattr(args, "verify_only", False))
    storage = _storage(args)
    inspect = getattr(args, "dry_run", False) or getattr(args, "verify_only", False)
    if storage == "local" or inspect:
        # A local preview/check must not open Drive. Cloud-only inspection
        # already has an existing folder and an isolated, temporary directory.
        drive = _drive_courses.get(course_dir) if storage == "drive" and not getattr(args, "course_dir", None) else None
        return _run_gemini_notebook(course_dir, args, guided=guided, drive=drive)

    from .drive_sync import course_folders, DriveCourse
    drive = _drive_courses.get(course_dir)
    try:
        if drive is None:
            client = _connect_drive(args)
            folder_id = course_folders(client).get(course_dir.name)
            if folder_id:
                drive = DriveCourse(client, folder_id)
        if drive is not None and (storage == "both" or course_dir not in _drive_courses):
            _pull_import_records(drive, course_dir)
        records = _import_records()
        before = {name: (course_dir / name).read_bytes() for name in records if (course_dir / name).is_file()}
    except Exception as exc:
        return _drive_failed(exc, course_dir)
    result = _run_gemini_notebook(course_dir, args, guided=guided, drive=drive)
    try:
        changed = {name for name in records if (course_dir / name).is_file()
                   and (course_dir / name).read_bytes() != before.get(name)}
        if changed:
            # Preserve pending entries after interrupted uploads without ever
            # publishing unrelated course files during a Notebook operation.
            if drive is None:
                drive = DriveCourse.open(client, course_dir.name)
            drive.push(course_dir, only=changed)
    except Exception as exc:
        return _drive_failed(exc, course_dir)
    return result


def _run_gemini_notebook(course_dir: Path, args: argparse.Namespace, *, guided: bool = False, drive=None) -> int:
    try:
        from .gemini_notebook_flow import guided_import
        from .gemini_notebook_api import run_api_import
        storage = Path(args.gemini_notebook_storage) if getattr(args, "gemini_notebook_storage", None) else None
        if guided or getattr(args, "guide", False):
            return guided_import(
                course_dir, notebook_url=args.gemini_notebook_url,
                include_media=args.gemini_notebook_include_media,
                max_sources=args.gemini_notebook_max_sources, storage_path=storage,
                show_skipped=args.show_skipped, drive=drive,
            )
        is_interactive = (
            console.stdin_is_interactive()
            and not getattr(args, "headless", False)
            and not getattr(args, "dry_run", False)
            and not getattr(args, "verify_only", False)
            and not getattr(args, "gemini_notebook_url", None)
        )
        run_api_import(course_dir, notebook_url=args.gemini_notebook_url,
                       include_media=args.gemini_notebook_include_media,
                       max_sources=args.gemini_notebook_max_sources,
                       dry_run=getattr(args, "dry_run", False),
                       verify_only=getattr(args, "verify_only", False),
                       storage_path=storage, interactive=is_interactive, show_skipped=args.show_skipped,
                       drive=drive)
        return 0
    except (RuntimeError, OSError, ValueError) as exc:
        # Only our own errors are safe to show; library errors may carry login URLs.
        from .gemini_notebook_models import GeminiNotebookError
        detail = str(exc) if isinstance(exc, GeminiNotebookError) else t(
            "本機檔案或 Gemini Notebook 連線失敗，請確認路徑和登入狀態。",
            "A local file or the Gemini Notebook connection failed; check the path and your login.")
        print(t(f"Gemini Notebook 匯入未完成：{detail}", f"Gemini Notebook import incomplete: {detail}"))
        if getattr(args, "dry_run", False) or getattr(args, "verify_only", False):
            return 1
        if _storage(args) == "drive" and not getattr(args, "course_dir", None):
            print(t("請重新執行雲端匯入，選擇原課程。", "Retry the Drive import and select the same course."))
            return 1
        if course_dir is not None:
            retry = f'ntu-cool-materials gemini-notebook --course-dir "{course_dir}"'
            print(t(f"已下載的教材都保留在本機；修正後可重試：\n  {retry}",
                    f"Everything downloaded stays on disk; after fixing, retry with:\n  {retry}"))
        return 1


def _cmd_announcements(client: CanvasClient, args: argparse.Namespace) -> int:
    course = client.get_course(args.course_id)
    if args.api == "announcements":
        announcements = client.list_announcements(
            args.course_id,
            start_date=args.start_date,
            end_date=args.end_date,
            active_only=not args.include_inactive,
        )
    else:
        announcements = client.list_course_announcements(args.course_id)

    json_path, markdown_path = write_announcements(Path(args.out), course, announcements)
    print(f"Saved {len(announcements)} announcement(s).")
    print(f"JSON: {json_path}")
    print(f"Markdown: {markdown_path}")

    if args.print:
        print()
        print("\n\n".join(announcement_markdown(item) for item in announcements))

    return 0


def _require_token(args: argparse.Namespace) -> str | None:
    token = args.token or os.environ.get(args.token_env)
    if not token:
        print(f"Missing token. Set {args.token_env} or pass --token.")
        return None
    return token


def _announcements_client(base_url: str, args: argparse.Namespace) -> CanvasClient | CanvasSessionClient | None:
    if args.refresh_session and not args.headers_file:
        args.headers_file = str(_secrets_dir() / "ntu_cool_headers.txt")

    if args.headers_file:
        try:
            headers = read_headers_file(Path(args.headers_file), base_url=base_url)
        except (OSError, ValueError) as exc:
            print(f"Could not read headers file: {exc}")
            return None
        return CanvasSessionClient(base_url=base_url, headers=headers)

    token = _require_token(args)
    if not token:
        print("Or pass --headers-file with logged-in browser request headers.")
        return None
    return CanvasClient(base_url=base_url, token=token)


def _courses_client(base_url: str, args: argparse.Namespace) -> CanvasClient | CanvasSessionClient | None:
    if args.refresh_session and not args.headers_file:
        args.headers_file = str(_secrets_dir() / "ntu_cool_headers.txt")

    if args.refresh_session:
        try:
            refresh_headers_file(
                course_id=None,
                base_url=base_url,
                profile_dir=Path(args.profile_dir),
                headers_path=Path(args.headers_file),
                headless=args.headless_refresh,
            )
        except Exception as exc:
            print(f"Could not refresh browser session: {exc}")
            return None

    if args.headers_file:
        try:
            headers = read_headers_file(Path(args.headers_file), base_url=base_url)
        except (OSError, ValueError) as exc:
            print(f"Could not read headers file: {exc}")
            return None
        return CanvasSessionClient(base_url=base_url, headers=headers)

    token = _require_token(args)
    if not token:
        print("Or pass --headers-file with logged-in browser request headers.")
        return None
    return CanvasClient(base_url=base_url, token=token)


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def _print_sync_summary(stats: list[SyncStats], *, dry_run: bool) -> None:
    mode = "would download" if dry_run else "downloaded"
    rows = [
        (
            item.course_id,
            item.course_name,
            str(item.downloaded),
            str(item.unchanged),
            str(item.skipped),
            str(item.failed),
        )
        for item in stats
    ]
    _print_table(("id", "course", mode, "unchanged", "skipped", "failed"), rows)
