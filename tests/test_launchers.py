"""The installed commands must start without a pip-generated exe, which Windows Application Control blocks."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = ("get-class-material", "ntu-cool-gcm", "ntu-cool-materials",
            "ntu-cool-session", "ntu-cool-video", "youtube-cookies")


class LauncherTests(unittest.TestCase):
    def test_pyproject_installs_both_launchers_and_no_exe(self) -> None:
        config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertNotIn("scripts", config["project"])  # pip turns these into unsigned exes
        expected = {f"bin/{name}{ext}" for name in COMMANDS for ext in ("", ".cmd")}
        self.assertEqual(expected, set(config["tool"]["setuptools"]["script-files"]))
        self.assertEqual(expected, {f"bin/{path.name}" for path in (ROOT / "bin").iterdir()})

    def test_cmd_launchers_are_identical(self) -> None:
        self.assertEqual(1, len({(ROOT / "bin" / f"{name}.cmd").read_bytes() for name in COMMANDS}))

    def test_python_launchers_start(self) -> None:
        for name in COMMANDS:
            with self.subTest(name):
                result = subprocess.run([sys.executable, str(ROOT / "bin" / name), "--help"],
                                        env=_env(), capture_output=True, timeout=60)
                self.assertEqual(0, result.returncode, result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_cmd_finds_python_and_passes_arguments_and_exit_code(self) -> None:
        script = "import sys\nprint(ascii(sys.argv[1:]))\nsys.exit(3)\n"
        with tempfile.TemporaryDirectory() as tmp:
            # No python.exe nearby (as with `pip install --user`): the shebang pip wrote names the interpreter.
            scripts = Path(tmp) / "a b" / "Scripts"
            scripts.mkdir(parents=True)
            shutil.copy(ROOT / "bin" / "get-class-material.cmd", scripts)
            (scripts / "get-class-material").write_text(f"#!{sys.executable}\n{script}", encoding="utf-8", newline="\n")
            env = _env()
            env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
            result = subprocess.run([str(scripts / "get-class-material.cmd"), "--out", "我的 課程"],
                                    env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((3, ascii(["--out", "我的 課程"])), (result.returncode, result.stdout.strip()), result.stderr)


def _env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"}


if __name__ == "__main__":
    unittest.main()
