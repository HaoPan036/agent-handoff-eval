"""Runtime swaps with synthetic homes and a simulated timer."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from handoff_eval import capture, capture_hooks, capture_store as db
from handoff_eval.cli import parser


@unittest.skipUnless(os.name == "posix", "requires POSIX capture")
class Upgrade(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.store = base / "private"
        self.location = self.store / "config.json"
        self.cx = base / "codex/hooks.json"
        self.cc = base / "claude/settings.json"
        self.cx.parent.mkdir()
        self.cc.parent.mkdir()
        self.original = {"hooks": {"PreCompact": [{"hooks": [{"command": "untouched"}]}]}, "theme": "light"}
        self.cc.write_text(json.dumps(self.original))
        repo = base / "repo"
        repo.mkdir()
        files = capture._runtime_files(Path(capture.__file__).parent)
        files["handoff_eval/__init__.py"] += b"\n# earlier version\n"
        with patch.dict(os.environ, CODEX_HOME=str(self.cx.parent), CLAUDE_CONFIG_DIR=str(self.cc.parent)), \
                patch.object(capture, "_runtime_files", return_value=files):
            self.cli("install", "--workspace-root", repo, "--exclude", repo / "private")
        self.before = db.read(self.location)

    def cli(self, *args):
        return capture.run(parser().parse_args(["capture", "--store", str(self.store), *map(str, args)]))

    def snapshot(self):
        return {p: p.read_bytes() for p in (self.cx, self.cc, self.location, *self.store.glob("hook-*.json"))}

    def test_swap_preserves_scope_pause_baseline_cursor_samples_and_other_hooks(self):
        self.cli("pause")
        cursor = self.store / "cursor/cursor.json"
        cursor.write_bytes(b'{"synthetic":{}}')
        fixture = self.store / "samples/preserved"
        fixture.write_bytes(b"sample")
        result = self.cli("upgrade")
        self.assertEqual(result["status"], "upgraded")
        self.assertTrue(result["paused"])
        new = db.read(self.location)
        self.assertNotEqual(self.before["argv"], new["argv"])
        self.assertEqual(dict(new, argv=self.before["argv"]), self.before)
        self.assertEqual(cursor.read_bytes(), b'{"synthetic":{}}')
        self.assertEqual(fixture.read_bytes(), b"sample")
        status = self.cli("status")
        self.assertEqual(result["runtime"], status["runtime"])
        self.assertEqual(status["registered"], {"codex": True, "claude": True})
        before = self.snapshot()
        self.assertEqual(self.cli("upgrade")["status"], "already_current")
        self.assertEqual(self.snapshot(), before)
        self.cli("uninstall")
        self.assertEqual(db.read(self.cc), self.original)
        self.assertFalse(self.cx.exists())

    def test_timer_replaced_and_unmodified_on_repeat(self):
        db.save(self.location, dict(self.before, watch=True))
        with patch.object(capture.capture_launch, "loaded", return_value=True), \
                patch.object(capture.capture_launch, "enable") as enable, \
                patch.object(capture.capture_launch, "disable") as disable:
            self.cli("upgrade")
            self.cli("upgrade")
        journal = (self.store / "capture-events.jsonl").read_text().splitlines()
        upgrades = [json.loads(line) for line in journal if json.loads(line)["event"] == "upgrade"]
        self.assertEqual([row["outcome"] for row in upgrades], ["upgraded"])
        disable.assert_called_once_with(self.store, self.before["argv"] + ["poll"])
        enable.assert_called_once_with(self.store, db.read(self.location)["argv"] + ["poll"])

    def test_timer_failure_restores_commands_receipts_and_old_timer(self):
        db.save(self.location, dict(self.before, watch=True))
        before = self.snapshot()
        with patch.object(capture.capture_launch, "loaded", return_value=True), \
                patch.object(capture.capture_launch, "disable") as disable, \
                patch.object(capture.capture_launch, "enable", side_effect=[ValueError("offline"), None]) as enable:
            with self.assertRaisesRegex(ValueError, "offline"):
                self.cli("upgrade")
        self.assertEqual(enable.call_args_list[-1], call(self.store, self.before["argv"] + ["poll"]))
        self.assertEqual(disable.call_args_list[-1], enable.call_args_list[0])
        self.assertEqual(self.snapshot(), before)

    def test_config_failure_rolls_back_both_clients_and_timer(self):
        db.save(self.location, dict(self.before, watch=True))
        before = self.snapshot()
        with patch.object(capture.capture_launch, "loaded", return_value=True), \
                patch.object(capture.capture_launch, "disable") as disable, \
                patch.object(capture.capture_launch, "enable") as enable, \
                patch.object(db, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.cli("upgrade")
        self.assertEqual(enable.call_args_list[-1], call(self.store, self.before["argv"] + ["poll"]))
        self.assertEqual(disable.call_args_list[-1], enable.call_args_list[0])
        self.assertEqual(self.snapshot(), before)

    def test_tampered_runtime_cannot_be_registered_during_rollback(self):
        runtime = Path(self.before["argv"][4]).parent
        (runtime / "handoff_eval" / "unexpected.so").touch()
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "original runtime"):
            self.cli("upgrade")
        self.assertEqual(self.snapshot(), before)

    def test_second_client_write_failure_rolls_back_first(self):
        before = self.snapshot()
        original = capture_hooks._replace

        def fail(path, previous, obj):
            if path == self.cc:
                raise OSError("test")
            return original(path, previous, obj)

        with patch.object(capture_hooks, "_replace", side_effect=fail), self.assertRaises(OSError):
            self.cli("upgrade")
        self.assertEqual(self.snapshot(), before)

    def test_changed_hook_or_foreign_executable_rejected(self):
        data = db.read(self.cc)
        data["hooks"]["PreCompact"][-1]["hooks"][0]["timeout"] = 9
        db.save(self.cc, data)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "hook changed"):
            self.cli("upgrade")
        self.assertEqual(self.snapshot(), before)
        self.before["argv"][0] = "/not-python"
        db.save(self.location, dict(self.before, watch=True))
        with patch.object(capture.capture_launch, "enable") as enable, self.assertRaises(ValueError):
            self.cli("upgrade")
        enable.assert_not_called()
