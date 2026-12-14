"""Synthetic, incremental compaction discovery."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from handoff_eval import capture_observe as observer


def line(row):
    return (json.dumps(row, ensure_ascii=False) + "\n").encode()


def header(**kwargs):
    return line(dict(type="session_meta", payload={"source": "vscode", "id": "hidden-session", **kwargs}))


COMPACT = line(dict(type="compacted", payload={"message": "private-content"}))
BOUNDARY = line(dict(type="system", subtype="compact_boundary", isSidechain=False))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = root / "cursor"
        self.state.mkdir(mode=0o700)
        self.roots = {"codex": root / "codex", "claude": root / "projects"}
        self.cx = root / "codex/sessions/2026/01/01/private-file.jsonl"
        self.cl = root / "projects/private-project/main.jsonl"
        for p in (self.cx, self.cl):
            p.parent.mkdir(parents=True)
        self.events = []

    def poll(self):
        return observer.poll(self.roots, self.state, lambda *args: self.events.append(args))

    def append(self, path, value):
        with path.open("ab") as f:
            f.write(value)

    def test_baseline_is_private_bounded_and_preserved_across_idle_poll(self):
        self.cx.write_bytes(header() + COMPACT)
        self.cl.write_bytes(BOUNDARY)
        with patch.object(observer, "_scan", side_effect=AssertionError("scanned old file")):
            self.assertEqual(self.poll()["baselined"], 2)
        data = self.state / "cursor.json"
        self.assertEqual(data.stat().st_mode & 0o077, 0)
        for secret in ("hidden-session", "private-content", "private-file", "private-project"):
            self.assertNotIn(secret, data.read_text())
        with patch.object(observer, "_open", side_effect=AssertionError("opened unchanged log")), \
                patch.object(observer, "_save", side_effect=AssertionError("saved unchanged state")):
            self.assertEqual(self.poll()["scanned"], 0)
        self.assertEqual(self.events, [])

    def test_appends_report_exact_byte_offsets_and_ignore_nested_data(self):
        self.cx.write_bytes(header())
        self.cl.write_bytes(b"{}\n")
        self.poll()
        noise = line(dict(type="response_item", other="compacted", content="中"))
        self.append(self.cx, noise + COMPACT + COMPACT)
        self.append(self.cl, BOUNDARY)
        self.assertEqual(self.poll()["emitted"], 3)
        offset = len(header()) + len(noise)
        self.assertEqual(self.events, [("codex", self.cx, offset), ("codex", self.cx, offset + len(COMPACT)),
                                       ("claude", self.cl, 3)])
        self.assertEqual(self.poll()["emitted"], 0)

    def test_new_session_and_partial_row_waits_for_terminator(self):
        self.poll()
        self.cx.write_bytes(header() + COMPACT[:-1])
        self.cl.write_bytes(BOUNDARY[:10])
        self.assertEqual(self.poll()["emitted"], 0)
        self.assertEqual(self.poll()["scanned"], 0)
        self.append(self.cx, COMPACT[-1:])
        self.append(self.cl, BOUNDARY[10:])
        self.assertEqual(self.poll()["emitted"], 2)
        self.assertEqual(self.events[0][-1], len(header()))

    def test_excludes_forks_tools_sidechains_archives_and_links(self):
        self.poll()
        for i, hints in enumerate([dict(source="exec"), dict(source={"subagent": {}}),
                                   dict(agent_path="parent"), dict(parent_thread_id="source"),
                                   dict(forked_from_id="source")]):
            self.cx.with_name(f"child{i}.jsonl").write_bytes(header(**hints) + COMPACT)
        self.cx.with_suffix(".jsonl.zst").write_bytes(header() + COMPACT)
        self.cl.write_bytes(line(dict(type="system", subtype="compact_boundary", isSidechain=True)))
        self.cl.with_name("agent-abc.jsonl").write_bytes(BOUNDARY)
        nested = self.cl.parent / "subagents"
        nested.mkdir()
        (nested / "agent.jsonl").write_bytes(BOUNDARY)
        external = self.state.parent / "outside"
        external.mkdir()
        (external / "log.jsonl").write_bytes(header() + COMPACT)
        self.cx.symlink_to(external / "log.jsonl")
        (self.cx.parent / "fake").symlink_to(external)
        self.assertEqual(self.poll()["emitted"], 0)

    def test_rename_preserves_offset_and_new_segment_starts_at_zero(self):
        self.cx.write_bytes(header() + COMPACT)
        self.poll()
        renamed = self.cx.rename(self.cx.with_name("older.jsonl"))
        self.cx.write_bytes(header() + COMPACT)
        self.assertEqual(self.poll()["emitted"], 1)
        self.assertEqual(self.events[0], ("codex", self.cx, len(header())))
        self.append(renamed, COMPACT)
        self.assertEqual(self.poll()["emitted"], 1)
        self.assertEqual(self.events[1][1], renamed)

    def test_truncation_and_regrowth_between_polls(self):
        self.cl.write_bytes(b'{"example":true}\n')
        self.poll()
        self.cl.write_bytes(BOUNDARY * 2)
        self.assertEqual(self.poll()["emitted"], 2)
        self.cl.write_bytes(BOUNDARY)
        self.assertEqual(self.poll()["emitted"], 1)
        self.assertEqual(self.events[-1][-1], 0)

    def test_cursor_corruption_fails_closed_and_never_follows_symlink(self):
        self.poll()
        self.cl.write_bytes(BOUNDARY)
        cursor = self.state / "cursor.json"
        cursor.write_text("{broken")
        counts = self.poll()
        self.assertEqual((counts["baselined"], counts["errors"], counts["emitted"]), (1, 1, 0))
        cursor.unlink()
        cursor.symlink_to(self.cl)
        with self.assertRaises(ValueError):
            self.poll()
        self.assertEqual(self.cl.read_bytes(), BOUNDARY)

    def test_callback_failure_leaves_offset_pending(self):
        self.poll()
        self.cl.write_bytes(BOUNDARY)
        with self.assertRaisesRegex(OSError, "retry"):
            observer.poll(self.roots, self.state, self.fail_capture)
        self.assertEqual(self.poll()["emitted"], 1)

    @staticmethod
    def fail_capture(*args):
        raise OSError("retry")

    def test_budget_continues_without_another_append(self):
        self.poll()
        self.cl.write_bytes(BOUNDARY * 2)
        with patch.object(observer, "_MAX_BYTES", len(BOUNDARY)):
            counts = self.poll()
        self.assertEqual((counts["emitted"], counts["deferred"]), (1, 1))
        self.assertEqual(self.poll()["emitted"], 1)
        self.assertEqual([e[2] for e in self.events], [0, len(BOUNDARY)])

    def test_huge_line_does_not_block_following_row_or_emit_trailing_fragment(self):
        self.poll()
        self.cl.write_bytes(b"x" * 256 + BOUNDARY + BOUNDARY)
        with patch.object(observer, "_MAX_LINE", 127), patch.object(observer, "_MAX_BYTES", 128):
            self.assertEqual(self.poll()["oversized"], 1)
            self.assertEqual(self.poll()["emitted"], 0)
            self.assertEqual(self.poll()["emitted"], 1)
        self.assertEqual(self.events, [("claude", self.cl, 256 + len(BOUNDARY))])
