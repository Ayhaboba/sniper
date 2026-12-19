import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import urllib.error
import urllib.request

from sniper.panel import Panel

ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, "-m", "sniper", *args],
                                capture_output=True, text=True, cwd=ROOT, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_help_and_bad_settings(self):
        self.assertIn("--min-flow", self.cli("--help").stdout)
        self.cli("live", "--mint", "wrong", code=2)
        self.cli("demo", "--size", "0.0000000005", code=2)
        self.cli("replay", code=2)

    def test_round_trip_preserves_config_with_overrides(self):
        with TemporaryDirectory() as tmp:
            self.cli("demo", "--balance", "2.5", "--latency-ms", "350", "--out", tmp)
            first = next(Path(tmp).glob("*demo*"))
            path = first / "events.jsonl"
            self.cli("replay", path, "--out", tmp)
            second = next(Path(tmp).glob("*replay*"))
            self.assertEqual((first/"actions.jsonl").read_bytes(), (second/"actions.jsonl").read_bytes())
            self.assertEqual(path.read_bytes(), (second/"events.jsonl").read_bytes())
            self.cli("replay", path, "--out", tmp+"/third", "--buyers", "100", "--no-tape")
            third = next(Path(tmp, "third").iterdir())
            s = json.loads((third/"summary.json").read_text())
            self.assertEqual(s["config"]["balance"], 2_500_000_000)
            self.assertFalse((third/"events.jsonl").exists())
            self.assertFalse(s["closed"])

    def test_truncated_tape_rejected(self):
        with TemporaryDirectory() as tmp:
            self.cli("demo", "--out", tmp)
            path = next(Path(tmp).glob("*demo*/events.jsonl"))
            path.write_text("".join(path.read_text().splitlines(True)[:-1]))
            self.cli("replay", path, "--out", tmp, code=2)
            state = json.loads(next(Path(tmp).glob("*replay*/summary.json")).read_text())
            self.assertEqual(state["status"], "error")

    def test_read_only_api(self):
        panel = Panel(0)
        panel.update({"cash": 100, "status": "finished"})
        panel.start()
        try:
            self.assertTrue(panel.url.startswith("http://127.0.0.1:"))
            with urllib.request.urlopen(panel.url + "api/state", timeout=2) as r:
                self.assertEqual(json.load(r)["cash"], 100)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(panel.url + "runs/", timeout=2)
            self.assertEqual(error.exception.code, 404)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(panel.url + "api/state", data=b"{}", timeout=2)
            self.assertEqual(error.exception.code, 501)
        finally:
            panel.close()
