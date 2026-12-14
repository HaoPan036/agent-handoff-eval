"""Read main Claude Code transcripts without replaying or exporting conversations."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .common import describe, doc_shape, read_call, records, usage


def _string(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _files(root: Path, counts: Counter) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        return []
    files = []
    for project in root.iterdir():
        if project.is_symlink():
            counts["skipped_symlinks"] += 1
            continue
        if not project.is_dir():
            continue
        for path in project.glob("*.jsonl"):
            if path.is_symlink():
                counts["skipped_symlinks"] += 1
            elif path.is_file() and not path.name.startswith("agent-"):
                files.append(path)
    # Larger transcripts usually retain the prefix missing from a fork.
    return sorted(files, key=lambda path: (-path.stat().st_size, str(path)))


def _prompt(content, blocks: list[dict]) -> bool:
    if any(b.get("type") == "tool_result" for b in blocks):
        return False
    texts = [content] if isinstance(content, str) else [
        b.get("text") for b in blocks if b.get("type") == "text"
    ]
    return any(_string(s) and s.strip() and not s.lstrip().startswith((
        "<system-reminder>", "<local-command-", "<task-notification>",
        "<teammate-message", "<command-name>/compact</command-name>",
    )) for s in texts)


@dataclass
class _Request:
    tokens: dict | None = None
    model: str | None = None
    has_tool: bool = False


@dataclass
class _Window:
    """Hold references so later content blocks can finalize the same request's usage."""
    key: str
    previous: _Request | None = None
    following: _Request | None = None
    candidate: dict | None = None
    explicit: bool = False


def _tool_kind(block: dict) -> str:
    args = block.get("input")
    if isinstance(args, dict):
        name = block.get("name")
        if name == "Skill" and args.get("skill") == "handoff":
            return "skill"
        if ((name == "Read" and str(args.get("file_path")).lower().endswith("handoff.md"))
                or (name == "Bash" and read_call(args.get("command")))):
            return "read"
    return "other"


def _trace(path: Path, before: str | None, counts: Counter):
    return _trace_rows(path, before, counts, records(path, before, counts))


def _trace_rows(path, before, counts, rows):
    requests, windows, pending_tools = {}, [], {}
    pending, anchors = [], []
    previous = None
    turn, prior = 0, None
    linked_skill = doc_seen = compact_seen = False
    for row in rows:
        if row.get("isSidechain"):
            counts["sidechain_rows"] += 1
            continue
        kind = row["type"]
        if kind == "system" and row.get("subtype") == "compact_boundary":
            counts["boundaries_before_dedup"] += 1
            compact_seen = True
            pending.clear()
            key = _string(row.get("uuid"))
            if key and row.get("timestamp"):
                meta = row.get("compactMetadata")
                meta = meta if isinstance(meta, dict) else {}
                # A later block can turn a text response into a tool request.
                anchor = next((uid for request, uid in reversed(anchors) if not request.has_tool), None)
                candidate = dict(client="claude", session_id=_string(row.get("sessionId")) or path.stem,
                                 boundary_id=key, timestamp=row["timestamp"], anchor_id=anchor,
                                 prior_in_turn=prior, trigger=meta.get("trigger"),
                                 pre_tokens=meta.get("preTokens"), post_tokens=meta.get("postTokens"))
                window = _Window(key, previous, candidate=candidate)
                pending.append(window)
                windows.append(window)
            else:
                counts["invalid_boundaries"] += 1
            # Intervening compactions invalidate adjacency and the last full reply.
            previous = None
            anchors.clear()
            continue
        if kind not in ("user", "assistant") or any(row.get(flag) for flag in (
            "isCompactSummary", "isMeta", "isVisibleInTranscriptOnly", "isApiErrorMessage"
        )):
            continue
        if before and not row.get("timestamp"):
            counts["undated_rows"] += 1
            pending.clear()
            previous = prior = None
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            counts["invalid_messages"] += 1
            pending.clear()
            previous = prior = None
            continue
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if kind == "user":
            if _prompt(content, blocks):
                turn += 1
                prior = 0
                # A pickup must be followed by a request in the first turn.
                pending = [w for w in pending if w.candidate is not None]
            for b in blocks:
                if b.get("type") != "tool_result":
                    continue
                tool_id = _string(b.get("tool_use_id"))
                tool = pending_tools.pop(tool_id, None)
                if turn != 1 or b.get("is_error"):
                    continue
                if tool == "skill":
                    linked_skill = True
                if tool == "read" and not doc_seen and doc_shape(str(b.get("content", ""))):
                    doc_seen = True
                    # One request can follow both a compaction and a document read.
                    window = _Window(tool_id, explicit=linked_skill)
                    pending.append(window)
                    windows.append(window)
            continue

        calls = [b for b in blocks if b.get("type") == "tool_use"]
        for block in calls:
            tool_id = _string(block.get("id"))
            if tool_id:
                pending_tools[tool_id] = _tool_kind(block) if turn == 1 else "other"
        key = (_string(row.get("requestId")), _string(message.get("id")))
        if None in key:
            counts["missing_request_ids"] += 1
            pending.clear()
            previous = prior = None
            continue
        if key not in requests:
            requests[key] = _Request()
            if prior is not None:
                prior += 1
            for window in pending:
                window.following = requests[key]
            pending.clear()
            previous = requests[key]
        request = requests[key]
        request.model = _string(message.get("model")) or request.model
        try:
            tokens = usage(message.get("usage"), claude=True)
        except ValueError:
            counts["invalid_usage_rows"] += 1
        else:
            counts["request_rows"] += 1
            if request.tokens and tokens != request.tokens:
                counts["conflicting_usage_rows"] += 1
            request.tokens = tokens

        request.has_tool |= bool(calls)
        if (turn and not pending_tools and not request.has_tool and _string(row.get("uuid"))
                and message.get("stop_reason") in ("end_turn", "stop_sequence")
                and _prompt(content, blocks)):
            anchors.append((request, row["uuid"]))
    if doc_seen and compact_seen:
        counts["files_with_both_signals"] += 1
    return requests, windows


def _resolve(window: _Window) -> tuple:
    pre, post = window.previous, window.following
    a, b = pre and pre.tokens, post and post.tokens
    candidate = window.candidate
    candidate.update(before_input=a and a["input"], after_input=b and b["input"],
                     model=(post and post.model) or (pre and pre.model))
    # Never join requests from independent branches to fabricate a pair.
    rank = (bool(a and b and a["input"] and b["input"]), bool(a), bool(b),
            bool(candidate["anchor_id"]))
    return rank, candidate, a, b


def scan(root: Path, before: str | None = None, *, sources=None) -> tuple[dict, list[dict]]:
    """Return aggregate observations and separate private, local-only checkpoints."""
    counts = Counter(files=0, boundaries_before_dedup=0, files_with_both_signals=0)
    seen, compacts, pickups = {}, {}, {}
    for path in _files(root, counts):
        counts["files"] += 1
        stamp = path.stat() if sources is not None else None
        requests, windows = _trace(path, before, counts)
        for key, request in requests.items():
            if request.tokens:
                seen.setdefault(key, request.model or "unknown")
        for window in windows:
            if window.candidate is None:
                if window.following and window.following.tokens:
                    pickups.setdefault(window.key, (window.following.tokens, window.explicit))
                continue
            observation = _resolve(window)
            if window.key not in compacts or observation[0] > compacts[window.key][0]:
                compacts[window.key] = observation
                if sources is not None:
                    sources["claude", window.key] = [(path, stamp)]

    pre, post, metadata, candidates = [], [], [], []
    for rank, candidate, a, b in compacts.values():
        if rank[0]:
            pre.append(a)
            post.append(b)
        trigger = candidate["trigger"]
        if trigger not in ("manual", "auto"):
            candidate["trigger"] = "other"
        counts["trigger_" + candidate["trigger"]] += 1
        x, y = candidate.pop("pre_tokens"), candidate.pop("post_tokens")
        if all(type(v) is int and v >= 0 for v in (x, y)):
            metadata.append(dict(before=x, after=y))
        else:
            counts["invalid_compact_metadata"] += 1
        candidates.append(candidate)
    counts["compact_boundaries"] = len(candidates)
    counts["unpaired_boundaries"] = len(candidates) - len(pre)
    counts["deduplicated_requests"] = len(seen)
    counts["duplicate_request_rows"] = counts["request_rows"] - len(seen)
    summary = dict(counts=dict(counts), models=dict(Counter(seen.values())),
                   compact_metadata=describe(metadata), before_compact=describe(pre),
                   after_compact=describe(post), after_handoff=describe([v for v, _ in pickups.values()]),
                   after_explicit_skill=describe([v for v, ok in pickups.values() if ok]))
    return summary, sorted(candidates, key=lambda item: item["timestamp"])
