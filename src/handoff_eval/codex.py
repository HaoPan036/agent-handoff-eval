"""Observe Codex compactions and first-turn handoff reads without exporting text."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .common import combine, comparison, describe, doc_head, doc_shape, read_call, records, usage, utc_stamp


@dataclass
class _Event:
    time: str
    kind: str
    turn: str | None = None
    key: str | None = None
    model: str | None = None
    tokens: dict | None = None
    head: bool | None = None
    encrypted: bool = False


def _text(value):
    return value if isinstance(value, str) and value else None


def _events(rows, sid, commit, cutoff, counts):
    """Keep only small, typed observations. Calls can span two rollout files."""
    unrelated_calls = set()
    for item in rows:
        ts, kind, p = item.get("timestamp"), item["type"], item.get("payload")
        if not isinstance(p, dict) or (ts and cutoff and ts >= cutoff):
            continue
        if not ts:
            counts["undated_rows"] += 1
            continue
        turn, model = _text(p.get("turn_id")), _text(p.get("model"))
        tag = p.get("type")
        if kind == "event_msg" and turn:
            if tag in ("task_started", "turn_started"):
                yield _Event(ts, "start", turn)
            elif tag in ("task_complete", "turn_complete", "turn_completed"):
                yield _Event(ts, "end", turn)
            elif tag in ("turn_aborted", "task_aborted"):
                yield _Event(ts, "abort", turn)
        elif kind == "turn_context":
            yield _Event(ts, "context", turn, model=model)
        elif kind == "token_usage_record" and p.get("thread_id") == sid:
            rid = _text(p.get("response_id"))
            try:
                tokens = usage(p.get("usage"))
            except ValueError:
                tokens = None
            if not rid or not turn or not tokens:
                counts["invalid_requests"] += 1
                yield _Event(ts, "gap", turn)
            else:
                yield _Event(ts, "req", turn, rid, model, tokens)
        elif kind == "compacted":
            history = p.get("replacement_history")
            encrypted = not p.get("message") and isinstance(history, list) and any(
                isinstance(x, dict) and x.get("type") == "compaction" and x.get("encrypted_content")
                for x in history
            )
            yield _Event(ts, "compact", turn, _text(p.get("compaction_response_id")),
                         model, encrypted=encrypted)
        elif kind == "response_item" and (key := _text(p.get("call_id"))):
            if tag in ("custom_tool_call", "function_call"):
                if read_call(str(p.get("input") or p.get("arguments") or "")):
                    yield _Event(ts, "read", turn, key)
                else:
                    unrelated_calls.add(key)
            elif tag in ("custom_tool_call_output", "function_call_output"):
                if key in unrelated_calls:
                    unrelated_calls.discard(key)
                    continue
                out = str(p.get("output", ""))
                if doc_shape(out):
                    yield _Event(ts, "doc", turn, key, head=doc_head(out, commit))


def _segments(root, cutoff, counts, sources=None):
    groups = defaultdict(list)
    for base in (root / "sessions", root / "archived_sessions"):
        if root.is_symlink() or base.is_symlink():
            continue
        for path in sorted(base.rglob("*.jsonl*")):
            if path.is_symlink() or not path.is_file() or not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            counts["files"] += 1
            stamp = path.stat() if sources is not None else None
            # Inspect metadata first so excluded files (especially compressed ones) close early.
            with closing(records(path, None, counts)) as rows:
                first = next(rows, {})
                meta = first.get("payload")
                if first.get("type") != "session_meta" or not isinstance(meta, dict) or not _text(meta.get("id")):
                    counts["invalid_metadata"] += 1
                    continue
                if cutoff:
                    try:
                        start = utc_stamp(meta["timestamp"]) if meta.get("timestamp") else first.get("timestamp")
                    except ValueError:
                        counts["invalid_timestamps"] += 1
                        start = first.get("timestamp")
                    if start and start >= cutoff:
                        counts["outside_window"] += 1
                        continue
                if (meta.get("source") not in ("cli", "vscode") or meta.get("parent_thread_id")
                        or meta.get("forked_from_id") or meta.get("agent_path")):
                    counts["other_sources_or_children"] += 1
                    continue
                counts["interactive_files"] += 1
                sid = meta["id"]
                if sources is not None:
                    sources.setdefault(("codex", sid), []).append((path, stamp))
                git = meta.get("git") or first.get("git")
                commit = git.get("commit_hash") if isinstance(git, dict) else None
                events = list(_events(rows, sid, commit, cutoff, counts))
                if events:
                    groups[sid].append((events, _text(meta.get("cwd"))))
    return groups


def _timeline(segments, response_ids, counts):
    # Stable ordering preserves line order for equal timestamps, including req + compact.
    segments.sort(key=lambda s: s[0][0].time)
    ordered = sorted((e for segment, _ in segments for e in segment), key=lambda e: e.time)
    active = None
    seen, reads, models = set(), {}, {}
    for e in ordered:
        e.turn = e.turn or active
        if e.kind == "context":
            active = e.turn
            if e.model:
                models[e.turn] = e.model
            continue
        if e.kind == "req":
            if e.key in response_ids:
                counts["duplicate_response_ids"] += 1
                continue
            response_ids.add(e.key)
        elif e.kind in ("start", "end", "abort", "compact"):
            marker = (e.kind, (e.key or e.time) if e.kind == "compact" else e.turn)
            if marker in seen:
                continue
            seen.add(marker)
            if e.kind == "start":
                active = e.turn
            elif e.kind in ("end", "abort") and active == e.turn:
                active = None
        elif e.kind == "read":
            reads[e.key] = e.turn
            continue
        elif e.kind == "doc" and (not e.turn or reads.pop(e.key, None) != e.turn):
            continue
        e.model = e.model or models.get(e.turn)
        yield e


def _following(events, index, compact_ids):
    """Require consecutive ordinary requests in one turn, without crossing a gap."""
    result = []
    turn = events[index].turn
    for i in range(index + 1, len(events)):
        e = events[i]
        if not turn or e.turn != turn or e.kind not in ("doc", "req"):
            break
        if e.kind == "req":
            if e.key in compact_ids:
                break
            result.append(e)
            if len(result) == 3:
                break
    return result


def _boundaries(sid, events, compact_ids, counts):
    requests = {e.key: e for e in events if e.kind == "req"}
    completed = None
    anchors, prior = {}, {}
    for i, e in enumerate(events):
        if e.kind == "start":
            anchors[e.turn] = completed
            prior[e.turn] = 0
        elif e.kind == "end":
            completed = e.turn
        elif e.kind == "gap":
            prior.pop(e.turn, None)
        elif e.kind == "req" and e.key not in compact_ids and e.turn in prior:
            prior[e.turn] += 1
        elif e.kind == "compact":
            req = requests.get(e.key)
            if req:
                e.turn = req.turn
                if i and events[i - 1] is req:
                    counts["compact_matches_previous_request"] += 1
            else:
                # Older histories may have no per-request accounting at all.
                prior.pop(e.turn, None)
            if e.encrypted:
                counts["encrypted_compacts"] += 1
            window = _following(events, i, compact_ids)
            anchor = anchors.get(e.turn)
            boundary = dict(
                client="codex", session_id=sid, boundary_id=e.key or e.time, timestamp=e.time,
                model=(req.model if req else None) or e.model,
                anchor_id=anchor if anchor != e.turn else None, prior_in_turn=prior.get(e.turn),
                before_input=req.tokens["input"] if req else None,
                after_input=window[0].tokens["input"] if window else None,
                compact_tokens=req.tokens["total"] if req else None,
            )
            yield i, boundary, req, window


def scan(root: Path, before: str | None = None, *, sources=None) -> tuple[dict, list[dict]]:
    """Return aggregate observations and private, in-memory replay boundaries."""
    counts = Counter()
    groups = _segments(root, utc_stamp(before) if before else None, counts, sources)
    charges, afters, pickups, pre_read, boundaries = [], [], [], [], []
    pairs, by_model = {1: [], 3: []}, defaultdict(list)
    projects, paired_projects, matched_models, response_ids = set(), set(), set(), set()
    dates = {"read": [], "compact": []}
    for sid, segments in groups.items():
        events = list(_timeline(segments, response_ids, counts))
        if not events:
            continue
        counts["threads_with_events"] += 1
        cwd = segments[0][1]
        compact_ids = {e.key for e in events if e.kind == "compact" and e.key}
        first_compact = None
        for i, boundary, req, window in _boundaries(sid, events, compact_ids, counts):
            boundaries.append(boundary)
            if first_compact is None:
                counts["threads_with_compacts"] += 1
                first_compact = (i, req, window)
            if req:
                charges.append(req.tokens)
                if window:
                    afters.append(window[0].tokens)

        first = next((e.turn for e in events if e.kind == "start"), None)
        idx = next((i for i, e in enumerate(events) if e.kind == "doc" and e.turn == first), None)
        if idx is None or (first_compact and first_compact[0] <= idx):
            continue
        h = _following(events, idx, compact_ids)
        if not h:
            continue
        if cwd:
            projects.add(cwd)
        pickups.append(h[0].tokens)
        if events[idx].head is not None:
            counts["comparable_head"] += 1
            counts["matching_head"] += int(events[idx].head)
        lead = [e.tokens for e in events[:idx] if e.kind == "req" and e.turn == first]
        if lead:
            pre_read.append(combine(lead))
        if not first_compact or not first_compact[1]:
            continue
        compact_idx, _, c = first_compact
        for k, rows in pairs.items():
            if min(len(h), len(c)) < k:
                continue
            models = {e.model for e in h[:k] + c[:k]}
            if len(models) != 1 or None in models:
                continue
            if cwd:
                paired_projects.add(cwd)
            matched_models.update(models)
            pair = (combine([e.tokens for e in h[:k]]), combine([e.tokens for e in c[:k]]))
            rows.append(pair)
            if k == 3:
                by_model[h[0].model].append(pair)
                dates["read"].append(events[idx].time[:10])
                dates["compact"].append(events[compact_idx].time[:10])

    counts.update(compact_boundaries=len(boundaries), pickup_workdirs=len(projects),
                  matched_workdirs=len(paired_projects), matched_models=len(matched_models),
                  deduplicated_requests=len(response_ids))
    counts.setdefault("threads_with_events", 0)
    within = {str(k): comparison(rows) for k, rows in pairs.items()}
    for k, rows in pairs.items():
        within[str(k)]["combined"] = describe([combine([h, c]) for h, c in rows])
    within["3"]["by_model"] = {model: comparison(rows) for model, rows in sorted(by_model.items())}
    summary = dict(
        counts=dict(counts),
        paired_three_dates_utc={k: [min(v), max(v)] if v else [] for k, v in dates.items()},
        compact_linked_requests=describe(charges),
        after_compact_same_turn=describe(afters),
        after_handoff_same_turn=describe(pickups),
        before_first_document_return=describe(pre_read),
        within_thread=within,
    )
    return summary, sorted(boundaries, key=lambda b: b["timestamp"])
