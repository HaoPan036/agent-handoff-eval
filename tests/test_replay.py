"""Offline plan inspection using synthetic anchors and in-memory recovery fixtures."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import planning, replay


def anchor(session="private-session", client="codex"):
    return planning._private_index(dict(
        client=client, session_id=session, anchor_id="private-turn", boundary_id="private-cut",
        prior_in_turn=0, timestamp="2026-01-01T00:00:02Z", model="private-model",
    ))


def recovered(**changes):
    data = dict(
        anchor_found=True, boundary_found=True, ordered=True, next_user_found=True,
        turn_complete=True, summary_available=True, user_messages=1, attachments=0,
        native_requests=1, native_usage={"total": 100}, compact_usage={"total": 200},
        model="private-model", warnings=[], dependencies=[], tool_calls=0,
        _history=["private-history"], _prompt="private-prompt", _summary="private-summary",
        _cwd="/private-project", _commit="fabcd1234",
    )
    data.update(changes)
    return data


class ReplayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.plan = self.root / "anchors.jsonl"
        self.roots = {"codex": self.root, "claude": self.root}
        self.snapshots = self.root / "snapshots"

    def write(self, *rows):
        self.plan.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def inspect(self, *samples, **options):
        self.write(*(a for a, _ in samples))
        results = {a["case_id"]: item for a, item in samples}

        def recover(root, rows):
            self.assertEqual(root, self.root)
            self.assertEqual(len({row["client"] for row in rows}), 1)
            return {row["case_id"]: results[row["case_id"]] for row in rows}

        with patch.object(replay.replay_codex, "recover", recover), \
                patch.object(replay.replay_claude, "recover", recover):
            return replay.inspect_plan(self.plan, self.roots, **options)

    def test_counts_verified_turns_and_separate_metering_coverage(self):
        result = self.inspect(
            (anchor("one", "claude"), recovered(compact_usage=None, trigger="auto")),
            (anchor("two"), recovered(ordered=False, native_usage={"total": 60000})),
            (anchor("three"), recovered(turn_complete=False, native_usage=None)),
            (anchor("four"), recovered(tool_calls=1, dependencies=["filesystem"])),
            (anchor("five", "claude"), recovered(user_messages=2, compact_usage=None)),
        )
        self.assertEqual(result["kind"], "replay")
        self.assertEqual([c["status"] for c in result["cases"]],
                         ["text_candidate", "unverified", "interrupted", "needs_environment", "needs_review"])
        summary = result["summary"]
        self.assertEqual((summary["cases"], summary["verified"], summary["new_tokens"]), (5, 4, 0))
        self.assertEqual(summary["native_usage"], {"n": 3, "total": 300})
        self.assertEqual(summary["compact_usage"], {"n": 2, "total": 400})
        self.assertEqual(sum(summary["statuses"].values()), 5)
        self.assertEqual(result["cases"][0]["trigger"], "auto")
        self.assertEqual(result["cases"][1]["snapshot"]["status"], "not_checked")
        self.assertEqual(list(self.root.iterdir()), [self.plan])

    def test_private_fields_and_unrecognized_strings_never_reach_public_output(self):
        data = recovered(warnings=["partial_history", "private-warning"],
                         native_usage={"total": 42, "secret": "private-body"},
                         dependencies=["private-dependency"], extra="private-data",
                         trigger="private-trigger")
        result = self.inspect((anchor(), data))
        public = json.dumps(result)
        self.assertNotIn("private-", public)
        self.assertNotIn("fabcd1234", public)
        case, = result["cases"]
        self.assertEqual(case["status"], "needs_review")
        self.assertEqual(case["history_messages"], 1)
        self.assertEqual(case["prompt_chars"], len("private-prompt"))
        self.assertEqual(case["native_usage"], {"total": 42})
        self.assertEqual(case["warnings"], ["other_warning", "partial_history"])

    def test_missing_evidence_excludes_cost_and_skips_snapshot(self):
        for change in (dict(anchor_found=False), dict(boundary_found=False), dict(next_user_found=False),
                       dict(_prompt=" "), dict(warnings=["timestamp_mismatch"])):
            with self.subTest(change=change), patch.object(replay, "inspect_snapshot") as inspect:
                result = self.inspect((anchor(), recovered(**change)),
                                      trusted_root=self.root, snapshots=self.snapshots)
                self.assertFalse(result["cases"][0]["verified"])
                self.assertEqual(result["summary"]["native_usage"], {"n": 0, "total": None})
                self.assertEqual(result["summary"]["compact_usage"], {"n": 0, "total": None})
                inspect.assert_not_called()
                self.assertFalse(self.snapshots.exists())

    def test_review_and_environment_are_conservative(self):
        for change in (dict(attachments=1), dict(warnings=["unattributed_user"]),
                       dict(warnings=["multiple_compactions"])):
            case, = self.inspect((anchor(), recovered(**change)))["cases"]
            self.assertTrue(case["verified"])
            self.assertEqual(case["status"], "needs_review")
        for change in (dict(tracked_files=1), dict(dependencies=["gui"]), dict(tool_calls=1)):
            case, = self.inspect((anchor(), recovered(**change)))["cases"]
            self.assertEqual(case["status"], "needs_environment")

    def test_malformed_or_repeated_plan_is_rejected_before_recovery(self):
        row = anchor()
        same_session = dict(row, anchor_id="different")
        same_session["case_id"] = planning.key(same_session)
        changes = [dict(case_id="../../private-path"), dict(session_id="../escape"),
                   dict(type="replay_turn"), dict(timestamp=None), dict(prior_in_turn=False),
                   dict(prior_in_turn=1), dict(before_input=-1), dict(client="unknown")]
        invalid = [(), (None,), (row, row), (row, same_session)] + [(dict(row, **c),) for c in changes]
        with patch.object(replay.replay_codex, "recover") as recover:
            for rows in invalid:
                self.write(*rows)
                with self.assertRaises(ValueError) as exc:
                    replay.inspect_plan(self.plan, self.roots)
                self.assertNotIn("private-", str(exc.exception))
            recover.assert_not_called()

    def test_missing_client_history_has_no_default_fallback(self):
        self.write(anchor())
        with patch.object(replay.replay_codex, "recover") as recover:
            result = replay.inspect_plan(self.plan, {})
            recover.assert_not_called()
        self.assertEqual(result["cases"][0]["status"], "unverified")
        self.assertIn("missing_session", result["cases"][0]["warnings"])

    def test_snapshot_destinations_are_opt_in_new_and_outside_git(self):
        sample = anchor(), recovered()
        with self.assertRaises(ValueError):
            self.inspect(sample, snapshots=self.snapshots)
        self.assertFalse(self.snapshots.exists())
        (self.root / ".git").touch()
        with self.assertRaises(ValueError):
            self.inspect(sample, trusted_root=self.root, snapshots=self.snapshots)
        (self.root / ".git").unlink()
        with patch.object(replay, "inspect_snapshot",
                          return_value={"commit_found": True, "available": True, "exported": True}) as inspect:
            second = anchor("other"), recovered(ordered=False)
            report = self.inspect(sample, second, trusted_root=self.root, snapshots=self.snapshots)
            inspect.assert_called_once_with("/private-project", "fabcd1234", trusted_root=self.root,
                                            destination=self.snapshots / sample[0]["case_id"])
            self.assertEqual(report["summary"]["snapshots_exported"], 1)
            self.assertEqual(report["summary"]["commits_found"], 1)
            with self.assertRaises(ValueError):
                self.inspect(sample, trusted_root=self.root, snapshots=self.snapshots)
