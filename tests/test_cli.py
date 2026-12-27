"""Offline CLI, data separation and paired-answer contract."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from handoff_eval.common import utc_stamp, usage
from handoff_eval.planning import select

ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "examples" / "history"
RUBRIC = ROOT / "examples" / "probes" / "rubric.jsonl"
ANSWERS = RUBRIC.with_name("answers.jsonl")


class Commands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def call(self, *args, rc=0):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "run.py"), *args, "--json"],
            env={**os.environ, "CODEX_HOME": str(self.temp / "unused"),
                 "CLAUDE_CONFIG_DIR": str(self.temp / "unused")},
            text=True, capture_output=True, cwd=self.temp, check=False,
        )
        self.assertEqual(result.returncode, rc, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if rc:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def test_local_demo_isolated_from_user_history(self):
        result = self.call("scan", "--history", HISTORY, "--pairs", "10")
        self.assertEqual(result["kind"], "observational")
        self.assertEqual(result["codex"]["continuation_only"]["3"]["projected_window_tokens"], 16200)
        self.assertEqual(result["claude"]["after_handoff"]["n"], 1)
        self.assertNotIn("demo-thread", json.dumps(result))
        self.call("scan", "--history", self.temp / "missing", rc=2)

    def test_no_candidates_means_unknown_cost(self):
        r = self.call("scan", "--history", HISTORY, "--before", "2025-01-01T00:00:00Z")
        self.assertIsNone(r["codex"]["continuation_only"]["1"]["combined_mean_tokens"])
        self.assertEqual(r["claude"]["after_compact"]["n"], 0)
        self.call("scan", "--history", HISTORY, "--before", "2026-01-01", rc=2)

    def test_private_index_is_explicit_and_separate_from_blank_scores(self):
        folder = self.temp / "run"
        args = ["plan", "--history", HISTORY, "--start-only", "--target-model", "pinned",
                "--require", "api", "--private-dir", folder]
        report = self.call(*args)
        index, pairs = ([json.loads(line) for line in (folder / file).read_text().splitlines()]
                        for file in ("anchors.jsonl", "pairs.jsonl"))
        self.assertEqual(len(index), 2)
        self.assertEqual({r["type"] for r in index}, {"start_of_turn"})
        self.assertEqual({r["case_id"] for r in index}, {r["case_id"] for r in pairs})
        self.assertTrue(all(r["model"] == "pinned" and r["required"] == ["api"] for r in pairs))
        for entry in index:
            for field in ("session_id", "anchor_id", "boundary_id"):
                self.assertTrue(entry[field])
                self.assertNotIn(entry[field], json.dumps([report, pairs]))
        if os.name == "posix":
            self.assertEqual(folder.stat().st_mode & 0o077, 0)
            self.assertEqual((folder / "anchors.jsonl").stat().st_mode & 0o077, 0)
        self.call(*args, rc=2)
        self.call("score", folder / "pairs.jsonl", rc=2)

    def test_history_filter_and_private_destination_guards(self):
        report = self.call("plan", "--history", HISTORY, "--client", "claude", "--model", "unknown")
        self.assertEqual(report["claude"]["selected"], [])
        self.assertNotIn("codex", report)
        (self.temp / ".git").mkdir()
        self.call("plan", "--history", HISTORY, "--private-dir", self.temp / "inside", rc=2)
        self.assertFalse((self.temp / "inside").exists())

    def test_prefer_known_cut_and_do_not_sample_session_twice(self):
        start = dict(client="codex", session_id="s", anchor_id="t", boundary_id="c",
                     timestamp="2026-01-01", prior_in_turn=0)
        other = dict(start, timestamp="2026-02-01", prior_in_turn=8)
        missing = dict(start, anchor_id=None, session_id="s2")
        self.assertEqual(select([other, missing, start], 3), [start])
        self.assertEqual(select([other, missing], 3, start_only=True), [])

    def test_exact_grade_and_complete_coverage(self):
        r = self.call("grade", RUBRIC, ANSWERS)[0]
        self.assertEqual(r["only_compact_passed"], 1)
        self.assertEqual(r["only_handoff_passed"], 1)
        self.assertEqual(r["compact"]["tokens_per_pass"], 480)
        self.assertEqual(r["handoff"]["tokens_per_pass"], 730)
        truncated = self.temp / "partial"
        truncated.write_text(ANSWERS.read_text().splitlines()[0])
        self.call("grade", RUBRIC, truncated, rc=2)

    def test_grade_matches_case_and_checkpoint_within_each_scenario(self):
        rubric, answers = self.temp / "key", self.temp / "answers"
        # Use the same case and checkpoint IDs as a recovery probe.
        ref = dict(json.loads(RUBRIC.read_text().splitlines()[0]), scenario="history_lookup",
                   expected={"new_report": False, "feedback_source": ""})
        row = json.loads(ANSWERS.read_text().splitlines()[0])
        row.update(scenario="history_lookup", evidence="synthetic",
                   git=row.pop("compact"), fix_echo=row.pop("handoff"))
        row["git"]["answers"] = {"new_report": True, "feedback_source": "weekly"}
        row["fix_echo"]["answers"] = {"new_report": False, "feedback_source": ""}
        rubric.write_text(RUBRIC.read_text() + "\n" + json.dumps(ref))
        answers.write_text(json.dumps(row) + "\n" + ANSWERS.read_text())
        lookup, recovery = self.call("grade", rubric, answers)
        self.assertEqual(lookup["only_fix_echo_passed"], 1)
        self.assertEqual(lookup["git"]["criteria"]["new_report"]["passed"], 0)
        self.assertEqual(recovery["pairs"], 2)
        self.assertNotIn("weekly", json.dumps(lookup))
        rubric.write_text(json.dumps({k: v for k, v in ref.items() if k != "scenario"}))
        answers.write_text(json.dumps(row))
        self.call("grade", rubric, answers, rc=2)

    def test_integer_zero_does_not_equal_false_and_missing_fails(self):
        path = self.temp / "in"
        rows = [json.loads(line) for line in ANSWERS.read_text().splitlines()]
        rows[0]["handoff"]["answers"]["csv_allowed"] = 0
        del rows[1]["compact"]["answers"]["project"]
        path.write_text("\n".join(map(json.dumps, rows)))
        self.assertEqual(self.call("grade", RUBRIC, path)[0]["both_failed"], 2)
        rows[0]["checkpoint_id"] = "different"
        path.write_text("\n".join(map(json.dumps, rows)))
        self.call("grade", RUBRIC, path, rc=2)

    def test_reject_bad_pair_file_without_echoing_content(self):
        path = self.temp / "private"
        path.write_text('{"sensitive text":')
        self.assertNotIn("sensitive", self.call("score", path, rc=2))

    def test_score_text_labels_scenario_evidence_and_strategies(self):
        path = self.temp / "lookup"
        arm = dict(prepare=0, resume=0, work=50, children=0, violated=False, checks={"found": True})
        path.write_text(json.dumps(dict(scenario="history_lookup", evidence="synthetic",
                                        client="cli", model="demo", case_id="c", checkpoint_id="tip",
                                        required=["found"], git=arm, fix_echo=dict(arm, violated=True))))
        result = subprocess.run([sys.executable, "-B", str(ROOT / "run.py"), "score", path],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("history_lookup / synthetic", result.stdout)
        self.assertIn("Only git passed: 1   Only fix_echo passed: 0", result.stdout)
        self.assertNotIn("handoff", result.stdout)

    def test_timestamp_and_usage(self):
        self.assertEqual(utc_stamp("2026-01-02T01:00:00.5+08:00"), "2026-01-01T17:00:00.500000Z")
        self.assertEqual(utc_stamp("2026-01-01T00:00:00.12345678Z"), "2026-01-01T00:00:00.123456Z")
        self.assertEqual(usage(dict(input_tokens=10, output_tokens=5, cached_input_tokens=6,
                                    reasoning_output_tokens=2))["total"], 15)
        with self.assertRaises(ValueError):
            usage(dict(input_tokens=0, output_tokens=True))
