"""Synthetic Codex histories only. Never use an account's default log directory."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from handoff_eval.codex import scan


DEMO = Path(__file__).resolve().parents[1] / "examples/history/codex"
EXAMPLE = DEMO / "sessions/2026/01/01/rollout-demo.jsonl"


class CodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rows = [json.loads(line) for line in EXAMPLE.read_text().splitlines()]

    def write(self, rows, name="sessions/rollout-a.jsonl"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def test_demo_accounting_replay_and_redaction(self):
        summary, events = scan(DEMO)
        counts = summary["counts"]
        self.assertEqual(counts["deduplicated_requests"], 10)
        self.assertEqual(counts["compact_matches_previous_request"], 2)
        self.assertEqual(counts["encrypted_compacts"], 1)
        self.assertEqual(counts["matching_head"], 1)
        self.assertEqual(summary["compact_linked_requests"]["sum"]["total"], 3410)
        self.assertEqual(summary["before_first_document_return"]["sum"]["input"], 100)
        self.assertEqual(summary["within_thread"]["1"]["compact"]["sum"]["input"], 300)
        self.assertEqual(summary["within_thread"]["1"]["combined"]["sum"]["total"], 520)
        triple = summary["within_thread"]["3"]
        self.assertEqual(triple["handoff"]["sum"]["input"], 630)
        self.assertEqual(triple["compact"]["sum"]["input"], 930)
        self.assertEqual(triple["combined"]["sum"]["total"], 1620)
        self.assertEqual(triple["by_model"]["demo-model"]["handoff"]["n"], 1)
        self.assertEqual([e["prior_in_turn"] for e in events], [0, 3])
        self.assertEqual([e["before_input"] for e in events], [1500, 1800])
        self.assertEqual([e["after_input"] for e in events], [300, 340])
        self.assertTrue(all(e["anchor_id"] == "turn-1" for e in events))
        self.assertNotIn("demo-thread", json.dumps(summary))
        for value in ("demo-project", "HANDOFF.md", "Synthetic summary", "synthetic-placeholder"):
            self.assertNotIn(value, json.dumps([summary, events]))

    def test_merge_split_call_and_deduplicate_replayed_tail(self):
        rows = self.rows
        self.write(rows[:5])
        self.write([rows[0], *rows[5:18]], "archived_sessions/rollout-b.jsonl")
        self.write([rows[0], *rows[12:]], "sessions/rollout-c.jsonl")
        summary, events = scan(self.root)
        self.assertEqual(len(events), 2)
        self.assertEqual(summary["counts"]["threads_with_events"], 1)
        self.assertEqual(summary["counts"]["deduplicated_requests"], 10)
        self.assertEqual(summary["counts"]["duplicate_response_ids"], 5)
        self.assertEqual(summary["counts"]["encrypted_compacts"], 1)
        self.assertEqual(summary["within_thread"]["3"]["handoff"]["n"], 1)

    def test_source_filters_and_symlinks(self):
        rows = self.rows
        original = self.write(rows)
        for i, extra in enumerate((dict(source={"subagent": {}}), dict(parent_thread_id="p"),
                                   dict(forked_from_id="p"), dict(source="exec"))):
            meta = dict(rows[0], payload={**rows[0]["payload"], **extra})
            self.write([meta, *rows[1:]], f"sessions/rollout-copy-{i}.jsonl")
        (original.parent / "rollout-link.jsonl").symlink_to(original)
        (self.root / "archived_sessions").symlink_to(original.parent, target_is_directory=True)
        summary, events = scan(self.root)
        self.assertEqual(summary["counts"]["other_sources_or_children"], 4)
        self.assertEqual(summary["counts"]["interactive_files"], 1)
        self.assertEqual(len(events), 2)

    def test_exclusive_cutoff_and_offsets(self):
        self.write(self.rows)
        summary, events = scan(self.root, "2026-01-01T08:00:14+08:00")
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["after_input"])
        self.assertEqual(summary["after_compact_same_turn"]["n"], 0)
        summary, events = scan(self.root, "2026-01-01T00:00:00Z")
        self.assertEqual(summary["counts"]["outside_window"], 1)
        self.assertEqual(events, [])

    def test_no_invented_anchor_or_charge(self):
        rows = self.rows
        rows[9]["payload"]["type"] = "turn_aborted"
        rows[12]["payload"]["thread_id"] = "another"
        rows[13]["payload"].pop("compaction_response_id")
        self.write(rows)
        summary, events = scan(self.root)
        self.assertEqual(events[0]["boundary_id"], events[0]["timestamp"])
        self.assertTrue(all(e["anchor_id"] is None for e in events))
        self.assertIsNone(events[0]["before_input"])
        self.assertIsNone(events[0]["compact_tokens"])
        self.assertIsNone(events[0]["prior_in_turn"])
        self.assertEqual(summary["compact_linked_requests"]["n"], 1)
        self.assertEqual(summary["within_thread"]["1"]["compact"]["n"], 0)

    def test_legacy_history_without_usage_has_no_confirmed_cut_point(self):
        self.write(row for row in self.rows if row["type"] != "token_usage_record")
        summary, events = scan(self.root)
        self.assertEqual(summary["counts"]["compact_boundaries"], 2)
        self.assertEqual(summary["compact_linked_requests"]["n"], 0)
        self.assertTrue(all(e["prior_in_turn"] is None for e in events))

    def test_invalid_usage_blocks_pair_instead_of_leaping_over_bad_row(self):
        rows = self.rows
        rows[14]["payload"]["usage"]["cached_input_tokens"] = 99999
        path = self.write(rows)
        with path.open("a") as handle:
            handle.write('{"broken":\n')
        summary, events = scan(self.root)
        self.assertEqual(summary["counts"]["invalid_rows"], 1)
        self.assertEqual(summary["counts"]["invalid_requests"], 1)
        self.assertEqual(summary["within_thread"]["1"]["compact"]["n"], 0)
        self.assertIsNone(events[0]["after_input"])
        self.assertIsNone(events[1]["prior_in_turn"])

    def test_requires_actual_read_and_matched_models(self):
        rows = self.rows
        rows[4]["payload"]["arguments"] = "ls HANDOFF.md"
        self.write(rows)
        summary, _ = scan(self.root)
        self.assertEqual(summary["after_handoff_same_turn"]["n"], 0)
        rows[4]["payload"]["arguments"] = "cat HANDOFF.md"
        rows[16]["payload"]["model"] = "demo-other"
        self.write(rows)
        summary, _ = scan(self.root)
        self.assertEqual(summary["within_thread"]["1"]["compact"]["n"], 1)
        self.assertEqual(summary["within_thread"]["3"]["compact"]["n"], 0)

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI unavailable")
    def test_compressed_archive_equivalent(self):
        dest = self.root / "archived_sessions/rollout-a.jsonl.zst"
        dest.parent.mkdir()
        subprocess.run(["zstd", "-q", str(EXAMPLE), "-o", str(dest)], check=True)
        self.assertEqual(scan(self.root), scan(DEMO))
