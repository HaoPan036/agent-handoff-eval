"""Recover Codex replay inputs locally. Fields prefixed with _ must stay in memory."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .common import _stream, combine, usage, utc_stamp


@dataclass
class _Event:
    time: str
    kind: str
    turn: str | None
    key: str
    data: dict


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def _user(p):
    # A user-role message may contain injected rules, hooks and genuine user blocks.
    meta = p.get("internal_chat_message_metadata_passthrough") or {}
    parts, origins = p.get("content"), meta.get("content_item_metadata")
    if not isinstance(parts, list) or not isinstance(origins, list) or len(parts) != len(origins):
        return {"unknown": True}
    texts, attachments = [], 0
    for part, source in zip(parts, origins):
        provenance = source.get("provenance") if isinstance(source, dict) else None
        if not isinstance(provenance, dict) or provenance.get("type") != "user":
            continue
        if isinstance(part, dict) and part.get("type") == "input_text":
            if _text(part.get("text")):
                texts.append(part["text"])
        else:
            attachments += 1
    return {"text": "\n".join(texts), "attachments": attachments}


def _dependencies(p):
    # Classify evidence only. Never execute, parse as a shell script, or return tool input.
    hint = " ".join(str(p.get(k) or "") for k in ("type", "name", "namespace", "input")).lower()
    labels = set()
    for label, patterns in (
        ("gui", ("cua_repl", "computer_use", "browser")),
        ("filesystem", ("exec_command", "shell", "apply_patch", "view_image", "read_file")),
        ("network", ("web__", "web_search", "curl ", "https://", "fetch(")),
        ("subagent", ("collaboration", "spawn_agent", "wait_agent", "send_message")),
        ("external", ("mcp__", "mcp_tool")),
    ):
        if any(s in hint for s in patterns):
            labels.add(label)
    return labels


def _event(obj, sid, cwd, commit):
    kind, p = obj.get("type"), obj.get("payload")
    if not isinstance(p, dict):
        return None
    tag, turn = p.get("type"), _text(p.get("turn_id"))
    ts = utc_stamp(obj.get("timestamp"))
    if kind == "event_msg" and turn:
        if tag in ("task_started", "turn_started"):
            return _Event(ts, "start", turn, turn, {})
        if tag in ("task_complete", "turn_complete", "turn_completed", "turn_aborted", "task_aborted"):
            return _Event(ts, "terminal", turn, turn, {"complete": "abort" not in tag})
    elif kind == "turn_context":
        return _Event(ts, "context", turn, ts, {"cwd": _text(p.get("cwd")), "model": _text(p.get("model"))})
    elif kind == "token_usage_record" and p.get("thread_id") == sid:
        rid = _text(p.get("response_id"))
        try:
            tokens = usage(p.get("usage")) if rid else None
        except ValueError:
            tokens = None
        return _Event(ts, "request", turn, rid or ts, {"tokens": tokens, "model": _text(p.get("model"))})
    elif kind == "compacted":
        rid = _text(p.get("compaction_response_id"))
        return _Event(ts, "boundary", turn, rid or ts, {
            "rid": rid, "summary": _text(p.get("message")) or "", "cwd": cwd, "commit": commit,
        })
    elif kind == "response_item":
        if tag == "message" and p.get("role") == "user":
            meta = p.get("internal_chat_message_metadata_passthrough") or {}
            turn = _text(meta.get("turn_id")) or turn
            return _Event(ts, "user", turn, _text(p.get("id")) or ts, _user(p))
        if tag in ("function_call", "custom_tool_call", "web_search_call", "local_shell_call", "mcp_tool_call"):
            key = _text(p.get("call_id")) or _text(p.get("id")) or ts
            return _Event(ts, "tool", turn, key, {"dependencies": _dependencies(p)})
    return None


def _load(root, sid):
    paths = [p for base in (root / "sessions", root / "archived_sessions")
             if not root.is_symlink() and not base.is_symlink()
             for p in base.rglob("*.jsonl*")
             if not p.is_symlink() and p.is_file() and p.name.endswith((".jsonl", ".jsonl.zst"))]
    segments, warnings = [], set()
    # Native rollout filenames contain the session ID. Renamed fixtures need a metadata lookup.
    for path in sorted([p for p in paths if sid in p.name] or paths):
        with _stream(path) as fp:
            header = next((line for line in fp if line.strip()), b"")
            try:
                first = json.loads(header)
            except (ValueError, RecursionError):
                continue
            if not isinstance(first, dict) or first.get("type") != "session_meta":
                continue
            meta = first.get("payload")
            if not isinstance(meta, dict) or meta.get("id") != sid:
                continue
            if (meta.get("source") not in ("cli", "vscode") or meta.get("agent_path")
                    or meta.get("parent_thread_id") or meta.get("forked_from_id")):
                warnings.add("non_root_thread")
                continue
            git = meta.get("git") or first.get("git")
            commit = _text(git.get("commit_hash")) if isinstance(git, dict) else None
            cwd, rows = _text(meta.get("cwd")), []
            for line in fp:
                if not line.strip():
                    continue
                try:
                    item = _event(json.loads(line), sid, cwd, commit)
                except (AttributeError, TypeError, ValueError, RecursionError):
                    warnings.add("invalid_log_rows")
                    continue
                if item:
                    rows.append(item)
            if rows:
                segments.append(rows)

    # Avoid counting re-archived requests, compressed copies or repeated history prefixes.
    events, seen = [], {}
    segments.sort(key=lambda rows: rows[0].time)
    for e in sorted((event for rows in segments for event in rows), key=lambda row: row.time):
        key = e.kind, e.key
        if key in seen:
            if e != seen[key]:
                warnings.add("conflicting_records")
            continue
        seen[key] = e
        events.append(e)
    return events, warnings


def _recover(events, anchor, warnings):
    aid, bid = anchor.get("anchor_id"), anchor.get("boundary_id")
    a = next((i for i, e in enumerate(events) if e.kind == "terminal"
              and e.turn == aid and e.data["complete"]), None)
    b = next((i for i, e in enumerate(events) if e.kind == "boundary" and e.key == bid), None)
    result = dict(anchor_found=a is not None, boundary_found=b is not None, ordered=False,
                  next_user_found=False, user_messages=0, attachments=0, native_requests=0,
                  native_usage=None, compact_usage=None, turn_complete=False, model=None,
                  tool_calls=0, summary_available=False, warnings=[], dependencies=[],
                  _cwd=None, _commit=None, _prompt="", _history=[], _summary="")
    if a is None or b is None or a >= b:
        warnings.add("missing_or_reversed_anchor")
        return result
    marker = events[b]
    chain = [i for i in range(a + 1, b) if events[i].kind in ("start", "terminal")]
    if len(chain) != 1 or events[chain[0]].kind != "start":
        warnings.add("non_adjacent_turn")
        return result
    start = chain[0]
    tid = events[start].turn
    end = next((i for i in range(b + 1, len(events))
                if events[i].kind in ("terminal", "start")), len(events))
    turn = events[start + 1:end]
    if tid == aid or any(e.turn and e.turn != tid for e in turn):
        warnings.add("turn_mismatch")
        return result
    if end < len(events) and events[end].kind == "terminal" and events[end].turn == tid:
        result["turn_complete"] = events[end].data["complete"]
        if not result["turn_complete"]:
            warnings.add("turn_aborted")
    else:
        warnings.add("turn_unfinished")

    # Compaction usually precedes the turn's user message and model context.
    ids = {e.data["rid"] for e in turn if e.kind == "boundary"}
    charge = next((e for e in events[start + 1:b] if e.kind == "request"
                   and e.key == marker.data["rid"] and e.turn == tid), None)
    post = [e for e in events[b + 1:end] if e.kind == "request" and e.key not in ids]
    prior = sum(e.kind == "request" and e.key not in ids for e in events[start + 1:b])
    if charge:
        result["compact_usage"] = charge.data["tokens"]
    if not result["compact_usage"]:
        warnings.add("missing_compact_usage")
    result["native_requests"] = len(post)
    if post and all(e.data["tokens"] for e in post):
        result["native_usage"] = combine([e.data["tokens"] for e in post])
    else:
        warnings.add("missing_native_usage")
    first = post[0].data["tokens"] if post else None
    result["first_usage"] = first
    if len(ids) > 1:
        warnings.add("multiple_compactions")
    expected = anchor.get("timestamp")
    if expected and utc_stamp(expected) != marker.time:
        warnings.add("timestamp_mismatch")
    if anchor.get("prior_in_turn") not in (None, prior):
        warnings.add("prior_request_mismatch")
    for key, tokens in (("before_input", result["compact_usage"]), ("after_input", first)):
        if anchor.get(key) is not None and (not tokens or tokens["input"] != anchor[key]):
            warnings.add("usage_mismatch")
    result["ordered"] = bool(charge) and not warnings.intersection({
        "conflicting_records", "timestamp_mismatch", "prior_request_mismatch", "usage_mismatch",
    })

    context = next((e.data for e in turn if e.kind == "context"), {})
    result["_cwd"] = context.get("cwd") or marker.data["cwd"]
    result["_commit"] = marker.data["commit"]
    result["_summary"] = marker.data["summary"]
    result["summary_available"] = bool(result["_summary"])
    result["model"] = (post[0].data["model"] if post else None) or context.get("model")
    if charge:
        result["model"] = result["model"] or charge.data["model"]
    if not result["_commit"]:
        warnings.add("missing_git_evidence")

    history = [e.data for e in events[:a] if e.kind == "user"]
    if any(m.get("unknown") for m in history):
        warnings.add("unattributed_history")
    result["_history"] = [m["text"] for m in history if m.get("text")]
    users = [e for e in turn if e.kind == "user" and (e.data.get("text") or e.data.get("attachments"))]
    result["user_messages"] = len(users)
    result["attachments"] = sum(m.data["attachments"] for m in users)
    if any(e.kind == "user" and e.data.get("unknown") for e in turn):
        warnings.add("unattributed_user")
    if users:
        result["_prompt"] = users[0].data["text"]
        result["next_user_found"] = bool(result["_prompt"])
        if len(users) > 1:
            warnings.add("multiple_user_messages")
        if post and turn.index(users[0]) > turn.index(post[0]):
            warnings.add("late_user_input")
            result["next_user_found"] = False
    if not result["next_user_found"]:
        warnings.add("missing_user_prompt")
    tools = [e for e in turn if e.kind == "tool"]
    result["tool_calls"] = len(tools)
    result["dependencies"] = sorted({d for e in tools for d in e.data["dependencies"]})
    return result


def recover(root: Path, anchors: list[dict]) -> dict[str, dict]:
    """Read original Codex records for the requested cases without starting a client."""
    groups = defaultdict(list)
    for anchor in anchors:
        if anchor.get("client") == "codex":
            groups[anchor["session_id"]].append(anchor)
    recovered = {}
    for sid, group in groups.items():
        events, issues = _load(root, sid)
        for anchor in group:
            warnings = issues.copy()
            result = _recover(events, anchor, warnings)
            result["warnings"] = sorted(warnings)
            recovered[anchor["case_id"]] = result
    return recovered
