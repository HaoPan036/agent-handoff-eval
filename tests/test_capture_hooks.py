"""Exercise registration only in private synthetic client homes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture_hooks as hooks


@unittest.skipUnless(os.name == "posix", "POSIX configuration")
class HookConfigurationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.paths = {
            "codex": self.root / "codex" / "hooks.json",
            "claude": self.root / "claude" / "settings.json",
        }
        self.commands = {name: "python3 'demo path/entry.py' " + name for name in self.paths}
        self.claude = self.paths["claude"]
        self.codex = self.paths["codex"]
        for path in self.paths.values():
            path.parent.mkdir()
        self.group = {"hooks": [{"type": "command", "command": "unrelated"}]}
        self.existing = {
            "env": {"UNRELATED": "sensitive-marker"},
            "hooks": {"PreCompact": [self.group], "SessionStart": [self.group]},
        }
        self.claude.write_text(json.dumps(self.existing))

    def configure(self, remove=False):
        return hooks.configure(self.paths, self.commands, self.state, remove=remove)

    def test_idempotent_registration_and_exact_removal(self):
        self.assertFalse(hooks.registered(self.codex, self.commands["codex"]))
        self.assertEqual(self.configure(), dict(codex="installed", claude="installed"))
        installed = {}
        for name, path in self.paths.items():
            self.assertTrue(hooks.registered(path, self.commands[name]))
            installed[name] = path.stat().st_ino
            group = json.loads(path.read_text())["hooks"]["PreCompact"][-1]
            self.assertEqual(group, {"hooks": [{"type": "command", "command": self.commands[name],
                                                "timeout": 8}]})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(list(self.state.iterdir())), 2)
        for path in self.state.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("sensitive-marker", path.read_text())
            self.assertNotIn("entry.py", path.read_text())
        self.assertEqual(set(self.configure().values()), {"already_registered"})
        self.assertEqual({name: path.stat().st_ino for name, path in self.paths.items()}, installed)
        self.assertEqual(set(self.configure(remove=True).values()), {"removed"})
        self.assertFalse(self.codex.exists())
        self.assertEqual(json.loads(self.claude.read_text()), self.existing)
        self.assertEqual(set(self.configure(remove=True).values()), {"not_registered"})
        self.assertFalse(list(self.state.iterdir()))

    def test_no_ownership_of_preexisting_identical_hook(self):
        self.configure()
        for rcpt in self.state.iterdir():
            rcpt.unlink()
        old = [p.read_bytes() for p in self.paths.values()]
        self.assertEqual(set(self.configure().values()), {"already_registered"})
        self.assertEqual(set(self.configure(remove=True).values()), {"preserved"})
        self.assertEqual(old, [p.read_bytes() for p in self.paths.values()])

    def test_preserve_later_edits_and_empty_containers(self):
        self.codex.write_text('{"hooks":{"PreCompact":[]}}')
        self.configure()
        settings = json.loads(self.claude.read_text())
        settings["hooks"]["Stop"] = [self.group]
        self.claude.write_text(json.dumps(settings))
        self.configure(remove=True)
        self.assertEqual(json.loads(self.codex.read_text()), {"hooks": {"PreCompact": []}})
        self.assertEqual(json.loads(self.claude.read_text())["hooks"]["Stop"], [self.group])

    def test_leave_customized_group_untouched(self):
        self.configure()
        cfg = json.loads(self.codex.read_text())
        cfg["hooks"]["PreCompact"][0]["matcher"] = "manual"
        self.codex.write_text(json.dumps(cfg))
        self.assertEqual(self.configure()["codex"], "preserved")
        self.assertFalse(hooks.registered(self.codex, self.commands["codex"]))
        self.assertEqual(self.configure(remove=True)["codex"], "preserved")
        self.assertEqual(json.loads(self.codex.read_text()), cfg)

    def test_fail_closed_on_invalid_config_without_disclosing_content(self):
        for text in ('{"private-marker"', '{"hooks":{},"hooks":{}}', "[]", '{"hooks":null}',
                     '{"hooks":{"PreCompact":{}}}', '{"hooks":{"PreCompact":[{"hooks":4}]}}',
                     '{"param":NaN}'):
            with self.subTest(text=text):
                self.claude.write_text(text)
                with self.assertRaises(ValueError) as exc:
                    self.configure()
                self.assertNotIn("private-marker", str(exc.exception))
                self.assertFalse(hooks.registered(self.claude, self.commands["claude"]))
                self.assertFalse(self.codex.exists())
                self.assertEqual(self.claude.read_text(), text)

    def test_refuse_symlink_files_directories_and_hardlinks(self):
        old = self.claude.read_bytes()
        self.codex.symlink_to(self.claude)
        with self.assertRaises(ValueError):
            self.configure()
        self.assertFalse(hooks.registered(self.codex, self.commands["codex"]))
        self.codex.unlink()
        os.link(self.claude, self.codex)
        with self.assertRaises(ValueError):
            self.configure()
        self.codex.unlink()
        self.codex.parent.rmdir()
        self.codex.parent.symlink_to(self.claude.parent)
        with self.assertRaises(ValueError):
            self.configure()
        self.assertEqual(self.claude.read_bytes(), old)

    def test_concurrent_external_editor_wins(self):
        old = hooks._replace

        def change_first(path, previous, obj):
            if path == self.codex:
                self.codex.write_text('{"editor":true}')
            return old(path, previous, obj)

        with patch.object(hooks, "_replace", side_effect=change_first):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.configure()
        self.assertEqual(json.loads(self.codex.read_text()), {"editor": True})
        self.assertEqual(list(self.codex.parent.iterdir()), [self.codex])
        self.assertFalse(list(self.state.iterdir()))

    def test_busy_lock_leaves_both_configs_untouched(self):
        with hooks._lock(self.state):
            with self.assertRaises(ValueError):
                self.configure()
        self.assertFalse(self.codex.exists())
        self.assertEqual(json.loads(self.claude.read_text()), self.existing)

    def test_linked_ancestor_is_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        self.paths["codex"] = alias / "codex" / "hooks.json"
        with self.assertRaises(ValueError):
            self.configure()
        self.assertFalse(self.codex.exists())

    def test_directory_can_be_shared_by_synthetic_clients(self):
        paths = {name: self.state / path.name for name, path in self.paths.items()}
        self.assertEqual(set(hooks.configure(paths, self.commands, self.state).values()), {"installed"})
        self.assertEqual(set(hooks.configure(paths, self.commands, self.state, remove=True).values()),
                         {"removed"})
        self.assertFalse(list(self.state.iterdir()))
