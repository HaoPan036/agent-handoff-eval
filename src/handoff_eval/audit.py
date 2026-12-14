"""Reconcile recorded main-session usage without assigning it to experimental arms."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from . import __version__, claude, codex, planning
from .common import records, usage


def _same(path, original):
    if path.is_symlink() or not path.is_file():
        return False
    current = path.stat()
    return (os.path.samestat(current, original) and current.st_size == original.st_size
            and current.st_mtime_ns == original.st_mtime_ns)


def _load(client, files, before, counts, expected):
    """Read the selected files once for both meters. Discard non-metering content."""
    rows = []
    sid = expected
    if not files or (client == "claude" and len(files) != 1):
        raise ValueError("Missing or ambiguous transcript")
    for path, stamp in files:
        if not _same(path, stamp):
            raise ValueError("Changed source")
        stream = records(path, before, counts, token_counts=True)
        if client == "codex":
            first = next(stream, {})
            meta = first.get("payload")
            if (first.get("type") != "session_meta" or not isinstance(meta, dict)
                    or not isinstance(meta.get("id"), str) or not meta["id"]
                    or meta.get("source") not in ("cli", "vscode") or meta.get("parent_thread_id")
                    or meta.get("forked_from_id") or meta.get("agent_path")
                    or (sid and sid != meta["id"])):
                raise ValueError("Expected segments from one main session")
            sid = meta["id"]
        for row in stream:
            kind = row["type"]
            if client == "claude":
                if any(row.get(k) for k in ("isSidechain", "isCompactSummary", "isMeta",
                                            "isVisibleInTranscriptOnly", "isApiErrorMessage")):
                    continue
                if before and not row.get("timestamp") and kind in ("assistant", "system"):
                    counts["undated_rows"] += 1
                    continue
                if row.get("sessionId"):
                    if not isinstance(row["sessionId"], str) or (sid and sid != row["sessionId"]):
                        raise ValueError("Mixed sessions")
                    sid = row["sessionId"]
                if kind == "assistant":
                    message = row.get("message")
                    if isinstance(message, dict):
                        message = {k: message[k] for k in ("id", "usage", "stop_reason") if k in message}
                    rows.append(dict(type=kind, timestamp=row.get("timestamp"), message=message,
                                     requestId=row.get("requestId")))
                elif kind == "system" and row.get("subtype") == "compact_boundary":
                    rows.append(dict(type=kind, timestamp=row.get("timestamp"), uuid=row.get("uuid"),
                                     subtype="compact_boundary"))
                continue
            payload = row.get("payload")
            if not isinstance(payload, dict):
                if kind in ("token_usage_record", "compacted"):
                    counts["invalid_requests"] += 1
                continue
            if kind == "token_usage_record" and not payload.get("thread_id"):
                counts["invalid_requests"] += 1
                continue
            if payload.get("thread_id") not in (None, sid):
                continue
            if kind == "event_msg" and payload.get("type") not in (
                "token_count", "task_started", "turn_started", "task_complete", "turn_complete",
                "turn_completed", "turn_aborted", "task_aborted"
            ):
                continue
            if kind in ("turn_context", "token_usage_record", "compacted", "event_msg"):
                if not row.get("timestamp"):
                    counts["undated_rows"] += 1
                    continue
                fields = ("turn_id", "response_id", "thread_id", "usage", "type", "info", "compaction_response_id")
                rows.append(dict(timestamp=row.get("timestamp"), type=kind,
                                 payload={k: payload[k] for k in fields if k in payload}))
        if not _same(path, stamp):
            raise ValueError("Changed source")
    if client == "codex":
        rows.sort(key=lambda r: r.get("timestamp") or "")
    return sid, rows


def _ledger(client, files, before, sid, rows, counts, reasons):
    if client == "claude":
        requests, windows = claude._trace_rows(files[0][0], before, counts, iter(rows))
        tokens = [v.tokens["total"] for v in requests.values() if v.tokens]
        if windows:
            reasons.add("unmetered_compaction")
        if rows:
            final = rows[-1].get("message")
            if isinstance(final, dict) and final.get("stop_reason") == "tool_use":
                reasons.add("open_turn")
        return tokens, None

    events = list(codex._events(rows, sid, None, before, counts))
    charged, opened = {}, set()
    for e in events:
        if e.kind == "start":
            opened.add(e.turn)
        elif e.kind in ("end", "abort"):
            opened.discard(e.turn)
        elif e.kind == "req":
            if charged.setdefault(e.key, e.tokens) != e.tokens:
                reasons.add("conflicting_usage_rows")
    if opened:
        reasons.add("open_turn")
    if rows:
        last = rows[-1]
        if last["type"] in ("token_usage_record", "compacted"):
            reasons.add("pending_request")
        elif last["type"] == "turn_context" or last["payload"].get("type") in ("task_started", "turn_started"):
            reasons.add("open_turn")
    compacts = {e.key for e in events if e.kind == "compact"}
    if compacts and not compacts.issubset(charged):
        reasons.add("unmetered_compaction")
    total = (sum(charged[k]["total"] for k in compacts)
             if compacts and compacts.issubset(charged) else None)
    return [t["total"] for t in charged.values()], total


def _counter(rows, reasons):
    """Cumulative readings are snapshots, not incremental charges."""
    last = None
    for row in rows:
        p = row["payload"]
        if row["type"] != "event_msg" or p.get("type") != "token_count":
            continue
        info = p.get("info")
        if not isinstance(info, dict) or info.get("total_token_usage") is None:
            continue
        try:
            current = usage(info["total_token_usage"])["total"]
        except ValueError:
            reasons.add("invalid_counter")
            return None
        if last is not None and current < last:
            reasons.add("counter_reset")
            return None
        last = current
    return last


def session(client, files, before=None, *, expected=None, executable=None):
    counts, reasons = Counter(), set()
    result = dict(client=client, request_total=None, requests=0, compaction_total=None,
                  status="review", counter_total=None, counter_delta=None, reasons=[])
    try:
        sid, rows = _load(client, files, before, counts, expected)
    except (OSError, ValueError):
        result["reasons"] = ["source_unavailable_or_changed"]
        return result
    tokens, compact = _ledger(client, files, before, sid, rows, counts, reasons)
    result.update(request_total=sum(tokens) if tokens else None, requests=len(tokens),
                  compaction_total=compact)
    for code in ("invalid_rows", "invalid_timestamps", "undated_rows", "invalid_requests",
                 "invalid_boundaries", "conflicting_usage_rows", "missing_request_ids", "invalid_usage_rows",
                 "invalid_messages"):
        if counts[code]:
            reasons.add(code)
    counter = _counter(rows, reasons) if client == "codex" else None
    result["counter_total"] = counter
    if counter is not None and tokens:
        result["counter_delta"] = counter - result["request_total"]
    if not tokens:
        reasons.add("missing_request_usage")
    if result["counter_delta"]:
        reasons.add("counter_mismatch")
        if compact and result["counter_delta"] == -compact:
            reasons.add("possible_compaction_gap")
    if executable is not None:
        from .tokscale import check
        other = check(executable, client, rows)
        result["tokscale"] = other
        result["tokscale_delta"] = None
        if other["status"] != "ok":
            reasons.add("tokscale_" + other["status"])
        elif tokens:
            result["tokscale_delta"] = other["total"] - result["request_total"]
            if result["tokscale_delta"]:
                reasons.add("tokscale_mismatch")
            if other["requests"] != len(tokens):
                reasons.add("request_count_mismatch")
        elif counter is not None and counter != other["total"]:
            reasons.add("counter_vs_tokscale_mismatch")
    differences = {"counter_mismatch", "tokscale_mismatch", "request_count_mismatch",
                   "counter_vs_tokscale_mismatch"}
    compared = counter is not None or result.get("tokscale", {}).get("status") == "ok"
    if reasons.intersection({"open_turn", "pending_request", "conflicting_usage_rows", "counter_reset"}):
        result["status"] = "review"
    elif reasons.intersection(differences):
        result["status"] = "mismatch"
    elif tokens and compared and not reasons:
        result["status"] = "matched"
    elif tokens and not compared and not reasons.difference({"unmetered_compaction"}):
        result["status"] = "recorded_only"
    elif counter is not None and reasons == {"missing_request_usage"}:
        result["status"] = "counter_only"
    result["reasons"] = sorted(reasons)
    return result


def _create(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8")


def check_plan(directory: Path, selected, sources, before=None, *, executable=None):
    """Emit case-by-case progress and a separate report. Never populate blank scores."""
    cases = []
    with _create(directory / "events.jsonl") as journal:
        def emit(event, **fields):
            stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            print(json.dumps(dict(time=stamp, event=event, **fields)), file=journal, flush=True)

        emit("started", sessions=len(selected), version=__version__)
        for item in selected:
            client, key = item["client"], planning.key(item)
            emit("checking", case_id=key, client=client)
            ref = item["session_id"] if client == "codex" else item["boundary_id"]
            case = session(client, sources.get((client, ref)), before,
                           expected=item["session_id"], executable=executable)
            case["case_id"] = key
            cases.append(case)
            emit("checked", **case)
        summary = dict(sessions=len(cases), statuses=dict(Counter(c["status"] for c in cases)),
                       sessions_with_unmetered_compaction=sum(
                           "unmetered_compaction" in c["reasons"] for c in cases))
        report = dict(kind="token_audit", scope="main_session", before_utc=before, cases=cases,
                      summary=summary, version=__version__)
        with _create(directory / "audit.json") as output:
            json.dump(report, output, indent=2)
            output.write("\n")
        emit("finished", **summary)
    return summary
