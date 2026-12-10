"""The installed commands must start without a pip-generated exe, which Windows Application Control blocks."""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _setup_options(windows_wheel: str) -> dict:
    """The arguments setup.py passes to setuptools, which need not be installed here."""
    setuptools = mock.Mock()
    env = {"GCM_WINDOWS_WHEEL": windows_wheel}
    with mock.patch.dict(sys.modules, setuptools=setuptools), mock.patch.dict(os.environ, env):
        commands = runpy.run_path(str(ROOT / "setup.py"))["COMMANDS"]
    return {**setuptools.setup.call_args.kwargs, "commands": commands}


COMMANDS = _setup_options("win_amd64")["commands"]


class LauncherTests(unittest.TestCase):
    def test_windows_gets_cmd_files_and_no_exe(self) -> None:
        options = _setup_options("win_amd64")
        self.assertNotIn("entry_points", options)  # pip turns these into unsigned exes
        self.assertEqual({f"bin/{path.name}" for path in (ROOT / "bin").iterdir()}, set(options["scripts"]))
        self.assertEqual("win_amd64", options["options"]["bdist_wheel"]["plat_name"])

    @unittest.skipIf(os.name == "nt", "POSIX launchers")
    def test_posix_gets_entry_points(self) -> None:
        # pip's own launchers also work when the interpreter path contains a space.
        options = _setup_options("")
        self.assertNotIn("scripts", options)
        self.assertEqual(len(COMMANDS), len(options["entry_points"]["console_scripts"]))

    def test_windows_scripts_run_the_same_functions_as_the_entry_points(self) -> None:
        for name, target in COMMANDS.items():
            module, function = target.split(":")
            lines = (ROOT / "bin" / name).read_text(encoding="utf-8").splitlines()
            self.assertIn(f"from {module} import {function}", lines)
            self.assertIn(f"sys.exit({function}())", lines)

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
