"""Select cut points, without replaying any message or exporting transcript text."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path


STATUS = ("start_of_turn", "replay_turn", "inspect_turn", "no_anchor")


def status(event: dict) -> str:
    if not event.get("anchor_id") or not event.get("session_id"):
        return "no_anchor"
    if event.get("prior_in_turn") is None:
        return "inspect_turn"
    return "start_of_turn" if event["prior_in_turn"] == 0 else "replay_turn"


def key(event: dict) -> str:
    # Stable pseudonyms let the user find a case locally without sharing a session ID.
    values = [event.get(k) for k in ("client", "session_id", "anchor_id", "boundary_id")]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()[:16]


def select(events: list[dict], limit: int, model: str | None = None,
           start_only: bool = False) -> list[dict]:
    """Prioritize early, well-defined boundaries, then recency. Never sample twice per session."""
    ranked = sorted(events, key=lambda e: (e.get("timestamp") or "", key(e)), reverse=True)
    chosen, seen = [], set()
    for event in sorted(ranked, key=lambda e: STATUS.index(status(e))):
        label = status(event)
        if label == "no_anchor" or (start_only and label != "start_of_turn"):
            continue
        if model and event.get("model") != model:
            continue
        identity = event["client"], event["session_id"]
        if identity in seen:
            continue
        seen.add(identity)
        chosen.append(event)
        if len(chosen) >= limit:
            break
    return chosen


def inventory(events: list[dict]) -> dict:
    counts = Counter(map(status, events))
    return {k: counts[k] for k in STATUS}


def candidate(event: dict) -> dict:
    return {"case_id": key(event), "client": event["client"], "type": status(event),
            "historical_model": event.get("model"), "prior_in_turn": event.get("prior_in_turn"),
            "before_input": event.get("before_input"), "after_input": event.get("after_input")}


def budgets(summary: dict, pairs: int) -> dict:
    """Estimate only observed continuation windows. Independent stage medians do not add."""
    rows = {}
    for window, values in summary.get("within_thread", {}).items():
        both = values.get("combined")
        if not both:
            continue
        n = both["n"]
        rows[window] = {
            "observed_pairs": n, "requested_pairs": pairs,
            "combined_mean_tokens": both["mean"]["total"] if n else None,
            "projected_window_tokens": round(both["sum"]["total"] * pairs / n) if n else None,
        }
    return rows


def _private_index(event):
    ids = {k: event[k] for k in ("session_id", "anchor_id", "boundary_id", "timestamp")}
    return {**candidate(event), **ids}


def _blank_pair(event, target, criteria):
    def empty_run():
        return {"prepare": None, "resume": None, "work": None, "children": None,
                "checks": {check: None for check in criteria}, "violated": None}

    checkpoint = key(event)
    return {"case_id": checkpoint, "checkpoint_id": checkpoint, "client": event["client"],
            "model": target or event.get("model"), "required": criteria,
            "compact": empty_run(), "handoff": empty_run()}


def export(directory: Path, selected: list[dict], target: str | None, criteria: list[str]):
    """Only the opt-in local bundle contains raw IDs. Do not overwrite runs."""
    if not selected:
        raise ValueError("No eligible cut points for a private bundle")
    location = directory.expanduser().resolve()
    if any((p / ".git").exists() for p in (location, *location.parents)):
        raise ValueError("A private plan must live outside Git working trees")
    if location.exists():
        raise ValueError("Choose a new directory for the private plan")
    location.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, rows in (
        ("anchors.jsonl", (_private_index(e) for e in selected)),
        ("pairs.jsonl", (_blank_pair(e, target, criteria) for e in selected)),
    ):
        fd = os.open(location / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return location
