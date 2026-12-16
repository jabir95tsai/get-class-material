"""MCP tools: course listing, background downloads of one or more courses, and their status."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ntu_cool_materials import cli
from ntu_cool_materials.canvas_errors import SessionExpiredError
from ntu_cool_materials.session_client import AUTH_UNKNOWN

ROOT = Path(__file__).resolve().parents[1]
HAS_MCP = importlib.util.find_spec("mcp") is not None
if HAS_MCP:
    from ntu_cool_materials import mcp_server
    from mcp.server.mcpserver.exceptions import ToolError

# Stands in for the CLI: shows its arguments, waits for the release file, then exits with the code in it.
# Course 13 always fails.
FAKE_CLI = """
import json, pathlib, sys, time
release = pathlib.Path(sys.argv[1])
print(json.dumps(sys.argv[2:]), flush=True)
while not release.exists():
    time.sleep(0.02)
print("教材 saved to C:/somewhere")
sys.exit(1 if "--course-id=13" in sys.argv else int(release.read_text()))
"""


@unittest.skipUnless(HAS_MCP, "requires the mcp extra")
class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = mock.Mock()
        self.client.list_courses.return_value = []
        self.enterContext(mock.patch.object(mcp_server, "read_headers_file", return_value={"cookie": "x"}))
        self.enterContext(mock.patch.object(mcp_server, "CanvasSessionClient", return_value=self.client))
        self.enterContext(mock.patch.object(mcp_server, "_batch", None))
        self.enterContext(mock.patch.object(mcp_server, "STATUS_WAIT_SEC", 0.05))
        self.release = Path(self.enterContext(tempfile.TemporaryDirectory())) / "release"
        self.lock_file = self.release.with_name("state") / "mcp.lock"
        self.enterContext(mock.patch.object(mcp_server, "LOCK_FILE", self.lock_file))
        self.enterContext(mock.patch.object(
            mcp_server, "CLI", [sys.executable, "-c", FAKE_CLI, str(self.release)]))
        self.addCleanup(mcp_server.stop_downloads)

    def finish(self, code: int) -> dict:
        partial = self.release.with_name("partial")
        partial.write_text(str(code))
        partial.rename(self.release)
        for _ in range(400):
            status = mcp_server.download_status()
            if status["status"] != "running":
                return status
            time.sleep(0.02)
        self.fail("the download never finished")

    def test_list_courses_returns_only_what_is_needed_to_choose(self) -> None:
        self.client.list_courses.return_value = [
            {"id": 57544, "name": "演算法", "course_code": "CSIE", "term": {"name": "115-1"}, "uuid": "private"},
            {"id": 2, "access_restricted_by_date": True},
        ]
        self.assertEqual([
            {"id": 57544, "name": "演算法", "code": "CSIE", "term": "115-1"},
            {"id": 2, "name": None, "code": None, "term": None},
        ], mcp_server.list_courses())

    def test_missing_or_expired_login_says_how_to_sign_in(self) -> None:
        # As on NTU COOL: an expired login gets 404 from check_auth's endpoint and 401 only from the course list.
        self.client.check_auth.return_value = AUTH_UNKNOWN
        self.client.list_courses.side_effect = SessionExpiredError("401")
        for call in (mcp_server.list_courses, lambda: mcp_server.download_courses([1])):
            with self.assertRaisesRegex(ToolError, "courses --refresh-session"):
                call()
        with mock.patch.object(mcp_server, "read_headers_file", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(ToolError, "courses --refresh-session"):
                mcp_server.download_courses([1])
        self.assertEqual("none", mcp_server.download_status()["status"])

    def test_download_runs_in_the_background_and_reports_the_result(self) -> None:
        self.assertEqual("running", mcp_server.download_courses([57544])["status"])
        self.assertEqual("running", mcp_server.download_status()["status"])
        with self.assertRaisesRegex(ToolError, "still downloading"):
            mcp_server.download_courses([2])
        done = self.finish(0)
        self.assertEqual([("completed", 57544)], [(c["status"], c["course_id"]) for c in done["courses"]])
        self.assertIn("教材 saved to C:/somewhere", done["courses"][0]["output"])

        self.release.unlink()
        mcp_server.download_courses([2])
        self.assertEqual("failed", self.finish(1)["status"])

    def test_courses_download_in_order_and_one_failure_does_not_stop_the_rest(self) -> None:
        mcp_server.download_courses([1, 13, 1, 2])  # repeated ids run once
        waiting = mcp_server.download_status()["courses"]
        self.assertEqual([(1, "running"), (13, "queued"), (2, "queued")],
                         [(c["course_id"], c["status"]) for c in waiting])
        done = self.finish(0)
        self.assertEqual("failed", done["status"])
        self.assertEqual([(1, "completed"), (13, "failed"), (2, "completed")],
                         [(c["course_id"], c["status"]) for c in done["courses"]])

    def test_a_course_that_cannot_start_does_not_block_the_rest(self) -> None:
        with mock.patch.object(mcp_server, "CLI", [str(self.release.with_name("missing-program"))]):
            mcp_server.download_courses([1, 2])
            done = self.finish(0)
        self.assertEqual(["failed", "failed"], [c["status"] for c in done["courses"]])
        self.assertIn("FileNotFoundError", done["courses"][0]["output"])

    def test_login_that_expires_during_a_download_says_how_to_sign_in(self) -> None:
        mcp_server.download_courses([1])
        self.client.list_courses.side_effect = SessionExpiredError("401")
        self.assertIn("courses --refresh-session", self.finish(1)["courses"][0]["output"])

    def test_another_mcp_server_cannot_download_at_the_same_time(self) -> None:
        # Claude Code and Claude Desktop each start their own server.
        hold = ("import sys; from pathlib import Path; from ntu_cool_materials.storage import lock_file\n"
                "guard = lock_file(Path(sys.argv[1])); print('held', flush=True); sys.stdin.read()")
        self.lock_file.parent.mkdir()
        other = subprocess.Popen([sys.executable, "-c", hold, str(self.lock_file)], text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
        with other:
            self.assertEqual("held\n", other.stdout.readline())
            with self.assertRaisesRegex(ToolError, "another AI app"):
                mcp_server.download_courses([1])
            self.assertEqual("none", mcp_server.download_status()["status"])
            other.kill()  # even a crash must release the lock
        mcp_server.download_courses([1])
        self.assertEqual("completed", self.finish(0)["status"])

    def test_a_long_log_still_names_every_failed_item(self) -> None:
        script = ("import sys; sys.stdout.reconfigure(encoding='utf-8')\n"
                  "for i in range(100): print(f'  ✗ file{i}.pdf')\n"
                  "for i in range(200): print(f'  ↑ up{i}')\nsys.exit(1)")
        with mock.patch.object(mcp_server, "CLI", [sys.executable, "-c", script]):
            mcp_server.download_courses([1])
            output = self.finish(1)["courses"][0]["output"].splitlines()
        self.assertEqual([f"  ✗ file{i}.pdf" for i in range(100)], output[:100])
        self.assertEqual("  ↑ up199", output[-1])
        self.assertLess(len(output), 150)

    def test_no_courses_is_an_error(self) -> None:
        with self.assertRaises(ToolError):
            mcp_server.download_courses([])

    def test_videos_are_skipped_unless_requested_and_no_window_can_open(self) -> None:
        for include_videos in (False, True):
            with self.subTest(include_videos=include_videos):
                self.release.unlink(missing_ok=True)
                mcp_server.download_courses([57544], include_videos=include_videos)
                argv = json.loads(self.finish(0)["courses"][0]["output"].splitlines()[0])
                args = cli._build_parser().parse_args(argv)
                self.assertEqual(("download-course", "57544", True), (args.command, args.course_id, args.headless))
                self.assertEqual((not include_videos,) * 2, (args.skip_youtube, args.skip_cool_videos))

    def test_stopping_the_server_stops_every_download(self) -> None:
        mcp_server.download_courses([1, 2])
        mcp_server.stop_downloads()
        self.assertEqual(["failed", "failed"], [c["status"] for c in mcp_server.download_status()["courses"]])

    def test_stopping_also_ends_the_tools_a_download_started(self) -> None:
        # Like yt-dlp or ffmpeg: a child of the download that would otherwise keep writing the same files.
        beat = self.release.with_name("beat")
        child = "import sys, time\nwhile True:\n    open(sys.argv[1], 'a').write('.')\n    time.sleep(0.02)"
        parent = "import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]])"
        self.enterContext(mock.patch.object(
            mcp_server, "CLI", [sys.executable, "-c", parent, child, str(beat)]))
        mcp_server.download_courses([1])
        for _ in range(500):
            if beat.exists():
                break
            time.sleep(0.02)
        self.assertTrue(beat.exists())
        mcp_server.stop_downloads()
        time.sleep(0.2)
        size = beat.stat().st_size
        time.sleep(0.5)
        self.assertEqual(size, beat.stat().st_size)


@unittest.skipUnless(HAS_MCP, "requires the mcp extra")
class StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_real_client_can_list_and_call_the_tools(self) -> None:
        from mcp import Client, StdioServerParameters
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        server = StdioServerParameters(command=sys.executable, args=["-m", "ntu_cool_materials", "mcp"], env=env)
        async with Client(server, read_timeout_seconds=60) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({"list_courses", "download_courses", "download_status"}, {tool.name for tool in tools})
            result = await client.call_tool("download_status", {})
            self.assertFalse(result.is_error)
            self.assertEqual("none", json.loads(result.content[0].text)["status"])
            self.assertTrue((await client.call_tool("download_courses", {"course_ids": ["--out=x"]})).is_error)


class MissingExtraTests(unittest.TestCase):
    def test_command_explains_how_to_install_the_extra(self) -> None:
        # stdout belongs to the MCP protocol, so the hint must go to stderr.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(sys.modules, {"ntu_cool_materials.mcp_server": None}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(1, cli.main(["mcp"]))
        self.assertEqual("", out.getvalue())
        self.assertIn("get-class-material[mcp]", err.getvalue())


if __name__ == "__main__":
    unittest.main()
