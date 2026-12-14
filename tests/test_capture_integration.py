"""Launch installed commands on two synthetic native histories. No model or real home."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture, capture_store
from handoff_eval.cli import parser

PROJECT = Path(__file__).resolve().parents[1]
EXAMPLE = PROJECT / "examples" / "history"


@unittest.skipUnless(os.name == "posix" and shutil.which("git"), "requires POSIX and Git")
class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.store = self.base / "captures here"
        self.codex, self.claude = self.base / "cx", self.base / "cc"
        self.codex.mkdir()
        self.claude.mkdir()
        self.settings = self.claude / "settings.json"
        self.initial = {"misc": "stay", "hooks": {"Stop": []}}
        self.settings.write_text(json.dumps(self.initial))
        self.env = dict(HOME=str(self.base), CODEX_HOME=str(self.codex), CLAUDE_CONFIG_DIR=str(self.claude),
                        PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.repo = self.base / "work" / "project"
        self.repo.mkdir(parents=True)
        self.git("init", "-q")
        self.file = self.repo / "demo.py"
        self.file.write_text("value = 1\n")
        self.git("add", "demo.py")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "demo")
        self.file.write_text("value = 2\n")
        self.git("add", "demo.py")
        self.file.write_text("value = 3\n")
        self.install = ("install", "--workspace-root", self.repo.parent)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, check=True)

    def cli(self, *args, rc=0):
        run = subprocess.run([sys.executable, "-B", str(PROJECT / "run.py"), "capture",
                              "--store", self.store, *args], cwd=self.base, env=self.env,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, rc, run.stderr)
        if not rc:
            return json.loads(run.stdout)

    def invoke(self, client, event):
        file = self.settings if client == "claude" else self.codex / "hooks.json"
        command = json.loads(file.read_text())["hooks"]["PreCompact"][-1]["hooks"][0]["command"]
        run = subprocess.run(shlex.split(command), cwd=self.repo, env=self.env, text=True, timeout=15,
                             input=json.dumps(event), capture_output=True)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))

    def split(self, client):
        source = sorted((EXAMPLE / client).rglob("*.jsonl"))[0]
        rows = list(map(json.loads, source.read_text().splitlines()))
        if client == "codex":
            rows = rows[:17] + rows[-1:]
            file = self.codex / "sessions" / source.name
            sid, index = "demo-thread", 12
            rows[0]["payload"]["cwd"] = str(self.repo)
        else:
            file = self.claude / "projects" / "example" / source.name
            sid, index = file.stem, 3
            for row in rows:
                row.update(sessionId=sid, cwd=str(self.repo))
        ref = datetime.now(timezone.utc)
        for i, row in enumerate(rows):
            row["timestamp"] = (ref + timedelta(milliseconds=i)).isoformat()
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps(row) + "\n" for row in rows[:index]))
        return (dict(session_id=sid, transcript_path=str(file), cwd=str(self.repo),
                     hook_event_name="PreCompact", trigger="auto", custom_instructions="never record this"),
                "".join(json.dumps(row) + "\n" for row in rows[index:]))

    @staticmethod
    def finish(event, rest):
        with Path(event["transcript_path"]).open("a") as f:
            f.write(rest)

    def test_install_confirm_plan_restore_uninstall(self):
        self.assertEqual(self.cli(*self.install)["status"], "installed")
        self.assertEqual(self.cli(*self.install)["status"], "already_installed")
        for client in ("codex", "claude"):
            event, rest = self.split(client)
            self.invoke(client, event)
            self.invoke(client, event)
            self.finish(event, rest)
        self.assertEqual(self.cli("status")["samples"], {"pending_pre": 2})
        self.file.write_text("value = 999\n")
        self.assertEqual(self.cli("poll")["outcomes"], {"confirmed_pre": 2})
        self.assertEqual(self.cli("poll")["outcomes"], {})
        counts = self.cli("report")["clients"]
        for row in counts.values():
            self.assertEqual(row["confirmed_with_ready_workspace"], 1)
            self.assertEqual(row["pre_hook_share"], 1)
        result = self.cli("list")["samples"]
        self.assertEqual(len(result), 2)
        self.assertNotIn(str(self.base), json.dumps(result))
        for row in result:
            self.assertEqual(row["workspace"], "ready")
            self.assertEqual(row["status"], "confirmed_pre")
            self.assertEqual(row["changes"], 2)
            check = self.cli("verify", row["id"])
            self.assertTrue(check["overlay_verified"] and check["prefix_verified"])
            copy = self.base / row["id"]
            self.cli("restore", row["id"], "--trusted-root", self.repo, "--to", copy)
            self.assertEqual((copy / "demo.py").read_text(), "value = 3\n")
            self.assertEqual(self.file.read_text(), "value = 999\n")
            self.assertFalse((copy / ".git").exists())
            record = (self.store / "samples" / row["id"] / "sample.json").read_text()
            for value in ("never record this", "demo task", "Write the review now."):
                self.assertNotIn(value, record)
        plan = self.base / "bundle"
        exported = self.cli("plan", "--private-dir", plan)
        self.assertEqual(exported["cases"], 2)
        audit = json.loads((plan / "audit.json").read_text())
        self.assertEqual(exported["audit"], audit["summary"])
        self.assertEqual(audit["summary"]["sessions"], 2)
        self.assertEqual({c["request_total"] for c in audit["cases"]}, {3280, 1332})
        self.assertIn('"event": "finished"', (plan / "events.jsonl").read_text())
        self.assertEqual(set(json.loads((plan / "samples.json").read_text()).values()), {r["id"] for r in result})
        self.cli("uninstall")
        self.assertFalse((self.codex / "hooks.json").exists())
        self.assertEqual(json.loads(self.settings.read_text()), self.initial)
        self.assertEqual(self.cli("status")["status"], "uninstalled")
        self.assertEqual(len(self.cli("list")["samples"]), 2)

    def test_post_only_is_never_eligible(self):
        self.cli("install")
        event, rest = self.split("claude")
        self.finish(event, rest)
        self.assertEqual(self.cli("poll")["outcomes"], {"observed_after": 1})
        sample = self.cli("list")["samples"][0]
        self.assertEqual(sample["workspace"], "out_of_scope")
        self.cli("restore", sample["id"], "--trusted-root", self.repo, "--to", self.base / "copy", rc=2)
        self.cli("plan", "--private-dir", self.base / "bundle", rc=2)
        self.assertFalse((self.base / "copy").exists())

    def test_interrupted_hook_never_claims_a_later_turn(self):
        self.cli("install")
        event, rest = self.split("codex")
        self.invoke("codex", event)
        end = dict(type="event_msg", payload=dict(type="task_complete", turn_id="turn-2"))
        self.finish(event, json.dumps(end) + "\n" + rest)
        self.cli("poll")
        report = self.cli("report")
        stats = report["clients"]["codex"]
        self.assertEqual(stats["pre_hook_share"], 0)
        self.assertEqual(stats["status"], dict(pending_pre=1, observed_after=1))
        self.assertEqual(stats["completed_boundaries"], 1)
        self.assertIsNone(report["clients"]["claude"]["pre_hook_share"])
        self.assertNotIn(str(self.base), json.dumps(report))
        self.assertNotIn("demo-thread", json.dumps(report))

    def test_paused_and_historical_events_are_ignored(self):
        event, rest = self.split("codex")
        self.finish(event, rest)
        self.cli(*self.install)
        self.assertEqual(self.cli("poll")["outcomes"], {})
        self.cli("pause")
        event, rest = self.split("claude")
        self.invoke("claude", event)
        self.finish(event, rest)
        self.assertEqual(self.cli("poll")["status"], "paused")
        self.cli("resume")
        self.assertEqual(self.cli("poll")["outcomes"], {})
        self.assertEqual(self.cli("list")["samples"], [])

    def test_private_subdirectory_excludes_the_whole_git_overlay(self):
        self.cli(*self.install, "--exclude", self.repo / "sensitive")
        event, rest = self.split("codex")
        self.invoke("codex", event)
        sample = self.cli("list")["samples"][0]
        self.assertEqual(sample["workspace"], "excluded")
        self.assertEqual(sample["changes"], 0)

    def test_tamper_and_untrusted_event(self):
        self.cli(*self.install)
        event, rest = self.split("codex")
        self.invoke("codex", dict(event, session_id="mismatch"))
        self.assertEqual(self.cli("list")["samples"], [])
        self.invoke("codex", event)
        self.finish(event, rest)
        self.cli("poll")
        row = self.cli("list")["samples"][0]
        Path(event["transcript_path"]).write_text("changed\n")
        self.assertFalse(self.cli("verify", row["id"])["prefix_verified"])
        self.cli("restore", row["id"], "--trusted-root", self.repo, "--to", self.base / "copy", rc=2)
        self.assertFalse((self.base / "copy").exists())

    def test_timer_is_optional_and_install_failure_rolls_back(self):
        args = parser().parse_args(["capture", "--store", str(self.store), "install", "--watch"])
        with patch.dict(os.environ, self.env), patch.object(capture.sys, "platform", "darwin"), \
                patch.object(capture.capture_launch, "loaded", return_value=False), \
                patch.object(capture.capture_launch, "enable", side_effect=ValueError("timer unavailable")):
            with self.assertRaisesRegex(ValueError, "timer unavailable"):
                capture.run(args)
        self.assertFalse((self.codex / "hooks.json").exists())
        self.assertEqual(json.loads(self.settings.read_text()), self.initial)
        self.assertFalse(capture_store.read(self.store / "config.json")["enabled"])
