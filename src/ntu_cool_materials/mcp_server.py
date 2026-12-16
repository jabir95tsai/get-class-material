"""MCP server: lets a local AI client list courses and download them, through the existing CLI."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .canvas_errors import CanvasAPIError, SessionExpiredError
from .http_io import DownloadError
from .session_client import DEFAULT_BASE_URL, CanvasSessionClient, read_headers_file
from .session_paths import secrets_dir
from .storage import lock_file

# -P: the client may start us in any project folder, whose files must not shadow our imports.
CLI = [sys.executable, "-P", "-m", "ntu_cool_materials"]
STATUS_WAIT_SEC = 10
LOG_LINES = 40
# One place for every AI app on this computer: each starts its own server, but they share the login and materials.
LOCK_FILE = Path.home() / ".ntu-cool-gcm" / "mcp_download.lock"
LOGIN_HINT = ("NTU COOL login is missing or expired. Ask the user to run this in their own terminal and sign in "
              "there, then try again: ntu-cool-materials courses --refresh-session")

server = MCPServer("ntu-cool-materials")


@dataclass
class _Course:
    course_id: int
    status: str = "queued"
    output: list[str] = field(default_factory=list)

    def log(self) -> str:
        """The end of the output, plus every failed item (marked ✗) from before it."""
        lines = list(self.output)
        earlier = dict.fromkeys(line for line in lines[:-LOG_LINES] if line.lstrip().startswith("✗"))
        return "".join([*earlier, *lines[-LOG_LINES:]])


class _Batch(threading.Thread):
    """Downloads courses one after another, because runs share a browser profile."""

    def __init__(self, course_ids: list[int], include_videos: bool, guard: BinaryIO) -> None:
        super().__init__(daemon=True)
        self.courses = [_Course(course_id) for course_id in dict.fromkeys(course_ids)]
        self.flags = [] if include_videos else ["--skip-youtube", "--skip-cool-videos"]
        self.process: subprocess.Popen[str] | None = None
        self.stopped = False
        self.guard = guard
        self.lock = threading.Lock()

    def run(self) -> None:
        with self.guard:
            for course in self.courses:
                course.status = "running"
                try:
                    succeeded = self._download(course)
                except Exception as exc:  # one course must not leave the rest queued forever
                    course.output.append(f"{type(exc).__name__}: {exc}\n")
                    succeeded = False
                course.status = "completed" if succeeded else "failed"

    def _download(self, course: _Course) -> bool:
        with self.lock:
            if self.stopped:
                return False
            process = self.process = subprocess.Popen(
                [*CLI, "download-course", f"--course-id={course.course_id}", "--headless", *self.flags],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=True,  # its own process group on POSIX, for _kill_tree; ignored on Windows
            )
        # A separate reader: a browser or ffmpeg left behind can hold the pipe open after the download exits.
        reader = threading.Thread(target=_read, args=(process, course.output), daemon=True)
        reader.start()
        code = process.wait()
        reader.join(timeout=5)
        if code != 0 and not self.stopped:
            _active_courses()  # if the login expired meanwhile, this raises the sign-in hint into the log
        return code == 0

    def stop(self) -> None:
        with self.lock:
            self.stopped = True
            if self.process is not None and self.process.poll() is None:
                _kill_tree(self.process)
        self.join(timeout=10)


def _kill_tree(process: subprocess.Popen[str]) -> None:
    """Also end yt-dlp, ffmpeg and the browser, which would otherwise keep writing the course's files."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        with suppress(ProcessLookupError, PermissionError):  # it ended just now; macOS reports EPERM
            os.killpg(process.pid, signal.SIGKILL)


def _read(process: subprocess.Popen[str], output: list[str]) -> None:
    assert process.stdout is not None
    with process.stdout as stream:
        for line in stream:
            output.append(line)


_batch: _Batch | None = None


def _active_courses() -> list[dict[str, Any]]:
    """Also the login check: an expired login gets 401 here, but 404 from check_auth's endpoint and single courses."""
    base_url = os.environ.get("NTU_COOL_BASE_URL") or DEFAULT_BASE_URL
    try:
        headers = read_headers_file(secrets_dir() / "ntu_cool_headers.txt", base_url=base_url)
    except (OSError, ValueError):
        raise ToolError(LOGIN_HINT) from None
    try:
        return CanvasSessionClient(base_url=base_url, headers=headers).list_courses()
    except SessionExpiredError:
        raise ToolError(LOGIN_HINT) from None
    except (CanvasAPIError, DownloadError) as exc:
        raise ToolError(str(exc)) from exc


@server.tool()
def list_courses() -> list[dict[str, Any]]:
    """List the user's active NTU COOL courses with the id that download_courses needs."""
    return [{"id": course.get("id"), "name": course.get("name"), "code": course.get("course_code"),
             "term": (course.get("term") or {}).get("name")} for course in _active_courses()]


@server.tool()
def download_courses(course_ids: list[int], include_videos: bool = False) -> dict[str, Any]:
    """Start downloading the files, pages and announcements of one or more courses in the background.

    Pass every course the user wants in one call: they download one after another, and a failed course does not
    stop the rest. A new call is refused until they have all ended. Files go wherever the user already configured
    (this computer, Google Drive or both). Existing files are kept and only missing or updated ones are fetched.
    Videos are large and slow: set include_videos only when the user asks for them. Follow with download_status.
    """
    global _batch
    if not course_ids:
        raise ToolError("Pass at least one course id from list_courses.")
    _active_courses()
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        guard = lock_file(LOCK_FILE)
    except BlockingIOError:
        raise ToolError("Courses are still downloading, started here or by another AI app on this computer. "
                        "Try again after they end.") from None
    batch = _batch = _Batch(course_ids, include_videos, guard)
    batch.start()
    return {"status": "running", "course_ids": [course.course_id for course in batch.courses]}


@server.tool()
def download_status() -> dict[str, Any]:
    """Report the latest downloads: none, running, completed or failed, and the same for each course.

    Each course has the end of its log plus every failed item. The log names the folder and the counts. "failed"
    can mean that only some items failed and the rest were saved. While downloads run, this waits a few seconds before
    answering, so it is safe to repeat.
    """
    batch = _batch
    if batch is None:
        return {"status": "none"}
    batch.join(timeout=STATUS_WAIT_SEC)
    if batch.is_alive():
        status = "running"
    else:
        status = "completed" if all(course.status == "completed" for course in batch.courses) else "failed"
    return {"status": status, "courses": [
        {"course_id": course.course_id, "status": course.status, "output": course.log()}
        for course in batch.courses]}


def stop_downloads() -> None:
    if _batch is not None:
        _batch.stop()


def run() -> int:
    try:
        server.run()
    finally:
        stop_downloads()  # a rerun resumes them; leaving one behind would let two runs write the same course
    return 0
