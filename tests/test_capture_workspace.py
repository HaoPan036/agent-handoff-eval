"""Exercise private overlays using synthetic files and isolated Git repositories."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture_workspace as ws


GIT = shutil.which("git", path=os.defpath)


@unittest.skipUnless(GIT and os.name == "posix", "requires POSIX and a system Git")
class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.out = self.root / "restore"
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(mode=0o700)
        self.repo.mkdir()
        self.git("init", "--template=", "-q")
        self.src = self.repo / "src"
        self.src.mkdir()
        self.code = self.src / "main.py"
        self.code.write_bytes(b"base")
        (self.src / "staged.py").write_bytes(b"base")
        (self.src / "deleted.py").write_bytes(b"base")
        (self.repo / ".gitignore").write_bytes(b"ignored.py\n")
        self.git("add", ".")
        self.git("commit", "-qm", "demo")

    def git(self, *args):
        env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(
            [GIT, "-c", "user.name=Test", "-c", "user.email=demo@example.org", *args],
            cwd=self.repo, env=env).decode().strip()

    def capture(self):
        return ws.capture(self.src, self.blobs)

    def restore(self, manifest):
        return ws.restore(manifest, self.blobs, self.out, trusted_root=self.repo)

    def test_round_trip_staged_and_unstaged_changes_deletions_and_untracked(self):
        self.code.write_bytes(b"first")
        (self.src / "staged.py").unlink()
        self.git("add", ".")
        self.code.write_bytes(b"second")
        (self.src / "staged.py").write_bytes(b"recreated")
        (self.src / "deleted.py").unlink()
        (self.src / "new file.ts").write_bytes(b"first")
        (self.src / "ignored.py").write_bytes(b"ignore")
        info = self.repo / ".git/info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text("local.py\n")
        (self.src / "local.py").touch()
        index = (self.repo / ".git/index").read_bytes()
        data = self.capture()
        self.assertEqual(data["status"], "ready", data)
        self.assertEqual(data["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual(data["cwd_rel"], "src")
        self.assertEqual(index, (self.repo / ".git/index").read_bytes())
        self.assertEqual(len(data["changes"]), 6)
        self.assertEqual(len(list(self.blobs.iterdir())), 3)
        self.assertEqual(data["bytes"], 20)
        for p in self.blobs.iterdir():
            self.assertEqual(p.stat().st_mode & 0o077, 0)
        self.code.write_bytes(b"later")
        report = self.restore(json.loads(json.dumps(data)))
        self.assertEqual(report["files"], 4)
        self.assertEqual(report["changes"], 6)
        self.assertEqual((self.out / "src/main.py").read_bytes(), b"second")
        self.assertEqual((self.out / "src/staged.py").read_bytes(), b"recreated")
        self.assertEqual((self.out / "src/new file.ts").read_bytes(), b"first")
        self.assertFalse((self.out / "src/deleted.py").exists())
        self.assertFalse((self.out / ".git").exists())
        self.assertFalse((self.out / "src/ignored.py").exists())
        self.assertEqual(self.code.read_bytes(), b"later")

    def test_index_copy_preserves_racy_clean_window(self):
        self.code.write_bytes(b"next")
        self.git("add", ".")
        self.code.write_bytes(b"last")
        write = ws._write
        stamp = (self.repo / ".git/index").stat().st_mtime_ns

        def delayed_copy(path, raw):
            write(path, raw)
            if path.name == "index":
                future = stamp + 10_000_000_000
                os.utime(path, ns=(future, future))

        with patch.object(ws, "_write", delayed_copy):
            report = self.capture()
        self.assertEqual([r["layer"] for r in report["changes"]], ["index", "worktree"])
        self.restore(report)
        self.assertEqual((self.out / "src/main.py").read_bytes(), b"last")

    def test_linked_metadata_requires_explicit_common_trust(self):
        linked = self.root / "linked"
        linked.mkdir()
        marker = linked / ".git"
        git = self.repo / ".git/worktrees/linked"
        git.mkdir(parents=True)
        marker.write_text("gitdir: " + str(git) + "\n")
        (git / "gitdir").write_text(str(marker) + "\n")
        (git / "commondir").write_text("../..\n")
        (git / "HEAD").write_text(self.git("rev-parse", "HEAD") + "\n")
        shutil.copyfile(self.repo / ".git/index", git / "index")
        shutil.copytree(self.repo / "src", linked / "src")
        shutil.copyfile(self.repo / ".gitignore", linked / ".gitignore")
        for trusted in (None, linked, self.repo):
            with self.subTest(trusted=trusted), patch.object(ws, "_read", wraps=ws._read) as read:
                rejected = ws.capture(linked, self.blobs, trusted_root=trusted)
                self.assertEqual(rejected["status"], "unsupported")
                self.assertTrue(all(c.args[0] == marker for c in read.call_args_list))
        allowed = ws.capture(linked, self.blobs, trusted_root=self.root)
        self.assertEqual(allowed["status"], "ready", allowed)
        self.assertEqual(allowed["changes"], [])

    def test_clean_packed_refs_and_existing_target(self):
        self.git("pack-refs", "--all", "--prune")
        data = self.capture()
        self.assertEqual(data["changes"], [])
        self.assertEqual(self.restore(data)["status"], "ready")
        with self.assertRaises(ValueError):
            self.restore(data)
        self.assertEqual((self.out / "src/main.py").read_bytes(), b"base")

    def test_sensitive_unsupported_large_or_binary_data_stays_out(self):
        self.code.write_bytes(b"api_key = 'demo'")
        self.git("add", ".")
        self.code.write_bytes(b"safe")
        for name, content in (("report.csv", b"private"), ("account.py", b"data"),
                              (".env.py", b"no"), ("secrets.ts", b"no"), ("private.md", b"no"),
                              ("large.js", b"y" * (ws._MAX_FILE + 1)), ("binary.py", b"x\0y"),
                              ("other.py", b"-----BEGIN PRIVATE KEY-----")):
            (self.src / name).write_bytes(content)
        data = self.capture()
        self.assertEqual(data["status"], "partial")
        self.assertTrue(data["skipped"])
        self.assertNotIn("account.py", json.dumps(data))
        self.assertNotIn("api_key", json.dumps(data))
        self.assertTrue(all(p.read_bytes() == b"safe" for p in self.blobs.iterdir()))
        with self.assertRaises(ValueError):
            self.restore(data)
        self.assertFalse(self.out.exists())

    def test_stops_at_collection_limits(self):
        self.code.write_bytes(b"limited")
        (self.src / "another.ts").write_bytes(b"limited_more")
        with patch.object(ws, "_MAX_BYTES", 7):
            data = self.capture()
        self.assertEqual(data["status"], "partial")
        self.assertLessEqual(data["bytes"], 7)
        self.assertGreater(data["skipped"]["byte_limit"], 0)

    def test_reject_symlinks_hardlinks_and_nonprivate_destinations(self):
        elsewhere = self.root / "elsewhere.py"
        elsewhere.write_bytes(b"not collected")
        (self.src / "link.py").symlink_to(elsewhere)
        os.link(elsewhere, self.src / "other.py")
        result = self.capture()
        self.assertEqual(result["status"], "partial")
        self.assertFalse(any(self.blobs.iterdir()))
        link = self.root / "redirect"
        link.symlink_to(self.repo, target_is_directory=True)
        self.assertEqual(ws.capture(link, self.blobs)["status"], "unsupported")
        self.assertEqual(ws.capture(self.root, self.blobs)["status"], "not_git")
        self.blobs.chmod(0o755)
        self.assertEqual(self.capture()["status"], "unsupported")

    def test_reject_overlay_tampering_and_untrusted_source(self):
        self.code.write_bytes(b"changed")
        data = self.capture()
        for key, value in (("path", "../escape.py"), ("path", ".git/post-commit.py"),
                           ("path", "/escape.py"), ("sha256", "../escape"),
                           ("mode", "120000"), ("bytes", -1), ("layer", "extra")):
            unsafe = deepcopy(data)
            unsafe["changes"][0][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.restore(unsafe)
            self.assertFalse(self.out.exists())
        with self.assertRaises(ValueError):
            ws.restore(data, self.blobs, self.out, trusted_root=self.blobs)
        blob = next(self.blobs.iterdir())
        blob.write_bytes(b"tamper!")
        with self.assertRaises(ValueError):
            self.restore(data)
        self.assertFalse(self.out.exists())

    def test_reject_linked_or_missing_blobs(self):
        self.code.write_bytes(b"changed")
        data = self.capture()
        blob = next(self.blobs.iterdir())
        blob.unlink()
        with self.assertRaises(ValueError):
            self.restore(data)
        blob.symlink_to(self.code)
        with self.assertRaises(ValueError):
            self.restore(data)
        self.assertFalse(self.out.exists())

    def test_foreign_git_config_and_environment_never_run(self):
        flag = self.root / "ran"
        self.git("config", "core.fsmonitor", "touch " + str(flag))
        self.git("config", "filter.probe.clean", "touch " + str(flag))
        (self.repo / ".gitattributes").write_bytes(b"*.py filter=probe\n")
        self.code.write_bytes(b"after")
        with patch.dict(os.environ, {"GIT_DIR": str(self.root), "GIT_CONFIG_GLOBAL":
                        str(self.repo / ".git/config"), "PATH": str(self.root)}):
            data = self.capture()
        self.assertFalse(flag.exists())
        self.assertEqual(data["status"], "partial")
        self.assertEqual(next(self.blobs.iterdir()).read_bytes(), b"after")

    def test_changed_head_is_not_accepted(self):
        with patch.object(ws, "_head", side_effect=[self.git("rev-parse", "HEAD"), "f" * 40]):
            report = self.capture()
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["skipped"]["repository_changed"], 1)

    def test_ignored_index_flags_are_reported_as_incomplete(self):
        self.git("update-index", "--assume-unchanged", "src/main.py")
        self.code.write_bytes(b"would disappear")
        data = self.capture()
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["skipped"]["special_index"], 1)

    def test_reject_staged_blob_symlink(self):
        self.code.write_bytes(b"staged")
        self.git("add", ".")
        oid = self.git("rev-parse", ":src/main.py")
        obj = self.repo / ".git/objects" / oid[:2] / oid[2:]
        target = self.root / "outside"
        obj.rename(target)
        obj.symlink_to(target)
        self.assertNotEqual(self.capture()["status"], "ready")
        self.assertFalse(any(self.blobs.iterdir()))

    def test_reject_symlinked_git_metadata_and_unborn_repository(self):
        marker = self.repo / ".git"
        target = self.root / "elsewhere"
        marker.rename(target)
        marker.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.capture()["status"], "unsupported")
        marker.unlink()
        self.git("init", "-q", "--template=")
        data = self.capture()
        self.assertEqual(data["status"], "unsupported")
        self.assertEqual(data["skipped"]["no_commit"], 1)
        self.assertFalse(any(self.blobs.iterdir()))

    def test_timeout_is_not_a_complete_capture(self):
        with patch.object(ws, "_TIMEOUT", 0):
            self.assertEqual(self.capture()["status"], "timeout")
