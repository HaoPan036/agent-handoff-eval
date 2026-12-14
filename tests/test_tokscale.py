"""Offline contract tests. A synthetic executable sees only the projected rows."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import tokscale


PRIVATE = "private-value"


def event(kind, **fields):
    return dict(type=kind, timestamp="2019-12-29T01:02:03Z", payload=dict(fields, cwd=PRIVATE))


def result(client="codex", **changes):
    row = dict(client=client, input=400, cacheRead=600, cacheWrite=0, output=70,
               reasoning=30, messageCount=1)
    return dict(row, **changes)


class TokscaleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.tool = self.base / "fake tool"
        self.tool.write_text(f"#!{sys.executable} -I\n" + """
import json, os, pathlib, sys
home = pathlib.Path(os.environ['HOME'])
assert sys.argv[1:] == ['--offline', '--home', str(home), 'models',
                       '--group-by', 'client,session,model', '--json']
assert home.samefile(pathlib.Path.cwd())
assert not (home.stat().st_mode & 0o077)
assert 'SECRET_FOR_TEST' not in os.environ
assert all(os.environ[name].startswith(str(home) + '/') for name in
           ('XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'TMPDIR'))
files = list(home.rglob('*.jsonl'))
assert len(files) == 1 and not (files[0].stat().st_mode & 0o077)
text = files[0].read_text()
assert "private-value" not in text and "2019-12-29" not in text
rows = [json.loads(line) for line in text.splitlines()]
assert len({row["timestamp"] for row in rows}) == len(rows)
# Report the projection to the test only, outside the disposable home.
pathlib.Path(__file__).with_suffix('.fixture').write_text(json.dumps([str(home), rows]))
client = 'claude' if '.claude' in files[0].parts else 'codex'
print(json.dumps(dict(entries=[dict(client=client, input=400, cacheRead=600, cacheWrite=0,
                                   output=70, reasoning=30, messageCount=1)])))
""")
        self.tool.chmod(0o700)
        self.usage = dict(input_tokens=1000, output_tokens=100, total_tokens=1100,
                          cached_input_tokens=600, reasoning_output_tokens=30, private=PRIVATE)
        self.record = event("token_usage_record", thread_id=PRIVATE, turn_id=PRIVATE,
                            response_id=PRIVATE, usage=self.usage, model=PRIVATE)

    def projected(self, client, rows):
        with patch.dict(os.environ, {"SECRET_FOR_TEST": PRIVATE}):
            self.assertEqual(tokscale.check(self.tool, client, rows),
                             dict(status="ok", total=1100, requests=1))
        home, projected = json.loads(self.tool.with_suffix(".fixture").read_text())
        self.assertFalse(Path(home).exists())
        return projected

    def test_codex_preserves_only_usage_and_links(self):
        rows = [event("session_meta", id=PRIVATE, source="cli"),
                event("turn_context", turn_id=PRIVATE, model=PRIVATE),
                event("response_item", type="function_call", arguments=PRIVATE),
                event("event_msg", type="user_message", message=PRIVATE),
                event("token_usage_record", thread_id="child", usage=self.usage),
                self.record,
                event("compacted", compaction_response_id=PRIVATE, message=PRIVATE),
                event("event_msg", type="token_count", info=dict(
                    total_token_usage=self.usage, last_token_usage=self.usage, other=PRIVATE)),
                event("event_msg", type="task_complete", turn_id=PRIVATE)]
        clean = self.projected("codex", rows)
        self.assertEqual([x["type"] for x in clean], ["session_meta", "turn_context",
                         "token_usage_record", "compacted", "event_msg", "event_msg"])
        meta, turn, req, compact, count, end = [x["payload"] for x in clean]
        self.assertEqual(req["thread_id"], meta["id"])
        self.assertEqual(turn["turn_id"], end["turn_id"])
        self.assertEqual(req["turn_id"], turn["turn_id"])
        self.assertEqual(req["response_id"], compact["compaction_response_id"])
        self.assertEqual(count["info"]["last_token_usage"], req["usage"])
        self.assertEqual(count["info"]["total_token_usage"], req["usage"])
        self.assertEqual(req["usage"]["reasoning_output_tokens"], 30)
        self.assertIn("private", self.usage)

    def test_claude_preserves_stream_keys_not_prompts_or_sidechains(self):
        usage = dict(input_tokens=350, cache_creation_input_tokens=50,
                     cache_read_input_tokens=600, output_tokens=100, extra=PRIVATE)
        row = dict(type="assistant", requestId=PRIVATE, timestamp="2019-12-29T01:02:03Z",
                   message=dict(id=PRIVATE, usage=usage, content=PRIVATE, model=PRIVATE))
        clean = self.projected("claude", [dict(type="user", message=PRIVATE), row, row,
                                         dict(row, isSidechain=True), dict(row, requestId="r2")])
        self.assertEqual(len(clean), 3)
        self.assertEqual(clean[0]["message"]["id"], clean[1]["message"]["id"])
        self.assertEqual(clean[0]["requestId"], clean[1]["requestId"])
        self.assertNotEqual(clean[0]["requestId"], clean[2]["requestId"])
        self.assertEqual(clean[0]["message"]["usage"]["cache_creation_input_tokens"], 50)

    def test_invalid_paths_and_invalid_usage_do_not_invoke_a_tool(self):
        with patch.object(subprocess, "run") as run:
            for path in (Path("tokscale"), self.base, self.base / "missing"):
                self.assertEqual(tokscale.check(path, "codex", [self.record])["status"], "unavailable")
            self.usage["input_tokens"] = PRIVATE
            self.assertEqual(tokscale.check(self.tool, "codex", [self.record])["status"], "error")
            run.assert_not_called()

    def test_no_subprocess_for_empty_projection(self):
        with patch.object(subprocess, "run") as run:
            for client, rows in (("claude", [dict(type="user", message=PRIVATE)]),
                                 ("codex", [event("turn_context", turn_id=PRIVATE)])):
                self.assertEqual(tokscale.check(self.tool, client, rows),
                                 dict(status="empty", total=None, requests=None))
            run.assert_not_called()

    def test_failures_and_empty_results_never_become_zero_or_expose_text(self):
        for response, status in [
            (subprocess.TimeoutExpired(PRIVATE, 1), "error"),
            (subprocess.CalledProcessError(1, PRIVATE, stderr=PRIVATE), "error"),
            ({"entries": []}, "empty"), ({"entries": [result("claude")]}, "error"),
            ({"entries": [result(input=True)]}, "error"), ({"entries": [{}]}, "error"),
            ({"entries": [result(cacheRead=-1)]}, "error"), ({"entries": [result(messageCount=0)]}, "error"),
            ({"entries": [result(messageCount=PRIVATE)]}, "error"), (PRIVATE, "error"),
        ]:
            with self.subTest(response=response), patch.object(subprocess, "run") as run:
                if isinstance(response, Exception):
                    run.side_effect = response
                else:
                    run.return_value.stdout = json.dumps(response).encode()
                self.assertEqual(tokscale.check(self.tool, "codex", [self.record]),
                                 dict(status=status, total=None, requests=None))
                self.assertGreater(run.call_args.kwargs["timeout"], 0)
