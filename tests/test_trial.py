"""Exercise the trial protocol with synthetic text and a mocked Codex client."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, call, patch

from handoff_eval.live_codex import TrialError
from handoff_eval.trial import trial


def fixture(case="a"):
    return dict(case_id=case, history=[
        {"role": "user", "text": "history-marker-" + case},
        {"role": "assistant", "text": "Understood."},
    ], question="question-marker-" + case,
                fields={"limit": "integer", "allowed": "boolean", "name": "string"})


def reference(case="a"):
    return dict(case_id=case, expected={"limit": 1, "allowed": False, "name": "rubric-only-" + case})


def charge(total, text=""):
    return dict(input=total - 1, cache_read=0, non_read_input=total - 1, output=1, total=total), text


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TrialTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.fixtures = root / "reviewed.jsonl"
        self.rubric = root / "answers.jsonl"
        self.out = root / "run"
        self.cases("a")
        patcher = patch("handoff_eval.trial.Codex", autospec=True)
        self.codex = patcher.start()
        self.addCleanup(patcher.stop)

    def cases(self, *names):
        write_rows(self.fixtures, map(fixture, names))
        write_rows(self.rubric, map(reference, names))

    def sessions(self, *scripts):
        clients = []
        for i, script in enumerate(scripts):
            client = MagicMock()
            client.__enter__.return_value = client
            client.start.side_effect = [f"history-{i}", f"fresh-{i}"]
            client.run.side_effect = script
            clients.append(client)
        self.codex.side_effect = clients
        return clients

    def run_trial(self, **options):
        defaults = dict(executable="mock-codex", model="demo-model", output=self.out,
                        max_tokens=1000, max_cases=2, live=True)
        return trial(self.fixtures, self.rubric, **{**defaults, **options})

    def test_dry_run_validates_without_opening_a_client_or_writing(self):
        report = self.run_trial(live=False)
        self.assertEqual(report["status"], "dry_run")
        self.assertEqual(report["completed_pairs"], 0)
        self.assertNotIn("results", report)
        self.assertNotIn("rubric-only", json.dumps(report))
        self.assertFalse(self.out.exists())
        self.codex.assert_not_called()

    def test_reject_transcripts_plan_files_and_injected_message_fields_before_contact(self):
        bad = [
            {"type": "session_meta", "payload": {"id": "synthetic"}},
            {"type": "user", "message": {"content": "raw log"}},
            {"case_id": "a", "anchor_id": "anchor", "boundary_id": "boundary"},
            dict(fixture(), session_id="private-id"),
            dict(fixture(), history=[{"role": "system", "text": "unreviewed"}]),
            dict(fixture(), history=[{"role": "user", "text": "message", "tool_result": "x"}]),
            dict(fixture(), question="x" * 25000),
        ]
        for row in bad:
            write_rows(self.fixtures, [row])
            with self.subTest(keys=list(row)), self.assertRaises(ValueError):
                self.run_trial()
        self.codex.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_reject_wrong_rubric_types_missing_cases_and_duplicate_ids(self):
        wrong = reference()
        wrong["expected"]["limit"] = True
        for rows in ([wrong], [], [reference("other")], [reference(), reference()]):
            write_rows(self.rubric, rows)
            with self.subTest(count=len(rows)), self.assertRaises(ValueError):
                self.run_trial()
        self.cases("a", "a")
        with self.assertRaises(ValueError):
            self.run_trial()
        self.cases("a", "b")
        with self.assertRaises(ValueError):
            self.run_trial(max_cases=1)
        self.codex.assert_not_called()

    def test_same_history_fresh_handoff_hidden_answers_and_alternating_order(self):
        self.cases("a", "b")
        a, b = (json.dumps(reference(case)["expected"]) for case in ("a", "b"))
        sessions = self.sessions(
            [charge(10), charge(11, a)],
            [charge(12, "note-marker-a"), charge(13, a)],
            [charge(14, "note-marker-b"), charge(15, b)],
            [charge(16), charge(17, b)],
        )
        report = self.run_trial()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["completed_pairs"], 2)
        self.assertEqual(report["results"][0]["both_passed"], 2)
        self.assertEqual(self.codex.call_args_list, [call("mock-codex", "demo-model")] * 4)
        for i, client in enumerate(sessions):
            case = "a" if i < 2 else "b"
            data = fixture(case)
            prepare, resume = (c.args for c in client.run.call_args_list)
            self.assertEqual(client.start.call_args_list[0], call(data["history"]))
            self.assertEqual(prepare[0], f"history-{i}")
            self.assertIsNone(prepare[2])
            self.assertNotIn("question-marker", str(prepare))
            self.assertNotIn("rubric-only", str(client.mock_calls))
            self.assertEqual(resume[2]["properties"], {k: {"type": v} for k, v in data["fields"].items()})
            if i in (0, 3):
                self.assertEqual(client.start.call_count, 1)
                self.assertIsNone(prepare[1])
                self.assertEqual(resume[:2], (f"history-{i}", data["question"]))
            else:
                self.assertEqual(client.start.call_args_list, [call(data["history"]), call([])])
                self.assertTrue(prepare[1])
                self.assertEqual(resume[0], f"fresh-{i}")
                self.assertIn("note-marker-" + case, resume[1])
                self.assertIn(data["question"], resume[1])
                self.assertNotIn("history-marker", resume[1])
        events = read_rows(self.out / "events.jsonl")
        self.assertTrue(all(e["time"].endswith("Z") for e in events))
        self.assertEqual(events[-1]["measured_tokens"], 108)
        self.assertEqual(events[0]["status"], "started")
        self.assertEqual(events[-1]["status"], "complete")
        self.assertEqual([e["event"] for e in events[1:-1]], ["requested", "measured"] * 8)
        for requested, measured in zip(events[1:-1:2], events[2:-1:2]):
            for field in ("case_id", "arm", "stage"):
                self.assertEqual(requested[field], measured[field])
        self.assertEqual([e["usage"]["total"] for e in events[2:-1:2]], list(range(10, 18)))
        self.assertEqual(report["measured_tokens"], sum(range(10, 18)))
        self.assertEqual(report["results"][0]["compact"]["total_tokens"], 10 + 11 + 16 + 17)
        self.assertEqual(report["results"][0]["handoff"]["total_tokens"], 12 + 13 + 14 + 15)
        self.assertEqual(json.loads((self.out / "report.json").read_text()), report)
        for path in self.out.iterdir():
            for marker in ("history-marker", "question-marker", "rubric-only", "note-marker"):
                self.assertNotIn(marker, path.read_text())

    def test_wrong_answer_type_fails_even_when_python_values_compare_equal(self):
        correct = reference()["expected"]
        wrong = dict(correct, limit=True, allowed=0)
        self.sessions([charge(10), charge(11, json.dumps(correct))],
                      [charge(12, "note"), charge(13, json.dumps(wrong))])
        report = self.run_trial()
        pair, = read_rows(self.out / "pairs.jsonl")
        self.assertEqual(pair["handoff"]["checks"], {"limit": False, "allowed": False, "name": True})
        result, = report["results"]
        self.assertEqual(result["only_compact_passed"], 1)
        self.assertIsNone(result["handoff"]["tokens_per_pass"])
        self.assertEqual(result["handoff"]["total_tokens"], 25)

    def test_malformed_and_duplicate_answer_keys_are_scored_as_failures(self):
        duplicate = '{"limit":0,"limit":1,"allowed":false,"name":"rubric-only-a"}'
        self.sessions([charge(2), charge(3, duplicate)], [charge(4, "note"), charge(5, "invalid")])
        report = self.run_trial()
        self.assertEqual(report["results"][0]["both_failed"], 1)
        self.assertEqual(report["measured_tokens"], 14)

    def test_missing_measurement_leaves_unmatched_request_and_no_fabricated_pair(self):
        self.sessions([charge(10), charge(11, "{}")],
                      [charge(12, "note"), TrialError("unverified_usage")])
        report = self.run_trial()
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["stopped"], "unverified_usage")
        self.assertEqual(report["measured_tokens"], 33)
        self.assertEqual(report["completed_pairs"], 0)
        self.assertNotIn("results", report)
        self.assertFalse((self.out / "pairs.jsonl").exists())
        events = read_rows(self.out / "events.jsonl")
        self.assertEqual([e.get("event") for e in events[-2:]], ["requested", "finished"])
        self.assertEqual([e["usage"]["total"] for e in events if "usage" in e], [10, 11, 12])

    def test_budget_stops_before_next_request_and_keeps_previous_pairs(self):
        self.cases("a", "b")
        clients = self.sessions([charge(10), charge(11, "{}")], [charge(12, "note"), charge(13, "{}")],
                                [charge(14, "second note")])
        report = self.run_trial(max_tokens=50)
        self.assertEqual(report["stopped"], "budget_reached")
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["completed_pairs"], 1)
        self.assertEqual(report["measured_tokens"], 60)
        self.assertEqual(clients[-1].run.call_count, 1)
        self.assertEqual(len(read_rows(self.out / "pairs.jsonl")), 1)
        self.assertNotIn("results", report)
        self.assertEqual(sum(e.get("event") == "requested" for e in read_rows(self.out / "events.jsonl")), 5)

    def test_unusable_handoff_is_charged_without_resume(self):
        self.sessions([charge(2), charge(3, "{}")], [charge(4, "    ")])
        report = self.run_trial()
        self.assertEqual(report["stopped"], "unusable_handoff")
        self.assertEqual(report["measured_tokens"], 9)
        self.assertEqual(report["completed_pairs"], 0)

    def test_output_must_be_new_and_outside_git(self):
        self.out.mkdir()
        with self.assertRaises(ValueError):
            self.run_trial()
        (self.out / ".git").mkdir()
        with self.assertRaises(ValueError):
            self.run_trial(output=self.out / "inside")
        self.codex.assert_not_called()


if __name__ == "__main__":
    unittest.main()
