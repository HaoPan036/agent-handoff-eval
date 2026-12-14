"""Inspect previously recorded turns. Never send a prompt or replay a tool call."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import re

from . import planning, replay_claude, replay_codex
from .common import utc_stamp
from .scoring import read_rows
from .snapshot import inspect_snapshot


_ADAPTERS = {"codex": replay_codex, "claude": replay_claude}
_STATUSES = ("unverified", "interrupted", "needs_review", "needs_environment", "text_candidate")
_EVIDENCE = ("anchor_found", "boundary_found", "ordered", "next_user_found")
_DEPENDENCIES = {"filesystem", "network", "gui", "subagent", "external"}
_INVALID = {
    "conflicting_records", "missing_or_reversed_anchor", "non_adjacent_turn", "turn_mismatch",
    "prior_request_mismatch", "timestamp_mismatch", "usage_mismatch", "missing_user_prompt",
    "late_user_input", "no_user_before_compaction", "session_mismatch", "missing_session",
    "non_root_thread",
}
_REVIEW = {
    "multiple_user_messages", "queued_human_input", "unattributed_user", "multiple_compactions",
    "invalid_log_rows", "conflicting_usage_rows", "unattributed_history", "partial_history",
    "non_auto_compaction", "other_warning",
}
_WARNINGS = _INVALID | _REVIEW | {
    "turn_aborted", "turn_unfinished", "missing_native_usage", "missing_compact_usage",
    "missing_git_evidence", "retained_segment_history",
}


def _load(path: Path) -> list[dict]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a local anchors JSONL file")
    seen, sessions, rows = set(), set(), []
    for n, row in enumerate(read_rows(path), 1):
        if not isinstance(row, dict) or row.get("client") not in ("codex", "claude"):
            raise ValueError(f"Anchor {n} needs a supported client")
        for field in ("session_id", "anchor_id", "boundary_id"):
            value = row.get(field)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_:+.-]{1,256}", value):
                raise ValueError(f"Anchor {n} has an invalid identifier")
        if row.get("case_id") != planning.key(row):
            raise ValueError(f"Anchor {n} has a mismatched case_id")
        identity = row["client"], row["session_id"]
        if row["case_id"] in seen or identity in sessions:
            raise ValueError(f"Anchor {n} repeats a case or session")
        if (row.get("type") != "start_of_turn" or type(row.get("prior_in_turn")) is not int
                or row["prior_in_turn"] != 0):
            raise ValueError("Replay requires a plan generated with --start-only")
        utc_stamp(row.get("timestamp"))
        for field in ("before_input", "after_input"):
            value = row.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"Anchor {n} has an invalid input count")
        seen.add(row["case_id"])
        sessions.add(identity)
        rows.append(row)
    if not rows:
        raise ValueError("No replay anchors supplied")
    return rows


def _usage(value) -> dict | None:
    if not isinstance(value, dict) or "total" not in value:
        return None
    keys = ("input", "cache_read", "non_read_input", "output", "total")
    result = {key: value[key] for key in keys if key in value}
    if any(type(v) is not int or v < 0 for v in result.values()):
        return None
    return result


def _status(case: dict) -> str:
    if not case["verified"]:
        return "unverified"
    if not case["turn_complete"]:
        return "interrupted"
    if case["user_messages"] != 1 or case["attachments"] or _REVIEW.intersection(case["warnings"]):
        return "needs_review"
    if case["tool_calls"] or case["dependencies"] or case["tracked_files"]:
        return "needs_environment"
    return "text_candidate"


def _public(anchor: dict, raw: dict) -> dict:
    """Copy only known scalar measurements and fixed codes, never arbitrary log strings."""
    case = {"case_id": anchor["case_id"], "client": anchor["client"]}
    for key in (*_EVIDENCE, "turn_complete", "summary_available"):
        case[key] = raw.get(key) is True
    for key in ("user_messages", "attachments", "native_requests", "tool_calls", "tracked_files"):
        value = raw.get(key)
        case[key] = value if type(value) is int and value >= 0 else 0
    for key in ("backup_files_found", "backup_files_missing", "backup_unrecorded"):
        if type(raw.get(key)) is int and raw[key] >= 0:
            case[key] = raw[key]
    for key in ("native_usage", "compact_usage", "first_usage"):
        case[key] = _usage(raw.get(key))
    if raw.get("trigger") in ("auto", "manual", "other"):
        case["trigger"] = raw["trigger"]
    warnings = {w if w in _WARNINGS else "other_warning" for w in raw.get("warnings", [])}
    case["warnings"] = sorted(warnings)
    case["dependencies"] = sorted({d if d in _DEPENDENCIES else "other"
                                   for d in raw.get("dependencies", [])})
    history, prompt = raw.get("_history"), raw.get("_prompt")
    case["history_messages"] = len(history) if isinstance(history, list) else 0
    case["prompt_chars"] = len(prompt) if isinstance(prompt, str) and prompt.strip() else 0
    case["verified"] = (all(case[k] for k in _EVIDENCE) and case["prompt_chars"] > 0
                        and not _INVALID.intersection(warnings))
    case["status"] = _status(case)
    return case


def _summary(cases: list[dict]) -> dict:
    statuses = Counter(case["status"] for case in cases)
    verified = [case for case in cases if case["verified"]]
    summary = dict(cases=len(cases), verified=len(verified), new_tokens=0,
                   statuses={key: statuses[key] for key in _STATUSES},
                   commits_found=sum(c["snapshot"]["commit_found"] for c in verified),
                   snapshots_available=sum(c["snapshot"]["available"] for c in verified),
                   snapshots_exported=sum(c["snapshot"]["exported"] for c in verified))
    for key in ("native_usage", "compact_usage"):
        totals = [c[key]["total"] for c in verified if c[key] is not None]
        summary[key] = {"n": len(totals), "total": sum(totals) if totals else None}
    return summary


def _output(path: Path) -> Path:
    if path.is_symlink() or os.path.lexists(path):
        raise ValueError("Choose a new snapshots directory")
    path = path.resolve()
    if any(os.path.lexists(p / ".git") for p in path.parents) or path.name.casefold() == ".git":
        raise ValueError("Keep snapshots outside Git working trees")
    path.mkdir(mode=0o700)
    return path


def inspect_plan(anchors: Path, roots: dict[str, Path], trusted_root: Path | None = None,
                 snapshots: Path | None = None) -> dict:
    """Recheck each saved boundary and summarize verified historical costs only."""
    if snapshots is not None and (trusted_root is None or not trusted_root.is_dir()):
        raise ValueError("Snapshot export requires an explicit trusted root directory")
    rows = _load(anchors)
    recovered = {}
    for client, adapter in _ADAPTERS.items():
        group = [row for row in rows if row["client"] == client]
        root = roots.get(client)
        if group and root is not None and root.is_dir() and not root.is_symlink():
            if client == "claude" and "file_history" in roots:
                recovered.update(adapter.recover(root, group, file_history_root=roots["file_history"]))
            else:
                recovered.update(adapter.recover(root, group))

    cases = []
    output = None
    for anchor in rows:
        raw = recovered.get(anchor["case_id"], {"warnings": ["missing_session"]})
        case = _public(anchor, raw)
        if case["verified"]:
            if snapshots is not None and output is None:
                output = _output(snapshots)
            case["snapshot"] = inspect_snapshot(
                raw.get("_cwd"), raw.get("_commit"), trusted_root=trusted_root,
                destination=output / case["case_id"] if output else None,
            )
        else:
            case["snapshot"] = dict(status="not_checked", commit_found=False, available=False, files=0,
                                    exported=False, dirty_state_verified=False)
        cases.append(case)
    return {"kind": "replay", "cases": cases, "summary": _summary(cases)}
