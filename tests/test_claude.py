"""Claude Code accounting tests. All transcripts here are synthetic."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from handoff_eval.claude import scan


EXAMPLES = Path(__file__).resolve().parents[1] / "examples/history/claude"
CUTOFF = "2026-01-01T08:00:02+08:00"


def _demo(index):
    path = sorted((EXAMPLES / "demo").glob("*.jsonl"))[index]
    return [json.loads(line) for line in path.read_text().splitlines()]


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "demo"
        self.project.mkdir()

    def write(self, rows, name="private-session"):
        path = self.project / (name + ".jsonl")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def test_read_examples_and_exclude_text_from_outputs(self):
        report, points = scan(EXAMPLES)
        self.assertEqual(report["models"], {"demo-model": 5})
        self.assertEqual(report["counts"]["files"], 2)
        self.assertEqual(report["compact_metadata"]["medians"], {"before": 1012, "after": 170})
        self.assertEqual(report["before_compact"]["sum"]["non_read_input"], 500)
        self.assertEqual(report["after_compact"]["sum"]["input"], 300)
        self.assertEqual(report["after_handoff"]["sum"]["input"], 310)
        self.assertEqual(report["after_explicit_skill"], report["after_handoff"])
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["prior_in_turn"], 0)
        self.assertEqual(points[0]["anchor_id"], _demo(0)[1]["uuid"])
        self.assertNotIn(points[0]["session_id"], json.dumps(report))
        self.assertNotIn("Demo review", json.dumps(points))
        self.assertNotIn(str(EXAMPLES), json.dumps(points))

    def test_forks_repeated_usage_and_model(self):
        rows = _demo(0)
        early = _demo(0)[1]
        early["message"]["usage"]["output_tokens"] = 1
        rows[-1]["message"]["model"] = "demo-model-2"
        self.write([rows[0], early, *rows[1:]])
        self.write(rows[3:], "fork")
        report, points = scan(self.root)
        counts = report["counts"]
        self.assertEqual(counts["deduplicated_requests"], 2)
        self.assertEqual(counts["conflicting_usage_rows"], 1)
        self.assertEqual(counts["duplicate_request_rows"], 2)
        self.assertEqual(counts["boundaries_before_dedup"], 2)
        self.assertEqual(report["before_compact"]["sum"]["output"], 12)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["session_id"], "private-session")
        self.assertEqual(points[0]["model"], "demo-model-2")

    def test_no_cross_branch_or_cross_boundary_pairing(self):
        rows = _demo(0)
        self.write(rows[:4])
        self.write(rows[3:], "fork")
        report, points = scan(self.root)
        self.assertEqual(report["after_compact"]["n"], 0)
        self.assertEqual(len(points), 1)
        extra = dict(rows[3], uuid="other")
        self.write([*rows[:4], extra, *rows[4:]])
        report, points = scan(self.root)
        self.assertEqual(report["after_compact"]["n"], 0)
        self.assertEqual(len(points), 2)

    def test_cutoff_is_exclusive_and_preserves_incomplete_windows(self):
        self.write(_demo(0))
        report, points = scan(self.root, CUTOFF)
        self.assertEqual(points, [])
        self.assertEqual(report["counts"]["deduplicated_requests"], 1)
        report, points = scan(self.root, "2026-01-01T00:00:05Z")
        self.assertIsNone(points[0]["after_input"])
        self.assertEqual(report["counts"]["unpaired_boundaries"], 1)
        self.assertEqual(report["before_compact"]["n"], 0)

    def test_pending_tools_and_compaction_summary_are_not_anchors(self):
        prompt, reply, prompt2, boundary, summary, after = _demo(0)
        call = _demo(1)[1]
        call["uuid"] = "unsafe"
        call["message"]["stop_reason"] = "end_turn"
        call["message"]["content"].append({"type": "text", "text": "Will run a tool."})
        self.write([prompt, reply, prompt2, call, summary, boundary, after])
        _, points = scan(self.root)
        self.assertEqual(points[0]["anchor_id"], reply["uuid"])
        self.assertEqual(points[0]["prior_in_turn"], 1)
        self.write([prompt, call, summary, boundary])
        _, points = scan(self.root)
        self.assertIsNone(points[0]["anchor_id"])

    def test_ignored_rows_and_bad_usage_do_not_bridge_requests(self):
        rows = _demo(0)
        malformed = _demo(1)[-1]
        malformed["message"]["usage"]["input_tokens"] = -1
        path = self.write([*rows[:4], dict(rows[-1], isSidechain=True),
                           dict(rows[-1], isApiErrorMessage=True), malformed, rows[-1]])
        with path.open("a") as handle:
            handle.write("\n{truncated\n")
        report, points = scan(self.root)
        self.assertIsNone(points[0]["after_input"])
        self.assertEqual(report["counts"]["invalid_usage_rows"], 1)
        self.assertEqual(report["counts"]["sidechain_rows"], 1)
        self.assertEqual(report["counts"]["invalid_rows"], 1)
        self.assertEqual(report["counts"]["unpaired_boundaries"], 1)

    def test_unidentified_assistant_breaks_adjacency(self):
        rows = _demo(0)
        gap = dict(rows[1], requestId=None)
        self.write([*rows[:3], gap, rows[3], gap, *rows[4:]])
        summary, points = scan(self.root)
        self.assertEqual(summary["counts"]["missing_request_ids"], 2)
        self.assertIsNone(points[0]["prior_in_turn"])
        self.assertIsNone(points[0]["before_input"])
        self.assertIsNone(points[0]["after_input"])

    def test_cutoff_does_not_admit_undated_assistant(self):
        rows = _demo(0)
        rows[-1].pop("timestamp")
        self.write(rows)
        summary, points = scan(self.root, "2026-01-01T00:00:04Z")
        self.assertIsNone(points[0]["after_input"])
        self.assertEqual(summary["counts"]["undated_rows"], 1)

    def test_pickup_requires_successful_matching_read_in_first_turn(self):
        for case in ("read_error", "other_result", "wrong_doc", "second_turn", "late_request"):
            with self.subTest(case=case):
                rows = _demo(1)
                result = rows[4]["message"]["content"][0]
                if case == "read_error":
                    result["is_error"] = True
                elif case == "other_result":
                    result["tool_use_id"] = "unrelated"
                elif case == "wrong_doc":
                    result["content"] = "ordinary text"
                else:
                    rows.insert(3 if case == "second_turn" else 5, rows[0])
                self.write(rows)
                report, _ = scan(self.root)
                self.assertEqual(report["after_handoff"]["n"], 0)
                self.assertEqual(report["after_explicit_skill"]["n"], 0)

    def test_shell_read_is_deduplicated_and_failed_skill_is_not_explicit(self):
        rows = _demo(1)
        rows[2]["message"]["content"][0]["is_error"] = True
        rows[3]["message"]["content"][0].update(name="Bash", input={"command": "cat HANDOFF.md"})
        self.write(rows)
        self.write(rows, "fork")
        report, _ = scan(self.root)
        self.assertEqual(report["after_handoff"]["n"], 1)
        self.assertEqual(report["after_explicit_skill"]["n"], 0)

    def test_exclude_symlinks_subagents_and_nested_files(self):
        source = self.write(_demo(0))
        (self.root / "alias").symlink_to(self.project)
        (self.project / "alias.jsonl").symlink_to(source)
        self.write(_demo(1), "agent-nested")
        (self.project / "subagents").mkdir()
        self.write(_demo(1), "subagents/unrelated")
        report, _ = scan(self.root)
        self.assertEqual(report["counts"]["files"], 1)
        self.assertEqual(report["after_handoff"]["n"], 0)
        self.assertEqual(report["counts"]["skipped_symlinks"], 2)
