"""Synthetic log boundaries. No native client or user history is accessed."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture_source as source


def line(row):
    return (json.dumps(row, ensure_ascii=False) + "\n").encode()


def codex(kind, **payload):
    return {"type": kind, "payload": payload}


def claude(kind, **fields):
    return {"type": kind, "sessionId": "demo", **fields}


def hook(**changes):
    params = dict(session_id="demo", cwd="/demo/work", trigger="manual",
                  hook_event_name="PreCompact", custom_instructions="private-note")
    return {**params, **changes}


class CaptureSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.files = {"codex": self.root / "sessions/day/rollout-demo.jsonl",
                      "claude": self.root / "project/demo.jsonl"}
        self.boundary_rows = {}
        self.markers = {
            "codex": codex("compacted", compaction_response_id="cut", message="private-summary"),
            "claude": claude("system", subtype="compact_boundary", uuid="cut",
                             compactMetadata={"trigger": "auto"}),
        }
        for client, path in self.files.items():
            path.parent.mkdir(parents=True)
            self.markers[client]["timestamp"] = "2026-01-01T01:00:00+01:00"
            self.boundary_rows[client] = line(self.markers[client])
        self.records = {
            "codex": [codex("session_meta", id="demo", source="vscode", cwd="/demo"),
                      codex("turn_context", cwd="/demo/work"),
                      codex("response_item", type="message", role="user", content="private-injected"),
                      codex("response_item", type="message", role="user", content="private-要求",
                            internal_chat_message_metadata_passthrough={
                                "content_item_metadata": [{"provenance": {"type": "user"}}]}),
                      codex("response_item", type="function_call", arguments="private-tool"),
                      codex("response_item", type="function_call_output", output="private-result"),
                      codex("response_item", type="message", role="assistant", content="private-text"),
                      codex("token_usage_record", output_tokens=3),
                      codex("event_msg", type="task_complete")],
            "claude": [claude("user", cwd="/demo/work", turnOrigin="human",
                              message={"content": "private-要求"}),
                       claude("assistant", message={"content": [{"type": "tool_use"}]}),
                       claude("user", message={"content": [{"type": "tool_result"}]}),
                       claude("user", isVisibleInTranscriptOnly=True, isCompactSummary=True,
                              message={"content": "private-summary"}),
                       claude("user", message={"content": "private-injected"}),
                       claude("attachment", attachment={"type": "queued_command"}),
                       claude("assistant", message={"content": "private-answer"}),
                       claude("user", isMeta=True), claude("assistant", isSidechain=True),
                       claude("user", sessionId="elsewhere", cwd="/private-other")],
        }
        for client, path in self.files.items():
            path.write_bytes(b"".join(map(line, self.records[client])))

    def point(self, client, **kw):
        return source.point(client, self.root, self.files[client], **kw)

    def test_precompact_and_observer_freeze_identical_prefix(self):
        kinds = {
            "codex": ["context", "unattributed", "user", "tool", "result", "assistant", "usage", "end"],
            "claude": ["user", "tool", "result", "summary", "unattributed", "queued", "assistant"],
        }
        for client, path in self.files.items():
            with self.subTest(client=client):
                prefix = path.read_bytes()
                pre, _ = self.point(client, hook=hook())
                self.assertIsNone(pre["boundary"])
                self.assertEqual(pre["trigger"], "manual")
                path.write_bytes(prefix + self.boundary_rows[client] + line(claude("user", cwd="/private-new",
                                                                          turnOrigin="human")))
                post, cwd = self.point(client, offset=len(prefix))
                self.assertEqual(cwd, "/demo/work")
                self.assertEqual(post["boundary"], dict(id="cut", offset=len(prefix),
                                                        timestamp="2026-01-01T00:00:00.000000Z"))
                self.assertEqual(post["trigger"], "auto" if client == "claude" else "unknown")
                for ref in (pre, post):
                    self.assertEqual(ref["client"], client)
                    self.assertEqual(ref["size"], len(prefix))
                    self.assertEqual(ref["digest"], hashlib.sha256(prefix).hexdigest())
                    self.assertEqual([kind for _, _, kind in ref["events"]], kinds[client])
                    for offset, size, _ in ref["events"]:
                        self.assertLessEqual(offset + size, len(prefix))
                        self.assertIsInstance(json.loads(prefix[offset:offset + size]), dict)
                    self.assertNotIn("private", json.dumps(ref))
                    self.assertNotIn(str(self.root), json.dumps(ref))
                    self.assertTrue(source.verify(ref, self.root))

    def test_partial_last_line_is_excluded_and_bad_rows_are_counted(self):
        path = self.files["codex"]
        prefix = path.read_bytes() + b"bad-json\n"
        path.write_bytes(prefix + b'{"type": "compacted"')
        ref, _ = self.point("codex", hook=hook())
        self.assertEqual(ref["size"], len(prefix))
        self.assertEqual(ref["invalid_rows"], 1)
        self.assertTrue(source.verify(ref, self.root))

    def test_bounded_index_does_not_limit_prefix_hash(self):
        path = self.files["codex"]
        prefix = path.read_bytes()
        with patch.object(source, "_WINDOW", 190):
            ref, _ = self.point("codex", hook=hook())
        self.assertTrue(ref["limited"])
        self.assertEqual(ref["events"][-1][-1], "end")
        self.assertEqual(ref["digest"], hashlib.sha256(prefix).hexdigest())

    def test_mismatched_hooks_and_wrong_markers_are_rejected(self):
        for client, path in self.files.items():
            for changes in (dict(session_id="different"), dict(hook_event_name="Stop"),
                            dict(agent_type="child"), dict(agent_id="child")):
                with self.subTest(client=client, changes=changes), self.assertRaises(source.Skip):
                    self.point(client, hook=hook(**changes))
            for offset in (0, -1, 1, path.stat().st_size + 1, len(line(self.records[client][0]))):
                with self.subTest(client=client, offset=offset), self.assertRaises(source.Skip):
                    self.point(client, offset=offset)
        path = self.files["claude"]
        prefix = path.read_bytes()
        path.write_bytes(prefix + line(dict(self.markers["claude"], sessionId="other")))
        with self.assertRaises(source.Skip):
            self.point("claude", offset=len(prefix))

    def test_exactly_one_cut_source_required(self):
        for client in self.files:
            with self.subTest(client=client), self.assertRaises(source.Skip):
                self.point(client)
            with self.subTest(client=client), self.assertRaises(source.Skip):
                self.point(client, hook=hook(), offset=1)

    def test_codex_children_and_forks_are_excluded(self):
        meta = self.records["codex"][0]["payload"]
        for field in ("parent_thread_id", "forked_from_id", "agent_path", "source"):
            with self.subTest(field=field), self.assertRaises(source.Skip):
                self.files["codex"].write_bytes(line(codex("session_meta", **{**meta, field: "child"})))
                self.point("codex", hook=hook())

    def test_exclude_claude_sidechains_or_wrong_source(self):
        path = self.files["claude"]
        for name in ("agent-demo.jsonl", "subagents/demo.jsonl"):
            with self.subTest(name=name), self.assertRaises(source.Skip):
                source.point("claude", self.root, path.parent / name, hook=hook())
        for row in (claude("user", sessionId="other"), claude("user", isSidechain=True)):
            with self.subTest(row=row), self.assertRaises(source.Skip):
                path.write_bytes(line(row))
                self.point("claude", hook=hook())

    def test_reject_traversal_symlinks_and_hardlinks(self):
        path = self.files["codex"]
        target = path.with_name("target.jsonl")
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(source.Skip):
            self.point("codex", hook=hook())
        path.unlink()
        os.link(target, path)
        with self.assertRaises(source.Skip):
            self.point("codex", hook=hook())
        path.unlink()
        alias = path.parent.with_name("alias")
        alias.symlink_to(path.parent)
        for other in (alias / target.name, path.parent / ".." / "day" / target.name, self.root / "other.jsonl"):
            with self.subTest(other=other), self.assertRaises(source.Skip):
                source.point("codex", self.root, other, hook=hook())

    def test_verifier_rejects_bad_lengths_and_replacement_links(self):
        ref, _ = self.point("codex", hook=hook())
        for length in (0, -1, True, "123", 512 * 1024 * 1024 + 1):
            with self.subTest(length=length):
                self.assertFalse(source.verify(dict(ref, size=length), self.root))
        path = self.files["codex"]
        other = self.root / "replacement.jsonl"
        path.rename(other)
        os.link(other, path)
        self.assertFalse(source.verify(ref, self.root))
        path.unlink()
        path.symlink_to(other)
        self.assertFalse(source.verify(ref, self.root))
        self.assertFalse(source.verify(dict(ref, source="../replacement.jsonl"), self.root))

    def test_prefix_verification_detects_rewrite_truncation_and_removal(self):
        for client, path in self.files.items():
            ref, _ = self.point(client, hook=hook())
            body = path.read_bytes()
            path.write_bytes(body + b"append")
            self.assertTrue(source.verify(ref, self.root))
            path.write_bytes(b"!" + body[1:])
            self.assertFalse(source.verify(ref, self.root))
            path.write_bytes(body[:-1])
            self.assertFalse(source.verify(ref, self.root))
            path.unlink()
            self.assertFalse(source.verify(ref, self.root))

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_codex_archived_zstd_with_later_events(self):
        ref, _ = self.point("codex", hook=hook())
        path = self.files["codex"]
        archive = self.root / "archived_sessions" / (path.name + ".zst")
        archive.parent.mkdir()
        data = path.read_bytes() + line({"future": "z" * 1024 * 1024})
        subprocess.run(["zstd", "-q", "-o", str(archive)], input=data, check=True,
                       stdout=subprocess.DEVNULL)
        path.unlink()
        self.assertTrue(source.verify(ref, self.root))
