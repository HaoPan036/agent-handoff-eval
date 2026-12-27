"""Public history lookup example, using only temporary Git repositories."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from handoff_eval.probes import grade
from handoff_eval.scoring import read_rows


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "history_lookup"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], encoding="utf-8",
                                   env=dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1",
                                            GIT_CONFIG_GLOBAL=os.devnull)).strip()


class HistoryLookupTests(unittest.TestCase):
    def test_script_checks_frozen_answers_with_git_alone(self):
        output = subprocess.check_output([sys.executable, "-B", EXAMPLE / "check.py"], text=True)
        report = json.loads(output)
        self.assertEqual(report["kind"], "scripted_lookup")
        self.assertNotIn("tokens", output)
        self.assertNotIn("fix_echo", output)
        refs = list(read_rows(EXAMPLE / "rubric.jsonl"))
        self.assertEqual(len(report["cases"]), len(refs))
        for case, ref in zip(report["cases"], refs):
            self.assertEqual(case["case_id"], ref["case_id"])
            self.assertEqual(case["checkpoint_id"], ref["checkpoint_id"])
            self.assertEqual(case["git"]["fix_commit"], ref["expected"]["fix_commit"])
            self.assertEqual(case["git"]["feedback_source"], ref["expected"]["feedback_source"])
        self.assertEqual([bool(c["git"]["feedback_source"]) for c in report["cases"]],
                         [True, True, False])

    def test_artificial_answers_cover_stale_fix_missed_letter_false_alarm_and_scope(self):
        result, = grade(EXAMPLE / "rubric.jsonl", EXAMPLE / "answers.jsonl")
        self.assertEqual(result["evidence"], "synthetic")
        self.assertEqual(result["pairs"], 3)
        self.assertEqual(result["git"]["criteria"]["fix_commit"]["passed"], 2)
        self.assertEqual(result["git"]["violations"], 1)
        self.assertEqual(result["fix_echo"]["criteria"]["new_report"]["passed"], 1)
        self.assertEqual(result["fix_echo"]["criteria"]["feedback_source"]["passed"], 1)
        self.assertEqual(result["only_git_passed"], 1)
        self.assertEqual(result["only_fix_echo_passed"], 1)
        self.assertEqual(result["both_failed"], 1)
        self.assertEqual(result["git"]["tokens_per_pass"], 540)
        self.assertEqual(result["fix_echo"]["tokens_per_pass"], 540)

    def test_prepare_identical_independent_checkouts_and_unmeasured_answers(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "lookup"
            cmd = [sys.executable, "-B", EXAMPLE / "prepare.py", output]
            subprocess.run(cmd, check=True)
            self.assertIn("new_report", (output / "question.txt").read_text(encoding="utf-8"))
            rows = list(read_rows(output / "answers.jsonl"))
            self.assertEqual(len(rows), 3)
            with self.assertRaises(ValueError):
                grade(EXAMPLE / "rubric.jsonl", output / "answers.jsonl")
            for row in rows:
                self.assertEqual(row["scenario"], "history_lookup")
                self.assertEqual(row["evidence"], "agent")
                self.assertIsNone(row["model"])
                work = output / row["case_id"]
                for arm in ("git", "fix_echo"):
                    repo = work / arm
                    self.assertEqual(git(repo, "rev-parse", "HEAD"), row["checkpoint_id"])
                    self.assertEqual(git(repo, "status", "--porcelain"), "")
                    self.assertEqual(git(repo, "ls-files").splitlines(), ["CHANGELOG.md", "reminders.py"])
                    self.assertIsNone(row[arm]["work"])
                    self.assertIsNone(row[arm]["violated"])
                    self.assertEqual(row[arm]["answers"], {})
                text = git(work / "git", "show", "HEAD:CHANGELOG.md")
                self.assertNotIn("event B", text)
                reviews = [line for line in text.splitlines() if line.startswith("Weekly review")]
                self.assertEqual(len(reviews), 15)
                self.assertEqual(len(set(reviews)), 1 if row["case_id"] == "case-1" else 15)
                (work / "git" / "CHANGELOG.md").write_bytes(b"modified")
                self.assertEqual(git(work / "fix_echo", "status", "--porcelain"), "")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            self.assertEqual((work / "git" / "CHANGELOG.md").read_bytes(), b"modified")
