"""Startup must be able to offer a repair even when the downloader cannot import."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ntu_cool_materials import i18n


class StartupTests(unittest.TestCase):
    def test_launcher_can_upgrade_without_importing_cli_or_site_packages(self):
        root = Path(__file__).resolve().parents[1]
        script = """
import sys, runpy
sys.path.insert(0, sys.argv[1])
from ntu_cool_materials import update_check
update_check.check_for_update = lambda *a, **kw: '9.0'
update_check.offer_self_update = lambda version, argv: 7 if argv == ['pick', '--refresh-session'] else 8
sys.modules['ntu_cool_materials.cli'] = None
sys.argv = [sys.argv[2], '--refresh-session']
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = subprocess.run([sys.executable, "-S", "-c", script, str(root / "src"),
                                 str(root / "bin/get-class-material")], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 7, result.stderr)

    def _run(self, versions, outcome, accepted=None):
        from ntu_cool_materials import startup
        self.addCleanup(i18n.set_lang, i18n.get_lang())
        args = ["--base-url", "https://canvas.example", "pick", "--out", "my files", "--lang=en"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(startup, "secrets_dir", return_value=Path(tmp)), \
                patch.object(startup, "__version__", "1.0"), \
                patch("ntu_cool_materials.update_check._fetch_latest_version", side_effect=versions) as fetch, \
                patch("ntu_cool_materials.update_check.offer_self_update", return_value=accepted) as offer, \
                patch("ntu_cool_materials.cli.main", side_effect=[outcome]) as run:
            (Path(tmp) / "update_check.json").write_text(json.dumps({"last_check": time.time(), "latest": "1.0"}))
            code = startup.main(args)
            for call in offer.call_args_list:
                self.assertEqual(call.args[1], args)
            return code, fetch.call_count, [call.args[0] for call in offer.call_args_list], run.call_count

    def test_new_release_beats_fresh_cache_and_bypasses_broken_setup(self):
        self.assertEqual(self._run(["2.0"], 1, accepted=4), (4, 1, ["2.0"], 0))

    def test_failure_rechecks_and_can_recover(self):
        self.assertEqual(self._run(["1.0", "2.0"], 1, accepted=0), (0, 2, ["2.0"], 1))
        self.assertEqual(self._run([OSError(), "2.0"], ImportError(), accepted=0), (0, 2, ["2.0"], 1))

    def test_no_duplicate_prompt_or_masked_error(self):
        self.assertEqual(self._run(["2.0", "2.0"], 1), (1, 2, ["2.0"], 1))
        with self.assertRaisesRegex(RuntimeError, "broken"):
            self._run(["1.0", "1.0"], RuntimeError("broken"))

    def test_offline_success_needs_no_second_check(self):
        self.assertEqual(self._run([OSError()], 0), (0, 1, [], 1))
