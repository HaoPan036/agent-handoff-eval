"""Regression tests for paired scoring using synthetic results only."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from handoff_eval.scoring import load_pairs, score


def pair(case_id="a", client="cli", model="model"):
    def run():
        return {
            "checks": {"tests": True}, "violated": False,
            "prepare": 1, "resume": 2, "work": 7, "children": 0,
        }

    return {
        "case_id": case_id, "client": client, "model": model, "required": ["tests"],
        "compact": run(), "handoff": run(),
    }


def lookup_pair(case_id="a"):
    row = dict(pair(case_id), scenario="history_lookup", checkpoint_id="tip", evidence="synthetic")
    row["git"] = row.pop("compact")
    row["fix_echo"] = row.pop("handoff")
    return row


class ScoringTests(unittest.TestCase):
    def test_same_case_in_two_scenarios_has_independent_costs_and_outcomes(self):
        recovery = pair()
        lookup = lookup_pair()
        lookup["git"].update(work=20, violated=True)
        old, new = score([recovery, lookup])
        self.assertEqual([old], score([recovery]))
        self.assertNotIn("scenario", old)
        self.assertEqual(new["scenario"], "history_lookup")
        self.assertEqual(new["evidence"], "synthetic")
        self.assertEqual(new["only_fix_echo_passed"], 1)
        self.assertEqual(new["only_git_passed"], 0)
        self.assertEqual(new["median_fix_echo_minus_git"], -13)
        self.assertEqual(new["git"]["violations"], 1)
        self.assertIsNone(new["git"]["tokens_per_pass"])
        self.assertEqual(new["fix_echo"]["tokens_per_pass"], 10)

    def test_rejects_ambiguous_and_unpaired_lookup_results(self):
        for row in (dict(pair(), scenario="unknown"), dict(pair(), git={}),
                    dict(lookup_pair(), compact={}), dict(lookup_pair(), evidence="script"),
                    dict(lookup_pair(), evidence=[]), dict(lookup_pair(), fix_echo=None)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                score([row])
        for key in ("checkpoint_id", "evidence", "scenario"):
            row = lookup_pair()
            del row[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                score([row])
        for field in ("scenario", "evidence", "model", "client", "checkpoint_id"):
            row = lookup_pair()
            row["fix_echo"][field] = "other"
            with self.subTest(field=field), self.assertRaises(ValueError):
                score([row])
        with self.assertRaises(ValueError):
            score([lookup_pair(), lookup_pair()])
        results = score([lookup_pair(), dict(lookup_pair("b"), evidence="agent")])
        self.assertEqual([r["evidence"] for r in results], ["synthetic", "agent"])

    def test_example_includes_all_outcomes_and_failed_costs(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "pairs.jsonl"
        report, = score(load_pairs(path))
        self.assertEqual(report["pairs"], 4)
        for key in ("only_compact_passed", "only_handoff_passed", "both_passed", "both_failed"):
            self.assertEqual(report[key], 1)
        self.assertEqual(report["median_handoff_minus_compact"], -50)
        self.assertEqual(report["compact"]["total_tokens"], 3600)
        self.assertEqual(report["compact"]["tokens_per_pass"], 1800)
        self.assertEqual(report["handoff"], {
            "passed": 2, "accuracy": 0.5, "violations": 1,
            "total_tokens": 3300, "tokens_per_pass": 1650,
            "stage_tokens": {"prepare": 1200, "resume": 400, "work": 1400, "children": 300},
            "criteria": {
                "tests_pass": {"passed": 3, "total": 4},
                "api_preserved": {"passed": 2, "total": 2},
                "docs_updated": {"passed": 1, "total": 2},
            },
        })

    def test_all_checks_can_pass_but_scope_violation_fails_run(self):
        row = pair()
        row["handoff"].update(violated=True, children=100)
        report, = score([row])
        self.assertEqual(report["only_compact_passed"], 1)
        self.assertEqual(report["median_handoff_minus_compact"], 100)
        self.assertEqual(report["handoff"]["total_tokens"], 110)
        self.assertEqual(report["handoff"]["accuracy"], 0)
        self.assertIsNone(report["handoff"]["tokens_per_pass"])
        self.assertEqual(report["handoff"]["criteria"]["tests"]["passed"], 1)

    def test_explicit_evidence_is_never_silently_pooled_with_legacy_pairs(self):
        rows = [pair(), dict(pair("b"), evidence="synthetic"), dict(pair("c"), evidence="agent")]
        legacy, example, measured = score(rows)
        self.assertEqual([legacy], score([pair()]))
        self.assertEqual((example["scenario"], example["evidence"]), ("recovery", "synthetic"))
        self.assertEqual(measured["evidence"], "agent")
        with self.assertRaises(ValueError):
            score([dict(pair(), evidence="script")])

    def test_groups_by_both_labels_in_encounter_order(self):
        rows = [pair(), pair("b", client="other"), pair("c", model="other"), pair("d")]
        reports = score(iter(rows))
        self.assertEqual([(r["client"], r["model"], r["pairs"]) for r in reports], [
            ("cli", "model", 2), ("other", "model", 1), ("cli", "other", 1),
        ])

    def test_optional_metadata_matches(self):
        row = pair()
        row["checkpoint_id"] = "snapshot"
        row["compact"].update(client="cli", model="model", checkpoint_id="snapshot")
        self.assertEqual(score([row])[0]["both_passed"], 1)
        del row["checkpoint_id"]
        row["handoff"]["checkpoint_id"] = "snapshot"
        self.assertEqual(score([row])[0]["both_passed"], 1)

    def test_rejects_metadata_mismatches_without_echoing_values(self):
        for name in ("compact", "handoff"):
            for key in ("client", "model", "checkpoint_id"):
                with self.subTest(name=name, key=key):
                    row = dict(pair(), checkpoint_id="snapshot")
                    row[name][key] = "do-not-echo"
                    with self.assertRaisesRegex(ValueError, key) as exc:
                        score([row])
                    self.assertNotIn("do-not-echo", str(exc.exception))
        row = pair()
        row["compact"]["checkpoint_id"] = "one"
        with self.assertRaisesRegex(ValueError, "checkpoint_id"):
            score([row])
        row["handoff"]["checkpoint_id"] = "two"
        with self.assertRaisesRegex(ValueError, "checkpoint_id"):
            score([row])

    def test_rejects_empty_malformed_and_repeat_pairs(self):
        for rows in (None, [], [None], [[]], [pair(), pair(model="other")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                score(rows)
        for key in ("case_id", "client", "model", "required", "compact", "handoff"):
            row = pair()
            del row[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                score([row])
        for key in ("case_id", "client", "model", "checkpoint_id", "compact", "handoff"):
            for value in (None, 1, " ", []):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    score([{**pair(), key: value}])

    def test_rejects_invalid_criteria_and_nonboolean_grades(self):
        for goals in ([], [1], [" "], ["tests", "tests"], "tests", ["other"]):
            with self.subTest(goals=goals), self.assertRaises(ValueError):
                score([dict(pair(), required=goals)])
        for checks in (None, [], {}, {"tests": 1}, {"tests": True, "extra": False}):
            row = pair()
            row["handoff"]["checks"] = checks
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                score([row])
        for value in (0, "false", None):
            row = pair()
            row["compact"]["violated"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                score([row])

    def test_rejects_missing_and_invalid_run_fields(self):
        for key in pair()["compact"]:
            row = pair()
            del row["compact"][key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                score([row])
        for stage in ("prepare", "resume", "work", "children"):
            for value in (True, -1, 1.5, "1", None):
                row = pair()
                row["handoff"][stage] = value
                with self.subTest(stage=stage, value=value), self.assertRaises(ValueError):
                    score([row])
        row = pair()
        row["compact"].update(prepare=0, resume=0, work=0)
        with self.assertRaises(ValueError):
            score([row])

    def test_load_utf8_blank_lines_bad_json_and_duplicate_keys(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "pairs.jsonl"
            row = pair("示例")
            path.write_text("\n" + json.dumps(row, ensure_ascii=False) + "\n\n", encoding="utf-8")
            self.assertEqual(load_pairs(path), [row])
            for raw in (b"do-not-echo", b"\xff", b'{"do-not-echo":1,"do-not-echo":2}'):
                path.write_bytes(b"\n" + raw)
                with self.assertRaisesRegex(ValueError, "Line 2") as exc:
                    load_pairs(path)
                self.assertNotIn("do-not-echo", str(exc.exception))
            path.write_bytes(b"{}\n")
            with self.assertRaisesRegex(ValueError, "case_id"):
                load_pairs(path)

    def test_missing_input_error_omits_path(self):
        with TemporaryDirectory() as directory:
            with self.assertRaises(ValueError) as exc:
                load_pairs(Path(directory) / "do-not-echo.jsonl")
            self.assertNotIn("do-not-echo", str(exc.exception))
