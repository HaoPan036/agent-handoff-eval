"""Synthetic Claude Code replay evidence. Never touch the default Claude home."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval.replay_claude import recover


def _event(uid, parent, kind, **kwargs):
    return dict(uuid=uid, parentUuid=parent, type=kind, sessionId="demo", **kwargs)


def _human(uid, parent, text):
    return _event(uid, parent, "user", origin={"kind": "human"}, message={"content": text})


def _answer(uid, parent, number, tokens):
    message = dict(model="demo-model", id=f"msg-{number}", stop_reason="end_turn",
                   content=[{"type": "text", "text": "response"}],
                   usage=dict(input_tokens=tokens, output_tokens=5,
                              cache_read_input_tokens=10, cache_creation_input_tokens=2))
    return _event(uid, parent, "assistant", requestId=f"req-{number}", message=message)


def _sample():
    metadata = dict(trigger="auto", preTokens=5000, postTokens=200,
                    runningTurnSends={"openerUuid": "human"},
                    preservedMessages={"uuids": ["answer", "human"]},
                    preservedSegment={"tailUuid": "human", "anchorUuid": "summary"})
    return [
        _human("prior", None, "Use concise examples."),
        _human("other", "prior", "Off-branch text."),
        _event("meta", "prior", "user", isMeta=True, message={"content": "Internal instructions."}),
        _answer("answer", "meta", 1, 100),
        _event("hook", "answer", "system", subtype="stop_hook_summary"),
        _human("human", "hook", "Continue."),
        _event("compact", None, "system", subtype="compact_boundary",
               logicalParentUuid="human", compactMetadata=metadata),
        _event("file", "compact", "attachment", attachment={"type": "skill_listing"}),
        _event("summary", "file", "user", isCompactSummary=True, isVisibleInTranscriptOnly=True,
               message={"content": "An existing summary."}),
        _answer("thought", "summary", 2, 40),
        _answer("last", "thought", 2, 40),
        _human("next", "last", "Not part of the measured turn."),
        _answer("extra", "next", 3, 200),
    ]


class ReplayClaudeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "project").mkdir()
        self.path = self.root / "project" / "demo.jsonl"
        self.anchor = dict(client="claude", case_id="test", session_id="demo", anchor_id="answer",
                           boundary_id="compact", prior_in_turn=0, before_input=112, after_input=52)

    def read(self, rows):
        for index, row in enumerate(rows):
            row.setdefault("timestamp", f"2026-01-01T00:00:{index:02d}Z")
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return recover(self.root, [self.anchor])["test"]

    def test_recover_filters_branch_injections_and_repeated_usage(self):
        rows = _sample()
        rows[5].update(cwd="/synthetic", gitBranch="HEAD")
        result = self.read(rows)
        self.assertTrue(result["ordered"] and result["next_user_found"] and result["turn_complete"])
        self.assertEqual(result["_history"], ["Use concise examples."])
        self.assertEqual(result["_prompt"], "Continue.")
        self.assertEqual(result["_summary"], "An existing summary.")
        self.assertEqual(result["native_requests"], 1)
        self.assertEqual(result["native_usage"]["total"], 57)
        self.assertIsNone(result["compact_usage"])
        self.assertIsNone(result["_commit"])
        self.assertEqual(result["tool_calls"], 0)
        output = json.dumps({k: v for k, v in result.items() if not k.startswith("_")})
        for phrase in ("Continue.", "concise examples", "existing summary", "/synthetic"):
            self.assertNotIn(phrase, output)

    def test_reject_broken_chain_duplicated_id_and_wrong_source(self):
        for case in ("detached", "duplicate", "wrong_session", "reverse", "mismatch", "meta"):
            with self.subTest(case=case):
                rows = _sample()
                if case == "detached":
                    rows[5]["parentUuid"] = "other"
                elif case == "duplicate":
                    rows.append(rows[6].copy())
                elif case == "wrong_session":
                    rows[6]["sessionId"] = "different"
                elif case == "reverse":
                    rows[6], rows[3] = rows[3], rows[6]
                elif case == "mismatch":
                    rows[6]["compactMetadata"]["runningTurnSends"]["openerUuid"] = "other"
                else:
                    rows[5]["isMeta"] = True
                self.assertFalse(self.read(rows)["ordered"])

    def test_manual_compact_after_finished_turn_never_claims_next_user_input(self):
        rows = _sample()
        del rows[5]
        rows[5]["compactMetadata"]["trigger"] = "manual"
        report = self.read(rows)
        self.assertFalse(report["next_user_found"])
        self.assertFalse(report["ordered"])
        self.assertIn("no_user_before_compaction", report["warnings"])
        self.assertIn("non_auto_compaction", report["warnings"])

    def test_prior_compact_recovered_by_tail_without_crossing_unrelated_branch(self):
        rows = _sample()
        rows[2] = _event("meta", None, "system", subtype="compact_boundary",
                         logicalParentUuid="missing", compactMetadata={"preservedSegment": {"tailUuid": "prior"}})
        rows[5]["gitCommit"] = "a" * 40
        report = self.read(rows)
        self.assertEqual(report["_history"], ["Use concise examples."])
        self.assertIn("retained_segment_history", report["warnings"])
        self.assertEqual(report["_commit"], "a" * 40)

    def test_queued_human_command_and_dependencies(self):
        rows = _sample()
        rows[9]["message"].update(stop_reason="tool_use", content=[
            {"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "curl example.invalid"}},
            {"type": "tool_use", "id": "y", "name": "Agent"},
            {"type": "tool_use", "id": "z", "name": "mcp__browser"},
        ])
        rows[10] = _answer("last", "queued", 3, 90)
        rows.insert(10, _event("queued", "thought", "attachment",
                               attachment=dict(type="queued_command", prompt="Another requirement.",
                                               origin={"kind": "human"})))
        report = self.read(rows)
        self.assertIn("queued_human_input", report["warnings"])
        self.assertEqual(report["user_messages"], 2)
        self.assertEqual(report["_prompt"], "Continue.")
        self.assertEqual(report["dependencies"], ["external", "filesystem", "gui", "network", "subagent"])
        self.assertEqual(report["native_requests"], 2)
        self.assertEqual(report["native_usage"]["total"], 164)

    def test_incomplete_usage_or_answer(self):
        rows = _sample()[:10]
        rows[-1]["message"].update(stop_reason="tool_use", usage=None)
        report = self.read(rows)
        self.assertFalse(report["turn_complete"])
        self.assertIsNone(report["native_usage"])
        self.assertIn("usage_mismatch", report["warnings"])

    def test_unrelated_post_compact_branch_cannot_inflate_cost(self):
        rows = _sample()
        rows.insert(10, _answer("unrelated", "other", 9, 4000))
        report = self.read(rows)
        self.assertFalse(report["ordered"])
        self.assertIn("turn_mismatch", report["warnings"])
        self.assertEqual(report["native_usage"]["total"], 57)

    def test_user_already_answered_before_compaction(self):
        rows = _sample()
        rows.insert(6, _answer("already", "human", 8, 25))
        rows[7]["logicalParentUuid"] = "already"
        self.assertFalse(self.read(rows)["ordered"])

    def snapshot(self, names):
        rows = _sample()
        tracked = {f"old-{i}": {"backupFileName": name, "realParentDir": "/untrusted"}
                   for i, name in enumerate(names)}
        snapshot = dict(type="file-history-snapshot", messageId="human",
                        snapshot=dict(messageId="human", trackedFileBackups=tracked))
        rows.insert(6, snapshot)
        # A later update of the same snapshot cannot change the earlier cut.
        rows.append(dict(snapshot, snapshot=dict(messageId="human", trackedFileBackups={})))
        return self.read(rows)

    def backup_report(self, folder):
        report = recover(self.root, [self.anchor], file_history_root=folder)["test"]
        return (report["backup_files_found"], report["backup_files_missing"], report["backup_unrecorded"])

    def test_backups_are_opt_in_no_home_or_sibling_fallback(self):
        with patch("handoff_eval.replay_claude._backup_counts") as check:
            result = self.snapshot(["example@v1", None])
        check.assert_not_called()
        self.assertEqual(result["tracked_files"], 2)
        self.assertFalse(any(k.startswith("backup_") for k in result))
        self.assertNotIn("example@v1", json.dumps(result))
        self.assertNotIn("/untrusted", json.dumps(result))
        self.assertEqual(self.backup_report(self.root / "missing"), (0, 1, 1))

    @unittest.skipUnless(os.name == "posix", "requires descriptor-relative stat")
    def test_snapshot_counts_regular_named_files_absent_files_and_null_separately(self):
        folder = self.root.resolve() / "file-history"
        session = folder / "demo"
        session.mkdir(parents=True)
        (session / "example@v1").touch()
        (session / "not-a-file").mkdir()
        self.snapshot(["example@v1", "missing@v1", None, "not-a-file"])
        self.assertEqual(self.backup_report(folder), (1, 2, 1))
        self.snapshot([None, None])
        self.assertEqual(self.backup_report(folder), (0, 0, 2))
        self.snapshot([])
        self.assertEqual(self.backup_report(folder), (0, 0, 0))

    @unittest.skipUnless(os.name == "posix", "requires directory symlinks")
    def test_backup_links_and_multi_component_names_cannot_escape(self):
        folder = self.root.resolve() / "file-history"
        session = folder / "demo"
        session.mkdir(parents=True)
        secret = folder / "outside"
        secret.touch()
        (session / "link").symlink_to(secret)
        (session / "nested").mkdir()
        (session / "nested" / "child").touch()
        self.snapshot(["link", "../outside", str(secret), "nested/child", "a\\b", None])
        self.assertEqual(self.backup_report(folder), (0, 5, 1))
        self.snapshot(["example"])
        (session / "example").touch()
        alias = self.root.resolve() / "alias"
        alias.symlink_to(folder)
        self.assertEqual(self.backup_report(alias), (0, 1, 0))
        redirected = self.root.resolve() / "redirected"
        redirected.mkdir()
        (redirected / "demo").symlink_to(session)
        self.assertEqual(self.backup_report(redirected), (0, 1, 0))

    def test_symlink_and_untrusted_session_name(self):
        self.path.symlink_to(self.root / "missing")
        report = recover(self.root, [self.anchor])["test"]
        self.assertIn("missing_session", report["warnings"])
        self.anchor["session_id"] = "../../untrusted"
        self.assertFalse(recover(self.root, [self.anchor])["test"]["ordered"])


if __name__ == "__main__":
    unittest.main()
