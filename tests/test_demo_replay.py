"""Keep the published offline plan recoverable on both clients."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from handoff_eval import replay_claude, replay_codex


ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "examples/history"


class DemoReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.plan = Path(temp.name) / "plan"
        subprocess.run([sys.executable, "-B", "run.py", "plan", "--history", "examples/history",
                        "--start-only", "--private-dir", str(cls.plan)],
                       check=True, cwd=ROOT, capture_output=True)
        cls.index = cls.plan / "anchors.jsonl"
        cls.anchors = [json.loads(line) for line in cls.index.read_text().splitlines()]

    def replay(self, *options, rc=0, history=HISTORY):
        result = subprocess.run([sys.executable, "-B", "run.py", "replay", self.index,
                                 "--history", history, *options],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stderr)
        output = result.stdout + result.stderr
        for anchor in self.anchors:
            for key in ("session_id", "anchor_id", "boundary_id"):
                self.assertNotIn(anchor[key], output)
        for secret in ("Review it now.", "Write the review now.", "demo-project", str(self.index)):
            self.assertNotIn(secret, output)
        if rc:
            self.assertFalse(result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        return result.stdout

    def test_plan_recovers_both_demo_prompts(self):
        self.assertCountEqual([a["client"] for a in self.anchors], ["codex", "claude"])
        for client, adapter in (("codex", replay_codex), ("claude", replay_claude)):
            with self.subTest(client=client):
                results = adapter.recover(HISTORY / client, self.anchors)
                self.assertEqual(len(results), 1)
                case = next(iter(results.values()))
                for flag in ("anchor_found", "boundary_found", "ordered", "next_user_found"):
                    self.assertTrue(case[flag], flag)
                self.assertTrue(case["_history"])
                self.assertTrue(case["_prompt"])

    def test_replay_cli_text_and_json(self):
        text = self.replay()
        self.assertIn("Offline replay   2/2 verified", text)
        self.assertIn("0 new tokens", text)
        self.assertIn("missing_compact_usage", text)
        report = json.loads(self.replay("--json"))
        self.assertEqual(report["kind"], "replay")
        self.assertEqual(report["summary"]["verified"], 2)
        self.assertEqual(report["summary"]["new_tokens"], 0)
        self.assertEqual(report["summary"]["compact_usage"], {"n": 1, "total": 1550})
        for case in report["cases"]:
            self.assertIn(case["case_id"], text)
            self.assertIn(case["status"], text)
            self.assertFalse(any(key.startswith("_") for key in case))

    def test_explicit_history_never_falls_back_to_home(self):
        report = json.loads(self.replay("--json", history=self.plan / "missing"))
        self.assertEqual(report["summary"]["verified"], 0)
        self.assertTrue(all(case["status"] == "unverified" for case in report["cases"]))

    def test_snapshots_require_trust_and_a_new_directory(self):
        dest = self.plan.parent / "snapshots"
        error = self.replay("--snapshots", dest, "--json", rc=2)
        self.assertIn("trusted root", error)
        self.assertFalse(dest.exists())
        args = ("--trusted-root", self.plan.parent, "--snapshots", dest)
        report = json.loads(self.replay(*args, "--json"))
        self.assertEqual(report["summary"]["snapshots_exported"], 0)
        self.assertTrue(dest.is_dir())
        self.assertIn("new snapshots directory", self.replay(*args, rc=2))
