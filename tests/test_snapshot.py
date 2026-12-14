"""Snapshot tests use isolated, synthetic local repositories only."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import snapshot


GIT = shutil.which("git", path=os.defpath)


@unittest.skipUnless(GIT, "system Git unavailable")
class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.out = self.root / "export"
        self.repo.mkdir()
        self.git("init", "-q", "--template=")
        (self.repo / "src").mkdir()
        (self.repo / "src/a").write_bytes(b"committed\0bytes")
        (self.repo / "empty").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "synthetic")
        self.sha = self.git("rev-parse", "HEAD")
        self.blob = self.git("rev-parse", "HEAD:src/a")

    def git(self, *args, data=None):
        env = dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(
            [GIT, "-c", "user.name=Demo", "-c", "user.email=demo@example.org", *args],
            cwd=self.repo, env=env, input=data,
        ).decode().strip()

    def inspect(self, commit=None, **options):
        return snapshot.inspect_snapshot(str(self.repo), commit or self.sha,
                                         trusted_root=self.root, **options)

    def test_no_git_or_writes_without_explicit_local_trust(self):
        cases = (
            (None, self.sha, "missing_cwd"),
            (str(self.out), self.sha, "cwd_unavailable"),
            (str(self.root), self.sha, "not_git"),
            (str(self.repo), None, "missing_commit"),
            (str(self.repo), "HEAD", "invalid_commit"),
            (str(self.repo), "a" * 41, "invalid_commit"),
            (str(self.repo), "abcdeff\n", "invalid_commit"),
            (str(self.repo), self.sha, "untrusted"),
        )
        with patch("subprocess.Popen") as process:
            for cwd, sha, expected in cases:
                with self.subTest(expected=expected):
                    report = snapshot.inspect_snapshot(cwd, sha, destination=self.out)
                    self.assertEqual(report["status"], expected)
                    self.assertFalse(report["available"])
            process.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_historical_bytes_only_and_private_permissions(self):
        (self.repo / "src/a").write_text("uncommitted")
        (self.repo / "secret").write_text("untracked")
        self.git("repack", "-ad")
        before = self.git("status", "--porcelain")
        report = snapshot.inspect_snapshot(str(self.repo / "src"), self.sha[:8].upper(),
                                           trusted_root=self.repo, destination=self.out)
        self.assertEqual(report, dict(status="ready", commit_found=True, available=True, files=2,
                                      exported=True, dirty_state_verified=False))
        self.assertEqual((self.out / "src/a").read_bytes(), b"committed\0bytes")
        self.assertEqual((self.out / "empty").read_bytes(), b"")
        self.assertFalse((self.out / "secret").exists())
        self.assertFalse((self.out / ".git").exists())
        self.assertEqual(self.git("status", "--porcelain"), before)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((self.out / "src/a").stat().st_mode), 0o600)

    def test_foreign_configs_and_environment_are_ignored(self):
        config = self.repo / ".git/config"
        config.write_bytes(b"[broken config\n")
        with patch.dict(os.environ, GIT_DIR=str(self.repo), GIT_CONFIG_GLOBAL=str(config),
                        GIT_OBJECT_DIRECTORY=str(self.out), PATH=str(self.repo)):
            report = self.inspect()
        self.assertTrue(report["available"])
        self.assertFalse(report["exported"])
        self.assertEqual(config.read_bytes(), b"[broken config\n")

    def test_preserve_fullwidth_colon_in_chinese_names(self):
        name = "复盘：第一周/任务：继续.md"
        source = self.repo / name
        source.parent.mkdir()
        source.write_bytes(b"demo")
        self.git("add", ".")
        self.git("commit", "-qm", "fullwidth punctuation")
        report = self.inspect(self.git("rev-parse", "HEAD"), destination=self.out)
        self.assertEqual(report["status"], "ready")
        self.assertEqual((self.out / name).read_bytes(), b"demo")

    def test_missing_objects_and_output_redaction(self):
        for sha in ("0" * 40, self.blob):
            report = self.inspect(sha, destination=self.out)
            self.assertEqual(report["status"], "commit_unavailable")
            self.assertFalse(report["commit_found"])
            self.assertNotIn(sha, json.dumps(report))
            self.assertNotIn(str(self.root), json.dumps(report))
            self.assertFalse(self.out.exists())
        with patch("shutil.which", return_value=None):
            self.assertEqual(self.inspect()["status"], "git_unavailable")
        (self.repo / ".git/objects" / self.blob[:2] / self.blob[2:]).unlink()
        partial = self.inspect(destination=self.out)
        self.assertEqual(partial["status"], "unsupported_tree")
        self.assertTrue(partial["commit_found"])
        self.assertFalse(partial["available"])
        self.assertFalse(self.out.exists())

    def test_reject_unsafe_or_partial_trees_and_remove_partial_output(self):
        for entry in (b"120000 link", b"160000 submodule", b"100644 .git", b"100644 ..",
                      b"100644 ../escape", b"100644 x\\y", b"100644 drive:stream",
                      b"100644 A", b"100644 \xff", "100644 Ａ".encode(),
                      "100644 ．．".encode(), "100644 子／项".encode(),
                      "100644 任务:继续.md".encode()):
            with self.subTest(entry=entry):
                blob = bytes.fromhex(self.blob)
                data = b"100644 a\0" + blob + entry + b"\0" + blob
                tree = self.git("hash-object", "--literally", "-t", "tree", "-w", "--stdin", data=data)
                sha = self.git("commit-tree", tree, "-m", "unsupported")
                report = self.inspect(sha, destination=self.out)
                self.assertEqual(report["status"], "unsupported_tree")
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / "escape").exists())

    def test_bound_resources_and_never_overwrite_a_destination(self):
        for limit in ("_MAX_BYTES", "_MAX_OBJECT", "_MAX_ENTRIES"):
            with self.subTest(limit=limit), patch.object(snapshot, limit, 1):
                report = self.inspect(destination=self.out)
                self.assertEqual(report["status"], "too_large")
                self.assertEqual(report["commit_found"], limit == "_MAX_ENTRIES")
                self.assertFalse(report["available"])
                self.assertFalse(self.out.exists())
        self.out.mkdir()
        for target in (self.out, self.repo / "new", self.root / "missing/sub"):
            self.assertEqual(self.inspect(destination=target)["status"], "invalid_destination")
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertFalse((self.repo / "new").exists())

    def test_linked_worktree_needs_both_paths_authorized(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked), self.sha)
        inspect = snapshot.inspect_snapshot
        self.assertEqual(inspect(str(linked), self.sha, trusted_root=linked)["status"], "untrusted")
        self.assertTrue(inspect(str(linked), self.sha, trusted_root=self.root)["available"])
        (linked / "out").symlink_to(self.repo, target_is_directory=True)
        self.assertEqual(inspect(str(linked / "out"), self.sha, trusted_root=linked)["status"],
                         "untrusted")

    def test_reject_object_indirection(self):
        db = self.repo / ".git/objects"
        alternates = db / "info/alternates"
        alternates.write_text("../elsewhere\n")
        self.assertEqual(self.inspect()["status"], "untrusted")
        alternates.unlink()
        path = db / self.blob[:2] / self.blob[2:]
        moved = self.root / "object"
        path.rename(moved)
        path.symlink_to(moved)
        self.assertEqual(self.inspect()["status"], "untrusted")
