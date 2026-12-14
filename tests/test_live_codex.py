"""The live adapter's accounting and protocol checks, using only synthetic inputs."""
import io
import json
import os
from pathlib import Path
from queue import Queue
import tempfile
import unittest
from unittest.mock import Mock, patch

from handoff_eval import live_codex as live


def request(rid="r", thread="th", turn="t", size=100):
    return {"type": "token_usage_record", "payload": {
        "thread_id": thread, "turn_id": turn, "response_id": rid, "model": "demo-model",
        "usage": {"input_tokens": size, "cached_input_tokens": 20, "output_tokens": 5,
                  "reasoning_output_tokens": 3, "total_tokens": size + 5},
    }}


def compact(rid="r"):
    return {"type": "compacted", "payload": {"compaction_response_id": rid}}


def completed(status="completed", turn="t"):
    return {"method": "turn/completed", "params": {
        "threadId": "th", "turn": {"id": turn, "status": status},
    }}


def item(kind, thread="th", method="item/completed"):
    return {"method": method, "params": {
        "threadId": thread, "turnId": "t", "item": {"type": kind, "text": "example"},
    }}


class LiveCodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.log = self.home / "sessions" / "rollout-demo.jsonl"
        self.log.parent.mkdir()
        # Even an accidental attempt to launch the real CLI must fail this test.
        for guard in (
            patch.object(live.subprocess, "Popen", side_effect=AssertionError("process launched")),
            patch.dict(os.environ, {"CODEX_HOME": temp.name}),
            patch.object(live.shutil, "which", return_value="fake-codex"),
            patch.object(live.time, "sleep"),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        self.server = live.Codex("fake-codex", "demo-model")
        self.server.home = self.server.cwd = self.home

    def write(self, *rows, tail=b""):
        records = [
            {"type": "session_meta", "payload": {"id": "th"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
            *rows,
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t"}},
        ]
        self.log.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records) + tail)

    def charge(self, is_compact=False):
        return live._charge([self.log], "th", "t", is_compact)

    def test_charge_deduplicates_and_ignores_unrelated_or_cumulative_usage(self):
        self.write(request(thread="other"), request(turn="old"), request(), request(),
                   {"type": "event_msg", "payload": {"type": "token_count", "info": {"total": 9000}}})
        self.assertEqual(self.charge(), {"input": 100, "cache_read": 20, "non_read_input": 80,
                                         "output": 5, "total": 105})
        self.assertIsNone(self.charge(True))

    def test_charge_requires_linked_compaction_response(self):
        self.write(request(), compact("different"))
        self.assertIsNone(self.charge(True))
        self.write(request(), compact())
        self.assertEqual(self.charge(True)["total"], 105)
        self.assertIsNone(self.charge())

    def test_no_charge_for_missing_or_zero_usage(self):
        self.write(request(thread="unrelated"))
        self.assertIsNone(self.charge())
        row = request()
        row["payload"]["usage"] = {"input_tokens": 0, "output_tokens": 0}
        self.write(row)
        self.assertIsNone(self.charge())

    def test_conflicts_and_extra_requests_fail_closed(self):
        for rows, error in (
            ([request(rid=None)], "conflicting_usage"),
            ([request(), request(size=101)], "conflicting_usage"),
            ([request(), request(rid="second")], "unexpected_request_count"),
        ):
            with self.subTest(error=error):
                self.write(*rows)
                with self.assertRaisesRegex(live.TrialError, "^" + error + "$"):
                    self.charge()

    def test_partial_writes_are_retryable_but_invalid_records_are_rejected(self):
        self.write(request(), tail=b'{"unfinished":')
        self.assertIsNone(self.charge())
        self.write(request(), tail=b"private-invalid-record\n")
        with self.assertRaisesRegex(live.TrialError, "^invalid_record$"):
            self.charge()

    def test_invalid_usage_and_envelope_fail_with_fixed_codes(self):
        for row, name in (([], "invalid_record"), ({"payload": "unexpected"}, "invalid_record"),
                          ({"type": "token_usage_record", "payload": {
                              "thread_id": "th", "turn_id": "t", "response_id": "r"}}, "invalid_usage")):
            self.write(row)
            with self.assertRaisesRegex(live.TrialError, name):
                self.charge()
        self.write(request())
        with self.assertRaisesRegex(live.TrialError, "model_changed"):
            live._charge([self.log], "th", "t", False, "another")

    def test_log_symlink_is_rejected(self):
        self.log.symlink_to(self.home / "missing")
        with self.assertRaisesRegex(live.TrialError, "^unexpected_log$"):
            self.charge()

    def test_unavailable_login_never_launches(self):
        with self.assertRaisesRegex(live.TrialError, "^codex_or_file_login_unavailable$"):
            with self.server:
                self.fail("unexpected initialization")

    def test_pump_signals_closed_stream_and_rpc_errors_are_redacted(self):
        queue = Queue()
        live._pump(io.BytesIO(b'{"id":1}\ninvalid\n'), queue)
        self.assertEqual(queue.get_nowait(), {"id": 1})
        self.assertIsNone(queue.get_nowait())
        for message, error in (
            (None, "server_stopped"),
            ({"error": {"message": "sensitive"}}, "rpc_rejected"),
            ({"id": 2, "method": "approval/request"}, "rpc_rejected"),
        ):
            self.server.inbox.put(message)
            with self.assertRaisesRegex(live.TrialError, "^" + error + "$"):
                self.server._receive(0)
        with self.assertRaisesRegex(live.TrialError, "^timeout$"):
            self.server._receive(0)

    def test_model_change_aborts_before_injection(self):
        self.server.call = Mock(return_value={"model": "other", "thread": {"id": "th"}})
        with self.assertRaisesRegex(live.TrialError, "^model_changed$"):
            self.server.start([{"role": "user", "text": "demo"}])
        self.assertEqual(self.server.call.call_count, 1)

    def test_text_injection_and_structured_turn_use_one_measured_request(self):
        self.server.call = Mock(side_effect=[
            {"model": "demo-model", "thread": {"id": "th"}}, {}, {"turn": {"id": "t"}},
        ])
        tid = self.server.start([{"role": "user", "text": "first"}, {"role": "assistant", "text": "second"}])
        start, inject = self.server.call.call_args_list
        self.assertEqual(start.args[1]["sandbox"], "read-only")
        self.assertEqual(start.args[1]["approvalPolicy"], "never")
        self.assertEqual(inject.args[0], "thread/inject_items")
        self.assertEqual([x["content"][0]["type"] for x in inject.args[1]["items"]],
                         ["input_text", "output_text"])
        self.write(request())
        for message in (item("commandExecution", thread="other"), item("agentMessage"), completed()):
            self.server.inbox.put(message)
        schema = {"type": "object"}
        cost, answer = self.server.run(tid, "demo", schema)
        self.assertEqual((cost["total"], answer), (105, "example"))
        self.assertEqual(self.server.call.call_args.args[1]["outputSchema"], schema)

    def test_compaction_waits_for_marker_and_matches_log(self):
        self.server.call = Mock(return_value={})
        self.write(request(), compact())
        self.server.inbox.put(item("contextCompaction"))
        self.server.inbox.put(completed())
        tokens, answer = self.server.run("th")
        self.assertEqual((tokens["total"], answer), (105, ""))
        self.server.call.assert_called_once_with("thread/compact/start", {"threadId": "th"})

    def test_unexpected_tools_and_incomplete_turns_are_rejected(self):
        self.server.call = Mock(return_value={"turn": {"id": "t"}})
        for prompt, messages, error in (
            ("test", [item("commandExecution", method="item/started")], "unexpected_item"),
            ("test", [item("mcpToolCall")], "unexpected_item"),
            ("test", [completed("failed")], "incomplete_turn"),
            ("test", [completed(turn="wrong")], "incomplete_turn"),
            ("test", [item("contextCompaction"), completed()], "incomplete_turn"),
            (None, [completed()], "incomplete_turn"),
        ):
            with self.subTest(messages=messages):
                for message in messages:
                    self.server.inbox.put(message)
                with self.assertRaisesRegex(live.TrialError, "^" + error + "$"):
                    self.server.run("th", prompt)

    def test_unverified_usage_does_not_return_an_unmetered_answer(self):
        self.server.call = Mock(return_value={"turn": {"id": "t"}})
        self.server.inbox.put(item("agentMessage"))
        self.server.inbox.put(completed())
        with self.assertRaisesRegex(live.TrialError, "^unverified_usage$"):
            self.server.run("th", "demo")
        self.server.call.assert_called_once()
