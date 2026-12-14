"""Replay recovery tests with invented events, IDs and message contents."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from handoff_eval.replay_codex import recover


def event(n, kind, **payload):
    return {"timestamp": f"2026-01-01T00:00:{n:02d}Z", "type": kind, "payload": payload}


def phase(n, category, turn):
    return event(n, "event_msg", type=category, turn_id=turn)


def message(n, turn, parts):
    return event(n, "response_item", type="message", role="user",
                 content=[{"type": "input_text", "text": value} if value is not None
                          else {"type": "input_image"} for _, value in parts],
                 internal_chat_message_metadata_passthrough={
                     "turn_id": turn, "content_item_metadata": [
                         {"provenance": {"type": origin}} for origin, _ in parts]})


def request(n, key, size, thread="demo"):
    return event(n, "token_usage_record", thread_id=thread, turn_id="next", response_id=key,
                 usage=dict(input_tokens=size, output_tokens=5, cached_input_tokens=10))


class CodexRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rows = [
            event(0, "session_meta", id="demo", source="cli", cwd="/fixture",
                  git={"commit_hash": "1234567"}),
            phase(1, "task_started", "previous"),
            message(2, "previous", [("agents_md", "policy"), ("user", "known constraint")]),
            phase(3, "task_complete", "previous"),
            phase(4, "task_started", "next"),
            request(5, "compact", 900),
            event(6, "compacted", compaction_response_id="compact", message="",
                  replacement_history=[{"type": "compaction", "encrypted_content": "placeholder"}]),
            event(7, "turn_context", turn_id="next", model="demo-model", cwd="/fixture/work"),
            message(8, "next", [("harness", "injected rule")]),
            message(9, "next", [("user", "follow-up"), ("agents_md", "rule")]),
            request(10, "answer-a", 100),
            event(11, "response_item", type="custom_tool_call", name="exec",
                  input="tools.exec_command(...)", call_id="read"),
            request(12, "answer-b", 200),
            phase(13, "task_complete", "next"),
            phase(14, "task_started", "later"),
            message(15, "later", [("user", "must never leak")]),
        ]
        self.anchor = {"case_id": "demo-case", "client": "codex", "session_id": "demo",
                       "anchor_id": "previous", "boundary_id": "compact", "prior_in_turn": 0,
                       "before_input": 900, "after_input": 100, "timestamp": self.rows[6]["timestamp"]}

    def write(self, rows, name="sessions/rollout-demo.jsonl"):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def run_case(self):
        self.write(self.rows)
        return recover(self.root, [self.anchor])["demo-case"]

    def test_real_input_after_compact_and_context_without_injections(self):
        item = self.run_case()
        for key in ("anchor_found", "boundary_found", "ordered", "next_user_found", "turn_complete"):
            self.assertTrue(item[key], key)
        self.assertEqual(item["_history"], ["known constraint"])
        self.assertEqual(item["_prompt"], "follow-up")
        self.assertEqual(item["user_messages"], 1)
        self.assertEqual(item["native_requests"], 2)
        self.assertEqual(item["native_usage"]["total"], 310)
        self.assertEqual(item["native_usage"]["cache_read"], 20)
        self.assertEqual(item["compact_usage"]["total"], 905)
        self.assertEqual(item["first_usage"]["total"], 105)
        self.assertEqual(item["model"], "demo-model")
        self.assertEqual(item["dependencies"], ["filesystem"])
        self.assertEqual(item["_cwd"], "/fixture/work")
        self.assertEqual(item["_commit"], "1234567")
        self.assertFalse(item["summary_available"])
        public = json.dumps({k: v for k, v in item.items() if not k.startswith("_")})
        for secret in ("follow-up", "known constraint", "policy", "placeholder", "fixture", "1234567"):
            self.assertNotIn(secret, public)

    def test_unattributed_and_injected_messages_cannot_supply_prompt(self):
        self.rows[9]["payload"].pop("internal_chat_message_metadata_passthrough")
        item = self.run_case()
        self.assertFalse(item["next_user_found"])
        self.assertEqual(item["_prompt"], "")
        self.assertIn("unattributed_user", item["warnings"])

    def test_steering_interruption_and_tool_dependencies(self):
        self.rows[11] = event(11, "response_item", type="function_call", namespace="mcp__cua_repl")
        self.rows[13] = phase(13, "turn_aborted", "next")
        self.rows.insert(12, message(11, "next", [("user", "new question"), ("user", None)]))
        item = self.run_case()
        self.assertEqual(item["user_messages"], 2)
        self.assertEqual(item["attachments"], 1)
        self.assertEqual(item["_prompt"], "follow-up")
        self.assertIn("multiple_user_messages", item["warnings"])
        self.assertIn("turn_aborted", item["warnings"])
        self.assertIn("gui", item["dependencies"])
        self.assertFalse(item["turn_complete"])

    def test_no_future_or_non_adjacent_anchor(self):
        self.rows.insert(4, phase(3, "task_started", "extra"))
        self.assertFalse(self.run_case()["ordered"])
        self.anchor["anchor_id"] = "next"
        item = self.run_case()
        self.assertFalse(item["ordered"])
        self.assertEqual(item["_prompt"], "")

    def test_orphan_compact_and_invalid_usage(self):
        self.rows[5]["payload"]["thread_id"] = "child"
        self.rows[10]["payload"]["usage"]["output_tokens"] = -1
        item = self.run_case()
        self.assertFalse(item["ordered"])
        self.assertIsNone(item["native_usage"])
        self.assertIsNone(item["compact_usage"])

    def test_plan_mismatch_and_plaintext_summary(self):
        self.anchor["timestamp"] = self.rows[7]["timestamp"]
        self.rows[6]["payload"]["message"] = "demonstration summary"
        item = self.run_case()
        self.assertFalse(item["ordered"])
        self.assertIn("timestamp_mismatch", item["warnings"])
        self.assertTrue(item["summary_available"])
        self.assertEqual(item["_summary"], "demonstration summary")

    def test_overlapping_segments_and_ignored_symlink(self):
        rows = self.rows
        self.write(rows[:11])
        self.write([rows[0], *rows[5:]], "archived_sessions/rollout-demo-tail.jsonl")
        other = self.write([rows[0], phase(5, "task_started", "rogue")], "other.jsonl")
        (self.root / "sessions/rollout-demo-link.jsonl").symlink_to(other)
        item = recover(self.root, [self.anchor])["demo-case"]
        self.assertTrue(item["ordered"])
        self.assertEqual(item["native_requests"], 2)
        self.assertEqual(item["user_messages"], 1)
        self.assertEqual(item["_history"], ["known constraint"])

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI unavailable")
    def test_zstd(self):
        path = self.write(self.rows, "archived_sessions/rollout-demo.jsonl")
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        self.assertTrue(recover(self.root, [self.anchor])["demo-case"]["ordered"])
