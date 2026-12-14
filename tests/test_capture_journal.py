"""Local diagnostics use fake logs and temporary stores only."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture_journal as journal, capture_store as db


@unittest.skipUnless(os.name == "posix", "requires POSIX capture")
class CaptureJournal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.store = db.private(self.base / "store")
        self.current = self.store / "capture-events.jsonl"
        self.previous = self.store / "capture-events.previous.jsonl"
        source = self.base / "codex"
        self.config = dict(enabled=True, roots={"codex": str(source)}, installed_at=db.now(),
                           max_samples=8, max_bytes=1024, workspaces=[])
        db.save(self.store / "config.json", self.config)
        self.file = source / "sessions" / "private-session.jsonl"
        self.file.parent.mkdir(parents=True)
        meta = dict(type="session_meta", payload=dict(source="cli", id="private-session", cwd="/private-work"))
        self.file.write_text(json.dumps(meta) + "\n")
        self.raw = json.dumps(dict(session_id="private-session", transcript_path=str(self.file),
                                   hook_event_name="PreCompact", trigger="auto",
                                   custom_instructions="private-text")).encode()

    def rows(self):
        return [json.loads(line) for line in self.current.read_text().splitlines()]

    def test_hook_to_confirmation_without_idle_or_paused_noise(self):
        db.baseline(self.store, self.config)
        db.hook_event(self.store, self.config, "codex", self.raw)
        with self.file.open("a") as f:
            row = dict(type="compacted", timestamp=db.now(),
                       payload=dict(compaction_response_id="private-id", message="private-summary"))
            f.write(json.dumps(row) + "\n")
        self.assertEqual(db.poll(self.store, self.config)["outcomes"], {"confirmed_pre": 1})
        rows = self.rows()
        self.assertEqual([(r["event"], r["outcome"]) for r in rows], [
            ("baseline", "checked"), ("pre_hook", "started"), ("workspace", "out_of_scope"),
            ("pre_hook", "pending_pre"), ("boundary", "confirmed_pre"), ("poll", "checked"),
        ])
        self.assertEqual(rows[-1]["emitted"], 1)
        self.assertTrue(all(r["time"].endswith("Z") for r in rows))
        self.assertEqual(stat.S_IMODE(self.current.stat().st_mode), 0o600)
        self.assertNotIn("private-", self.current.read_text())
        self.assertNotIn(str(self.base), self.current.read_text())
        db.poll(self.store, self.config)
        (self.store / "paused").touch()
        db.poll(self.store, self.config)
        db.hook_event(self.store, self.config, "codex", self.raw)
        self.assertEqual(self.rows(), rows)

    def test_failures_are_fixed_codes_and_poll_still_retries(self):
        db.hook_event(self.store, self.config, "codex", b"private-junk")
        self.assertEqual(self.rows()[-1]["outcome"], "invalid_event")
        wrong_id = dict(json.loads(self.raw), session_id="private-other")
        db.hook_event(self.store, self.config, "codex", json.dumps(wrong_id).encode())
        self.assertEqual(self.rows()[-1]["outcome"], "session_mismatch")
        with patch.object(db.capture_observe, "poll", side_effect=OSError("private-path")):
            with self.assertRaises(OSError):
                db.poll(self.store, self.config)
        self.assertEqual(self.rows()[-1]["outcome"], "io_error")
        journal.emit(self.store, "poll", "private-text", client="private-user",
                     counts={"files": "private-name", "errors": 3, "private-key": 2})
        self.assertEqual(self.rows()[-1]["outcome"], "unknown")
        self.assertEqual(self.rows()[-1]["errors"], 3)
        self.assertNotIn("private-", self.current.read_text())

    def test_unsafe_or_unwritable_log_does_not_prevent_capture(self):
        target = self.base / "target"
        target.write_text("keep")
        target.chmod(0o600)
        self.current.symlink_to(target)
        db.hook_event(self.store, self.config, "codex", self.raw)
        self.assertEqual(len(list(db.samples(self.store))), 1)
        self.current.unlink()
        os.link(target, self.current)
        journal.emit(self.store, "poll", "checked")
        self.assertEqual(target.read_text(), "keep")
        with patch.object(journal, "_append", side_effect=OSError("disk failure")):
            db.hook_event(self.store, self.config, "codex", self.raw)
        self.assertEqual(db.read(self.store / "last-codex.json")["result"], "duplicate")

    def test_busy_journal_skips_diagnostic_without_occupying_sample_lock(self):
        with db.lock(self.store):
            db.hook_event(self.store, self.config, "codex", self.raw)
        self.assertFalse(self.current.exists())
        self.assertEqual(db.read(self.store / "last-codex.json")["result"], "pending_pre")
        self.assertEqual(len(list(db.samples(self.store))), 1)

    def test_rotation_is_bounded_and_keeps_whole_rows(self):
        with patch.object(journal, "_LIMIT", 250):
            for i in range(15):
                journal.emit(self.store, "poll", "checked", counts={"files": i})
        self.assertEqual(self.rows()[-1]["files"], 14)
        for file in (self.previous, self.current):
            self.assertLessEqual(file.stat().st_size, 250)
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            self.assertTrue(all(json.loads(line)["event"] == "poll" for line in file.read_text().splitlines()))
        self.assertEqual(len(list(self.store.glob("*.jsonl"))), 2)

    def test_concurrent_writers_never_interleave_records(self):
        def write(i):
            journal.emit(self.store, "poll", "checked", counts={"files": i})

        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(write, range(24)))
        values = [row["files"] for row in self.rows()]
        self.assertTrue(values)
        self.assertEqual(len(values), len(set(values)))
        self.assertTrue(set(values).issubset(range(24)))
