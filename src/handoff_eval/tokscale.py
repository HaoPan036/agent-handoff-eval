"""Optional, independent Tokscale totals for a single local session."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile


_CODEX = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens", "total_tokens")
_CLAUDE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_EVENTS = ("task_started", "turn_started", "task_complete", "turn_complete", "turn_completed",
           "turn_aborted", "task_aborted")
_BUCKETS = ("input", "output", "cacheRead", "cacheWrite", "reasoning")


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Invalid token count")
    return value


def _usage(raw, keys):
    if not isinstance(raw, dict):
        raise ValueError("Missing usage")
    return {k: _count(raw[k]) for k in keys if k in raw}


def _alias(ids, key):
    if not isinstance(key, str) or not key:
        raise ValueError("Missing identifier")
    return ids.setdefault(key, f"id-{len(ids)}")


def _codex(rows):
    turns, responses = {}, {}
    own = None
    yield dict(type="session_meta", payload=dict(id="session", source="cli"))
    for row in rows:
        kind, p = row.get("type"), row.get("payload")
        if not isinstance(p, dict):
            continue
        if kind == "session_meta":
            if (p.get("parent_thread_id") or p.get("forked_from_id") or p.get("agent_path")
                    or p.get("source") not in (None, "cli", "vscode")):
                raise ValueError("Expected main session")
            if own and p.get("id") != own:
                raise ValueError("Mixed sessions")
            own = p.get("id")
            continue
        if own and p.get("thread_id") not in (None, own):
            continue
        if kind == "turn_context":
            payload = dict(model="gpt-5")
        elif kind == "token_usage_record":
            payload = dict(thread_id="session", usage=_usage(p.get("usage"), _CODEX),
                           response_id=_alias(responses, p.get("response_id")), model="gpt-5")
        elif kind == "compacted":
            payload = dict(message="", replacement_history=[])
            if p.get("compaction_response_id"):
                payload["compaction_response_id"] = _alias(responses, p["compaction_response_id"])
        elif kind == "event_msg" and p.get("type") in _EVENTS:
            payload = dict(type=p["type"])
        elif kind == "event_msg" and p.get("type") == "token_count":
            info = p.get("info")
            if not isinstance(info, dict):
                continue
            clean = {k: _usage(info[k], _CODEX) for k in ("last_token_usage", "total_token_usage")
                     if info.get(k) is not None}
            if not clean:
                continue
            payload = dict(type="token_count", info=clean)
        else:
            continue
        if p.get("turn_id"):
            payload["turn_id"] = _alias(turns, p["turn_id"])
        yield dict(type=kind, payload=payload)


def _claude(rows):
    messages, requests = {}, {}
    for row in rows:
        if row.get("type") != "assistant" or any(row.get(k) for k in (
            "isSidechain", "isCompactSummary", "isMeta", "isVisibleInTranscriptOnly", "isApiErrorMessage"
        )):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("usage") is None:
            continue
        clean = dict(model="claude-sonnet-4-5", role="assistant", content=[],
                     usage=_usage(message["usage"], _CLAUDE), id=_alias(messages, message.get("id")))
        item = dict(type="assistant", sessionId="session", message=clean)
        if row.get("requestId"):
            item["requestId"] = _alias(requests, row["requestId"])
        yield item


def _write(home, client, rows):
    if client == "codex":
        path, projection = home / ".codex/sessions/rollout-session.jsonl", _codex(rows)
    else:
        path, projection = home / ".claude/projects/demo/session.jsonl", _claude(rows)
    path.parent.mkdir(mode=0o700, parents=True)
    # A synthetic clock keeps event order without exposing dates or time gaps.
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    has_usage = False
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        for index, row in enumerate(projection):
            if (row["type"] in ("assistant", "token_usage_record")
                    or row["payload"].get("type") == "token_count"):
                has_usage = True
            row["timestamp"] = (start + timedelta(seconds=index)).isoformat().replace("+00:00", "Z")
            stream.write(json.dumps(row) + "\n")
    return has_usage


def _result(raw, client):
    entries = json.loads(raw)["entries"]
    if not isinstance(entries, list):
        raise ValueError("Expected entries")
    if not entries:
        return dict(status="empty", total=None, requests=None)
    total = requests = 0
    for item in entries:
        if item["client"] != client:
            raise ValueError("Unexpected client")
        # Codex reasoning and cached inputs are separate addends in this view.
        total += sum(_count(item[k]) for k in _BUCKETS)
        count = _count(item["messageCount"])
        if not count:
            raise ValueError("Expected recorded usage")
        requests += count
    return dict(status="ok", total=total, requests=requests)


def check(executable: Path, client: str, rows: list[dict]) -> dict:
    """Run only an explicitly trusted absolute path. Never return child output or errors."""
    try:
        if not (executable.is_absolute() and executable.is_file() and os.access(executable, os.X_OK)):
            return dict(status="unavailable", total=None, requests=None)
        if client not in ("codex", "claude"):
            raise ValueError("Unsupported client")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            if not _write(home, client, rows):
                return dict(status="empty", total=None, requests=None)
            env = dict(HOME=str(home), PATH="/usr/bin:/bin", LANG="C", TMPDIR=str(home / "tmp"),
                       XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
                       XDG_DATA_HOME=str(home / ".local/share"), XDG_STATE_HOME=str(home / ".local/state"))
            (home / "tmp").mkdir(mode=0o700)
            cmd = [str(executable), "--offline", "--home", str(home), "models",
                   "--group-by", "client,session,model", "--json"]
            child = subprocess.run(cmd, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=20, check=True)
            return _result(child.stdout, client)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError,
            OverflowError, RecursionError):
        return dict(status="error", total=None, requests=None)
