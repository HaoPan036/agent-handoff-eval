"""Inspect saved main-thread Claude Code events. No SDK calls, tools, or transcript writes."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import ExitStack
import os
from pathlib import Path
import re
import stat

from .claude import _files, _prompt, _string
from .common import combine, records, usage, utc_stamp


def _dict(value):
    return value if isinstance(value, dict) else {}


def _text(content):
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if isinstance(b, dict)
                     and b.get("type") == "text" and _string(b.get("text"))) if isinstance(content, list) else ""


def _dependencies(block):
    name = (_string(block.get("name")) or "").lower()
    labels = set()
    if name in ("read", "write", "edit", "multiedit", "notebookedit", "glob", "grep", "bash"):
        labels.add("filesystem")
    if name in ("webfetch", "websearch", "web_search", "web_fetch"):
        labels.add("network")
    if name in ("task", "agent", "taskoutput", "sendmessage"):
        labels.add("subagent")
    if name.startswith("mcp__"):
        labels.add("external")
    command = str(_dict(block.get("input")).get("command", "")) if name == "bash" else ""
    if re.search(r"\b(curl|wget|https?:|fetch\(|requests\.)", command, re.I):
        labels.add("network")
    if re.search(r"browser|computer_use|cua_repl|osascript|playwright", name + command, re.I):
        labels.add("gui")
    return labels


_COMPONENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.@-]{0,254}")


def _backup_counts(root: Path, sid: str, names: list) -> dict:
    """Count regular files with no-follow metadata lookups. Never open their contents."""
    unrecorded = sum(name is None for name in names)
    pending = len(names) - unrecorded
    result = dict(backup_files_found=0, backup_files_missing=pending, backup_unrecorded=unrecorded)
    if not pending or not _COMPONENT.fullmatch(sid):
        return result
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks):
        return result

    # Anchor every directory lookup at its already-open parent. A replaced or
    # symlinked component cannot redirect the lookup outside the supplied root.
    root = root.absolute()
    if ".." in root.parts or root.anchor.startswith("//"):
        return result
    try:
        with ExitStack() as stack:
            directory = None
            for component in (*root.parts, sid):
                directory = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=directory)
                stack.callback(os.close, directory)
            for name in names:
                if not isinstance(name, str) or not _COMPONENT.fullmatch(name):
                    continue
                try:
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    result["backup_files_found"] += 1
                    result["backup_files_missing"] -= 1
    except (OSError, ValueError, NotImplementedError):
        pass
    return result


def _event(row):
    """Discard transcript bodies except user text and existing native summaries."""
    kind = row["type"]
    if kind == "file-history-snapshot":
        snapshot = _dict(row.get("snapshot"))
        message_id = _string(row.get("messageId"))
        if not message_id or snapshot.get("messageId", message_id) != message_id:
            return None
        tracked = _dict(snapshot.get("trackedFileBackups"))
        # Ignore the original paths and realParentDir, both supplied by the log.
        names = [_dict(entry).get("backupFileName") for entry in tracked.values()]
        return dict(kind="snapshot", uid=None, for_id=message_id, backups=names)
    uid = _string(row.get("uuid"))
    if not uid and kind not in ("user", "assistant", "attachment"):
        return None
    event = dict(kind="link", uid=uid, parent=_string(row.get("parentUuid")),
                 time=row.get("timestamp"), cwd=_string(row.get("cwd")),
                 source=_string(row.get("sessionId")), commit=None)
    for k in ("gitCommit", "gitCommitHash", "gitHead"):
        sha = _string(row.get(k))
        if sha and re.fullmatch(r"[a-fA-F0-9]{40}", sha):
            event["commit"] = sha.lower()
    if kind == "system" and row.get("subtype") == "compact_boundary":
        meta = _dict(row.get("compactMetadata"))
        segment = _dict(meta.get("preservedSegment"))
        saved = _dict(meta.get("preservedMessages"))
        ids = saved.get("uuids")
        trigger = meta.get("trigger")
        event.update(kind="boundary", logical=_string(row.get("logicalParentUuid")),
                     trigger=trigger if trigger in ("manual", "auto") else "other",
                     tail=_string(segment.get("tailUuid")),
                     opener=_string(_dict(meta.get("runningTurnSends")).get("openerUuid")),
                     summary_id=_string(segment.get("anchorUuid")) or _string(saved.get("anchorUuid")),
                     retained=[i for i in ids if _string(i)] if isinstance(ids, list) else [])
        return event
    if kind == "attachment":
        att = _dict(row.get("attachment"))
        if att.get("type") == "queued_command" and not att.get("isMeta") and (
                _dict(att.get("origin")).get("kind") == "human" or att.get("humanTurn")):
            event.update(kind="queued", text=_text(att.get("prompt")))
        elif att.get("type") in ("file", "pdf", "directory", "edited_text_file", "compact_file_reference"):
            event["kind"] = "file"
        return event
    msg = _dict(row.get("message"))
    content = msg.get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if row.get("isCompactSummary"):
        event.update(kind="summary", text=_text(content))
    elif any(row.get(flag) for flag in ("isMeta", "isVisibleInTranscriptOnly", "isApiErrorMessage")):
        return event
    elif kind == "user":
        origin = _dict(row.get("origin")).get("kind") or row.get("turnOrigin")
        text = _text(content)
        files = sum(b.get("type") in ("image", "document", "file") for b in blocks)
        if (origin in ("human", "user", None) and not text.lstrip().startswith("<command-")
                and (_prompt(content, blocks) or files)):
            event.update(kind="prompt", text=text, files=files, attributed=bool(origin))
    elif kind == "assistant":
        calls = [b for b in blocks if b.get("type") in ("tool_use", "server_tool_use")]
        try:
            tokens = usage(msg.get("usage"), claude=True)
        except ValueError:
            tokens = None
        event.update(kind="request", rid=(_string(row.get("requestId")), _string(msg.get("id"))),
                     tokens=tokens, model=_string(msg.get("model")),
                     complete=msg.get("stop_reason") in ("end_turn", "stop_sequence")
                     and not calls and _prompt(content, blocks),
                     tools=[(_string(b.get("id")), _dependencies(b)) for b in calls])
    return event


def _history(events, positions, a, warnings):
    """Walk only the selected branch. Old compact records may lack logical ancestors."""
    history, visited = [], set()
    index = a
    while index is not None and index not in visited:
        visited.add(index)
        e = events[index]
        if e["kind"] in ("prompt", "queued") and e["text"]:
            if not e.get("attributed", True):
                warnings.add("unattributed_history")
            else:
                history.append(e["text"])
        parent = e["parent"]
        if e["kind"] == "boundary":
            parent = e["logical"] or parent
            if parent not in positions and e["tail"] in positions:
                parent = e["tail"]
                warnings.add("retained_segment_history")
        next_index = positions.get(parent)
        if parent and (next_index is None or next_index >= index):
            warnings.add("partial_history")
            break
        index = next_index
    return history[::-1]


def _ordered_chain(events, positions, a, b, prompt):
    marker = events[b]
    # A compact boundary starts a fresh parent chain. Its logical parent points
    # back to the original user turn, sometimes through a hook or attachment.
    parent = marker["logical"] or marker["parent"] or marker["tail"]
    if not parent:
        return False
    index, seen_prompt = b, False
    while index > a:
        p = positions.get(parent)
        if p is None or p >= index:
            return False
        index = p
        seen_prompt |= index == prompt
        parent = events[index]["parent"]
    return index == a and seen_prompt


def _active_turn(events, positions, b, end, warnings):
    """Match the last response to the boundary, keeping sibling blocks of one API reply."""
    start = b + 1
    last = next((i for i in range(end - 1, b, -1) if events[i]["kind"] == "request"), None)
    if last is None:
        return events[start:end]
    ancestors = set()
    cursor = last
    while cursor > b:
        ancestors.add(cursor)
        index = positions.get(events[cursor]["parent"])
        if index is None or index >= cursor:
            warnings.add("turn_mismatch")
            return []
        cursor = index
    if cursor != b:
        warnings.add("turn_mismatch")
        return []
    requests = {events[i]["rid"] for i in ancestors if events[i]["kind"] == "request"}
    branch = []
    for i in range(start, end):
        event = events[i]
        if i in ancestors or (event["kind"] == "request" and event["rid"] in requests):
            branch.append(event)
        elif event["kind"] in ("request", "queued"):
            warnings.add("turn_mismatch")
    return branch


def _measure(turn, result, warnings):
    requests, tools, labels = {}, set(), set()
    unknown_usage = False
    last = None
    for i, e in enumerate(turn):
        if e["kind"] == "queued":
            result["user_messages"] += 1
            warnings.update(("queued_human_input", "multiple_user_messages"))
        if e["kind"] == "file":
            labels.add("filesystem")
        if e["kind"] != "request":
            continue
        last = e
        if None in e["rid"]:
            unknown_usage = True
            continue
        if not requests:
            result["model"] = e["model"]
        prior = requests.get(e["rid"])
        if prior and e["tokens"] and prior != e["tokens"]:
            warnings.add("conflicting_usage_rows")
        requests[e["rid"]] = e["tokens"] or prior
        for n, (tool, dependencies) in enumerate(e["tools"]):
            tools.add(tool or (i, n))
            labels.update(dependencies)
    result["tool_calls"] = len(tools)
    result["dependencies"] = sorted(labels)
    result["native_requests"] = len(requests)
    result["first_usage"] = next(iter(requests.values()), None)
    if requests and not unknown_usage and all(requests.values()):
        result["native_usage"] = combine(list(requests.values()))
    else:
        warnings.add("missing_native_usage")
    result["turn_complete"] = bool(last and last["complete"])
    if not result["turn_complete"]:
        warnings.add("turn_unfinished")


def _recover(events, anchor, warnings, file_history_root):
    result = dict(anchor_found=False, boundary_found=False, ordered=False, next_user_found=False,
                  user_messages=0, attachments=0, native_requests=0, native_usage=None, first_usage=None,
                  compact_usage=None, turn_complete=False, model=None, tool_calls=0, summary_available=False,
                  dependencies=[], warnings=[], _cwd=None, _commit=None, _prompt="", _history=[], _summary="")
    positions = {}
    for i, event in enumerate(events):
        if event["uid"]:
            if event["uid"] in positions:
                warnings.add("conflicting_records")
            positions[event["uid"]] = i
    a = positions.get(anchor.get("anchor_id"))
    b = positions.get(anchor.get("boundary_id"))
    result["anchor_found"] = a is not None and events[a]["kind"] == "request" and events[a]["complete"]
    result["boundary_found"] = b is not None and events[b]["kind"] == "boundary"
    if not result["anchor_found"] or not result["boundary_found"] or a >= b:
        warnings.add("missing_or_reversed_anchor")
        return result

    marker = events[b]
    result["trigger"] = marker["trigger"]
    if marker["trigger"] != "auto":
        warnings.add("non_auto_compaction")
    before = events[a+1:b]
    prompts = [i for i in range(a+1, b) if events[i]["kind"] == "prompt"]
    if len(prompts) != 1 or any(e["kind"] in ("boundary", "queued") for e in before):
        warnings.add("non_adjacent_turn" if prompts else "no_user_before_compaction")
        return result
    p = prompts[0]
    user = events[p]
    if (not _ordered_chain(events, positions, a, b, p)
            or (marker["opener"] and marker["opener"] != user["uid"])
            or (marker["retained"] and user["uid"] not in marker["retained"])):
        warnings.add("turn_mismatch")
        return result
    if any(e["source"] and e["source"] != anchor["session_id"] for e in (events[a], user, marker)):
        warnings.add("session_mismatch")
        return result
    if any(e["kind"] == "request" for e in events[a+1:p]):
        warnings.add("non_adjacent_turn")
        return result
    if any(e["kind"] == "request" and e["complete"] for e in events[p+1:b]):
        warnings.add("non_adjacent_turn")
        return result
    prior = {e["rid"] for e in events[p+1:b] if e["kind"] == "request"}
    if anchor.get("prior_in_turn") not in (None, len(prior)):
        warnings.add("prior_request_mismatch")
    times = [x["time"] for x in (events[a], user, marker)]
    if not all(times) or times != sorted(times) or (
            anchor.get("timestamp") and utc_stamp(anchor["timestamp"]) != marker["time"]):
        warnings.add("timestamp_mismatch")
    if not user["attributed"]:
        warnings.add("unattributed_user")
    result["_prompt"] = user["text"] if user["attributed"] else ""
    result.update(next_user_found=bool(result["_prompt"]), user_messages=1, attachments=user["files"])
    if not result["next_user_found"]:
        warnings.add("missing_user_prompt")
    result["_history"] = _history(events, positions, a, warnings)
    result["_cwd"] = user["cwd"] or marker["cwd"] or events[a]["cwd"]
    result["_commit"] = user["commit"] or marker["commit"]
    if not result["_commit"]:
        warnings.add("missing_git_evidence")
    backups = next((e["backups"] for e in reversed(before) if e["kind"] == "snapshot"
                    and e["for_id"] == user["uid"]), [])
    result["tracked_files"] = len(backups)
    end = next((i for i in range(b+1, len(events)) if events[i]["kind"] in ("boundary", "prompt")), len(events))
    if end < len(events) and events[end]["kind"] == "boundary":
        warnings.add("multiple_compactions")
    post = _active_turn(events, positions, b, end, warnings)
    summary = next((e for e in post if e["kind"] == "summary"
                    and (not marker["summary_id"] or e["uid"] == marker["summary_id"])), None)
    if summary:
        result["_summary"] = summary["text"]
    result["summary_available"] = bool(result["_summary"])
    _measure(post, result, warnings)
    # preTokens/postTokens describe the context window, not the summary request charge.
    warnings.add("missing_compact_usage")
    previous = next((e["tokens"] for e in reversed(events[a:b]) if e["kind"] == "request"), None)
    for key, tokens in (("before_input", previous), ("after_input", result["first_usage"])):
        if anchor.get(key) is not None and (not tokens or anchor[key] != tokens["input"]):
            warnings.add("usage_mismatch")
    result["ordered"] = not warnings.intersection({
        "conflicting_records", "prior_request_mismatch", "timestamp_mismatch", "usage_mismatch",
        "turn_mismatch",
    })
    if result["ordered"] and result["next_user_found"] and file_history_root is not None:
        result.update(_backup_counts(file_history_root, anchor["session_id"], backups))
    return result


def recover(root: Path, anchors: list[dict], *, file_history_root: Path | None = None) -> dict[str, dict]:
    """Inspect backups only under an explicit root. Underscore fields stay in memory."""
    groups = defaultdict(list)
    for anchor in anchors:
        if anchor.get("client") == "claude":
            groups[anchor["session_id"]].append(anchor)
    paths = defaultdict(list)
    for path in _files(root, Counter()):
        if path.stem in groups:
            paths[path.stem].append(path)
    recovered = {}
    for sid, group in groups.items():
        issues, counts, events = set(), Counter(), []
        if len(paths[sid]) == 1:
            for row in records(paths[sid][0], None, counts):
                if not row.get("isSidechain"):
                    event = _event(row)
                    if event:
                        events.append(event)
        elif paths[sid]:
            issues.add("conflicting_records")
        else:
            issues.add("missing_session")
        if counts:
            issues.add("invalid_log_rows")
        for anchor in group:
            warnings = issues.copy()
            result = _recover(events, anchor, warnings, file_history_root)
            result["warnings"] = sorted(warnings)
            recovered[anchor["case_id"]] = result
    return recovered
