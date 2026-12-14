"""Offline, synthetic checks through the public CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HISTORY = ROOT / "examples/history"


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def call(self, *args, rc=0):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "run.py"), *args, "--json"],
                                cwd=self.base, capture_output=True, text=True)
        self.assertEqual(result.returncode, rc, result.stderr)
        if rc == 2:
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        return json.loads(result.stdout)

    def test_private_plan_checks_only_selected_sessions_and_keeps_scores_blank(self):
        folder = self.base / "plan"
        result = self.call("plan", "--history", HISTORY, "--private-dir", folder, "--start-only")
        audit = json.loads((folder / "audit.json").read_text())
        self.assertEqual(result["audit"], audit["summary"])
        self.assertEqual(audit["scope"], "main_session")
        self.assertEqual(audit["summary"]["sessions"], 2)
        cases = {r["client"]: r for r in audit["cases"]}
        self.assertEqual(cases["codex"]["request_total"], 5490)
        self.assertEqual(cases["codex"]["compaction_total"], 3410)
        self.assertEqual(cases["claude"]["request_total"], 1332)
        self.assertIsNone(cases["claude"]["compaction_total"])
        self.assertIn("unmetered_compaction", cases["claude"]["reasons"])
        self.assertTrue(all(r["status"] == "recorded_only" for r in cases.values()))
        events = [json.loads(line) for line in (folder / "events.jsonl").read_text().splitlines()]
        self.assertEqual([r["event"] for r in events], [
            "started", "checking", "checked", "checking", "checked", "finished"])
        self.assertTrue(all(e["time"].endswith("Z") for e in events))
        self.assertEqual({e["case_id"] for e in events if "case_id" in e},
                         {r["case_id"] for r in cases.values()})
        for token in ("demo-thread", "demo-project", "req-demo", "HANDOFF.md", "demo-model",
                      "Synthetic summary", "compact-start", str(self.base)):
            self.assertNotIn(token, json.dumps([audit, events]))
        for line in (folder / "pairs.jsonl").read_text().splitlines():
            self.assertIsNone(json.loads(line)["compact"]["prepare"])
        if os.name == "posix":
            for name in ("events.jsonl", "audit.json"):
                self.assertEqual((folder / name).stat().st_mode & 0o077, 0)

    def codex(self, items, *args, filename="demo.jsonl"):
        path = self.base / filename
        entries = [("session_meta", {"source": "cli", "id": "private-thread"}), *items]
        path.write_text("".join(json.dumps(dict(timestamp=f"2026-02-01T00:00:{n:02d}Z",
                                                type=kind, payload=payload), separators=(",", ":")) + "\n"
                                for n, (kind, payload) in enumerate(entries)))
        return self.call("audit", "--client", "codex", path, *args)

    @staticmethod
    def request(key, amount):
        return "token_usage_record", dict(thread_id="private-thread", turn_id="t", response_id=key,
                                          usage=dict(input_tokens=amount - 5, output_tokens=5))

    @staticmethod
    def counter(amount):
        return "event_msg", dict(type="token_count",
                                 info=dict(total_token_usage=dict(input_tokens=amount - 5, output_tokens=5)))

    def test_counter_is_independent_and_cumulative_not_additive(self):
        rows = [self.request("a", 1100), self.counter(1100), self.request("b", 1100),
                self.counter(2200), ("event_msg", dict(type="task_complete", turn_id="t"))]
        result = self.codex(rows)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["request_total"], 2200)
        self.assertEqual(result["counter_total"], 2200)
        self.assertEqual(result["counter_delta"], 0)
        self.assertNotIn("private-thread", json.dumps(result))
        old = self.codex([self.counter(1100), self.counter(2200)])
        self.assertEqual(old["status"], "counter_only")
        self.assertEqual(old["counter_total"], 2200)
        self.assertIsNone(old["request_total"])
        self.assertIsNone(old["counter_delta"])

    def test_compaction_gap_is_preserved_and_never_imputed(self):
        rows = [self.request("a", 110), self.counter(110), self.request("compact", 540),
                ("compacted", {"compaction_response_id": "compact"}), self.counter(110),
                self.request("b", 55), self.counter(165),
                ("event_msg", dict(type="task_complete", turn_id="t"))]
        result = self.codex(rows)
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["request_total"], 705)
        self.assertEqual(result["counter_delta"], -540)
        self.assertIn("possible_compaction_gap", result["reasons"])
        self.assertEqual(result["compaction_total"], 540)
        truncated = self.codex(rows, "--before", "2026-02-01T00:00:04Z")
        self.assertEqual(truncated["status"], "review")
        self.assertIn("pending_request", truncated["reasons"])
        self.assertIsNone(truncated["compaction_total"])

    def test_conflicting_id_reset_and_partial_json_cannot_be_matched(self):
        a = self.request("a", 110)
        end = ("event_msg", dict(type="task_complete", turn_id="t"))
        repeated = self.codex([a, a, self.counter(110), end])
        self.assertEqual(repeated["request_total"], 110)
        self.assertEqual(repeated["requests"], 1)
        conflict = self.codex([a, self.request("a", 120), self.counter(110), end])
        self.assertEqual(conflict["status"], "review")
        self.assertIn("conflicting_usage_rows", conflict["reasons"])
        reset = self.codex([a, self.counter(150), self.counter(110), end])
        self.assertEqual(reset["status"], "review")
        self.assertIsNone(reset["counter_total"])
        with (self.base / "demo.jsonl").open("a") as stream:
            stream.write('{"private":"unfinished')
        bad = self.call("audit", "--client", "codex", self.base / "demo.jsonl")
        self.assertIn("invalid_rows", bad["reasons"])
        self.assertNotIn("unfinished", json.dumps(bad))

    def test_optional_external_totals_and_count_disagreement(self):
        exe = self.base / "meter"
        def meter(total, count):
            row = dict(client="codex", input=total, output=0, cacheRead=0, cacheWrite=0, reasoning=0,
                       messageCount=count)
            exe.write_text(f"#!{sys.executable}\nprint({json.dumps(dict(entries=[row]))!r})\n")
            exe.chmod(0o700)
        rows = [self.request("a", 110), ("event_msg", dict(type="task_complete", turn_id="t"))]
        meter(110, 1)
        check = self.codex(rows, "--tokscale", exe)
        self.assertEqual(check["status"], "matched")
        self.assertEqual(check["tokscale_delta"], 0)
        meter(110, 2)
        mismatch = self.codex(rows, "--tokscale", exe)
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertIn("request_count_mismatch", mismatch["reasons"])
        meter(120, 1)
        mismatch = self.codex(rows, "--tokscale", exe)
        self.assertEqual(mismatch["status"], "mismatch")
        self.assertEqual(mismatch["tokscale_delta"], 10)
        self.assertEqual(mismatch["request_total"], 110)
        folder = self.base / "report"
        result = self.call("plan", "--history", HISTORY, "--private-dir", folder, "--client", "codex",
                           "--tokscale", self.base / "missing")
        case = json.loads((folder / "audit.json").read_text())["cases"][0]
        self.assertEqual(result["audit"]["statuses"], {"review": 1})
        self.assertEqual(case["tokscale"]["status"], "unavailable")
        self.assertIsNone(case["tokscale_delta"])
        self.assertEqual(case["request_total"], 5490)

    def test_equal_totals_do_not_clear_incomplete_evidence(self):
        start = ("event_msg", dict(type="task_started", turn_id="t"))
        end = ("event_msg", dict(type="task_complete", turn_id="t"))
        missing = self.request("x", 80)
        del missing[1]["thread_id"]
        for reason, before, after in [
            ("open_turn", [start], []),
            ("invalid_requests", [missing], [end]),
            ("unmetered_compaction", [("compacted", {"compaction_response_id": "lost"})], [end]),
        ]:
            with self.subTest(reason=reason):
                result = self.codex([*before, self.request("a", 110), self.counter(110), *after])
                self.assertEqual(result["status"], "review")
                self.assertIn(reason, result["reasons"])

    def test_claude_split_and_sidechain_do_not_inflate_the_main_session(self):
        path = self.base / "demo.jsonl"
        def assistant(sid, value, child=False):
            return json.dumps(dict(sessionId=sid, requestId="req", type="assistant", isSidechain=child,
                                   timestamp="2026-01-01T00:00:00Z",
                                   message=dict(id="msg", stop_reason="end_turn",
                                                usage=dict(input_tokens=value, output_tokens=100,
                                                           cache_read_input_tokens=600,
                                                           cache_creation_input_tokens=50)))) + "\n"
        path.write_text(assistant("main", 350)*2 + assistant("other", 100, True))
        result = self.call("audit", "--client", "claude", path)
        self.assertEqual((result["request_total"], result["requests"]), (1100, 1))
        with path.open("a") as stream:
            stream.write(assistant("different", 350))
        result = self.call("audit", "--client", "claude", path)
        self.assertEqual(result["status"], "review")
        self.assertIsNone(result["request_total"])

    def test_two_rollouts_merge_in_time_order_only_within_one_thread(self):
        part = self.base / "head.jsonl"
        self.codex([self.request("a", 110), self.counter(110)], filename=part.name)
        other = self.base / "tail.jsonl"
        self.codex([self.request("b", 55), self.counter(165)], filename=other.name)
        other.write_text(other.read_text().replace("T00:00:", "T00:01:"))
        check = self.call("audit", "--client", "codex", other, part)
        self.assertEqual((check["status"], check["request_total"]), ("matched", 165))
        other.write_text(other.read_text().replace("private-thread", "other-thread"))
        mixed = self.call("audit", "--client", "codex", part, other)
        self.assertEqual(mixed["status"], "review")
        self.assertIsNone(mixed["request_total"])

    def test_cutoff_is_applied_to_both_meters_and_no_stale_future_data_leaks(self):
        result = self.codex([self.request("a", 110), self.counter(110), self.request("b", 55),
                             self.counter(165)], "--before", "2026-02-01T00:00:03Z")
        self.assertEqual(result["request_total"], 110)
        self.assertEqual(result["counter_total"], 110)
        self.call("plan", "--history", HISTORY, "--tokscale", self.base / "tool", rc=2)
