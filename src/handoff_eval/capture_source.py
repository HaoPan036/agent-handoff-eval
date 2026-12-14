"""Client adapters. Freeze byte boundaries and event references, never log bodies."""
from __future__ import annotations

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .common import _stream, utc_stamp

_WINDOW = 8 * 1024 * 1024
_MAX_LINE = 32 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9_:+.-]{1,256}")


class Skip(Exception):
    """Fixed reason codes only."""


def _id(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) and value not in (".", "..") else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _codex(row):
    kind, p = row.get("type"), _dict(row.get("payload"))
    tag = p.get("type")
    if kind == "compacted":
        return "boundary"
    if kind == "turn_context":
        return "context"
    if kind == "token_usage_record":
        return "usage"
    if kind == "event_msg" and tag in ("turn_started", "task_started"):
        return "start"
    if kind == "event_msg" and tag in ("task_complete", "turn_complete", "turn_completed",
                                        "turn_aborted", "task_aborted"):
        return "end"
    if kind == "response_item":
        if tag == "message" and p.get("role") == "user":
            origins = _dict(p.get("internal_chat_message_metadata_passthrough")).get("content_item_metadata")
            if isinstance(origins, list) and any(
                    _dict(_dict(i).get("provenance")).get("type") == "user" for i in origins):
                return "user"
            return "unattributed"
        if tag == "message" and p.get("role") == "assistant":
            return "assistant"
        if tag in ("function_call", "custom_tool_call", "web_search_call", "mcp_tool_call"):
            return "tool"
        if tag in ("function_call_output", "custom_tool_call_output"):
            return "result"
    return None


def _claude(row):
    kind = row.get("type")
    if row.get("isSidechain"):
        return None
    if kind == "system" and row.get("subtype") == "compact_boundary":
        return "boundary"
    if row.get("isCompactSummary"):
        return "summary"
    if kind == "attachment" and _dict(row.get("attachment")).get("type") == "queued_command":
        return "queued"
    if kind not in ("user", "assistant") or row.get("isMeta") or row.get("isVisibleInTranscriptOnly"):
        return None
    content = _dict(row.get("message")).get("content")
    block_types = [_dict(b).get("type") for b in content] if isinstance(content, list) else []
    if kind == "assistant":
        return "tool" if "tool_use" in block_types else "assistant"
    if "tool_result" in block_types:
        return "result"
    return "user" if (_dict(row.get("origin")).get("kind") or row.get("turnOrigin")) == "human" else "unattributed"


# Additional clients must supply both a registered log layout and a boundary parser.
ADAPTERS = {"claude": _claude, "codex": _codex}


def _layout(client, root, path):
    if client not in ADAPTERS or not path.is_absolute() or path.suffix != ".jsonl":
        raise Skip("unsupported_source")
    if not path.is_relative_to(root) or root.is_symlink():
        raise Skip("outside_history")
    rel = path.relative_to(root)
    if ".." in rel.parts or any((root / item).is_symlink() for item in (rel, *rel.parents)):
        raise Skip("outside_history")
    if client == "codex" and (len(rel.parts) < 2 or rel.parts[0] != "sessions"):
        raise Skip("outside_history")
    if client == "claude" and (len(rel.parts) != 2 or rel.name.startswith("agent-")):
        raise Skip("sidechain")
    return rel


def _hash_prefix(fp, size):
    sha = hashlib.sha256()
    while size:
        block = fp.read(min(size, 1024 * 1024))
        if not block:
            raise Skip("short_file")
        sha.update(block)
        size -= len(block)
    return sha.hexdigest()


def _line(fp):
    line = fp.readline(_MAX_LINE + 1)
    if not line.endswith(b"\n") or len(line) > _MAX_LINE:
        raise Skip("unreadable_record")
    row = json.loads(line)
    if not isinstance(row, dict):
        raise Skip("unreadable_record")
    return row


def _inspect(client, fp, path, stop):
    """Bound the event index and exclude any new bytes appended while capturing."""
    fp.seek(0)
    first = _line(fp)
    cwd = None
    if client == "codex":
        meta = _dict(first.get("payload"))
        if (first.get("type") != "session_meta" or meta.get("source") not in ("cli", "vscode")
                or meta.get("parent_thread_id") or meta.get("forked_from_id") or meta.get("agent_path")):
            raise Skip("sidechain")
        sid = _id(meta.get("id"))
        cwd = meta.get("cwd")
    else:
        sid = _id(path.stem)
    if not sid or stop < fp.tell():
        raise Skip("missing_session")
    fp.seek(max(stop - _WINDOW, 0))
    if fp.tell():
        fp.readline(_MAX_LINE + 1)
    events = deque(maxlen=2048)
    count = invalid = 0
    last_turn = None
    matched = client == "codex"
    while fp.tell() < stop:
        start = fp.tell()
        line = fp.readline(stop - start)
        if not line:
            raise Skip("short_file")
        try:
            row = _dict(json.loads(line))
        except (ValueError, RecursionError):
            invalid += 1
            continue
        if client == "claude":
            if row.get("isSidechain"):
                continue
            if row.get("sessionId") and row.get("sessionId") != sid:
                continue
            matched |= row.get("sessionId") == sid
            cwd = row.get("cwd") or cwd
        kind = ADAPTERS[client](row)
        if client == "codex" and kind in ("start", "context", "usage", "end"):
            last_turn = _id(_dict(row.get("payload")).get("turn_id")) or last_turn
        if kind:
            if kind == "context":
                cwd = _dict(row.get("payload")).get("cwd") or cwd
            events.append([start, len(line), kind])
            count += 1
    if not matched and (first.get("sessionId") != sid or first.get("isSidechain")):
        raise Skip("missing_session")
    return sid, cwd, dict(events=list(events), limited=stop > _WINDOW or count > len(events),
                          invalid_rows=invalid, turn_id=last_turn)


def point(client, root, path, *, hook=None, offset=None, since=None):
    """Return a private prefix reference and an optional observed completion marker."""
    if (offset is None) == (hook is None):
        raise Skip("invalid_event")
    rel = _layout(client, root, path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise Skip("unsupported_source")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fp:
        info = os.fstat(fp.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Skip("unsupported_source")
        stop = info.st_size if offset is None else offset
        if stop < 1 or stop > info.st_size or stop > 512 * 1024 * 1024:
            raise Skip("invalid_cut")
        fp.seek(stop - 1)
        if fp.read(1) != b"\n":
            if offset is not None:
                raise Skip("invalid_cut")
            fp.seek(max(0, stop - _WINDOW))
            start = fp.tell()
            stop = start + fp.read(stop - start).rfind(b"\n") + 1
            if stop == start:
                raise Skip("invalid_cut")
        boundary = None
        if offset is not None:
            marker = _line(fp)
            if ADAPTERS[client](marker) != "boundary":
                raise Skip("bad_marker")
            ts = utc_stamp(marker.get("timestamp"))
            if since and ts < since:
                raise Skip("historical")
            bid = (_dict(marker.get("payload")).get("compaction_response_id")
                   if client == "codex" else marker.get("uuid"))
            boundary = dict(id=_id(bid) or ts, timestamp=ts, offset=offset)
        sid, cwd, index = _inspect(client, fp, path, stop)
        if boundary and client == "claude" and marker.get("sessionId") not in (None, sid):
            raise Skip("session_mismatch")
        trigger = "unknown"
        if hook is not None:
            if (sid != hook.get("session_id") or hook.get("hook_event_name") != "PreCompact"
                    or hook.get("agent_id") or hook.get("agent_type")):
                raise Skip("session_mismatch")
            if client == "codex":
                index["turn_id"] = _id(hook.get("turn_id")) or index["turn_id"]
            cwd, trigger = hook.get("cwd") or cwd, hook.get("trigger")
        elif client == "claude":
            trigger = _dict(marker.get("compactMetadata")).get("trigger")
        fp.seek(0)
        digest = _hash_prefix(fp, stop)
    return dict(client=client, session_id=sid, source=str(rel), size=stop, digest=digest,
                trigger=trigger if trigger in ("manual", "auto") else "unknown", boundary=boundary,
                **index), cwd


def verify(ref, root):
    """Check immutable bytes only, including after Codex archival/compression."""
    if type(ref.get("size")) is not int or not 0 < ref["size"] <= 512 * 1024 * 1024:
        return False
    client = ref["client"]
    path = root / ref["source"]
    try:
        _layout(client, root, path)
    except Skip:
        return False
    paths = [path]
    if client == "codex":
        paths.append(Path(str(path) + ".zst"))
        for base in (root / "archived_sessions", root / "sessions"):
            if base.is_dir() and not base.is_symlink():
                paths.extend(base.rglob(path.name + "*"))
    for candidate in dict.fromkeys(paths):
        if (candidate.name not in (path.name, path.name + ".zst") or not candidate.is_file()
                or candidate.is_symlink() or candidate.stat().st_nlink != 1 or not candidate.resolve().is_relative_to(root.resolve())):
            continue
        try:
            with _stream(candidate) as fp:
                actual = _hash_prefix(fp, ref["size"])
                if candidate.suffix == ".zst":
                    # Consume the stream to check the archive and avoid a SIGPIPE on early close.
                    remaining = 1024 * 1024 * 1024
                    while remaining > 0:
                        chunk = fp.read(1024 * 1024)
                        if not chunk:
                            break
                        remaining -= len(chunk)
                    if remaining <= 0:
                        raise Skip("large_archive")
            if actual == ref["digest"]:
                return True
        except (OSError, Skip, ValueError):
            continue
    return False
