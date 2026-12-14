"""Local, read-only log parsing and common accounting conventions."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from statistics import median


def utc_stamp(value: str) -> str:
    """Normalize ISO timestamps for comparisons, including offset-aware cutoffs."""
    if not isinstance(value, str):
        raise ValueError("Expected a timestamp")
    # Python <=3.10 accepts only 3 or 6 fractional digits.
    value = re.sub(r"(?<=:\d\d)\.(\d+)(?=Z|[+-])",
                   lambda m: "." + m[1][:6].ljust(6, "0"), value)
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if dt.tzinfo is None:
            raise ValueError()
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise ValueError("Use an ISO 8601 timestamp with an offset or Z") from None


@contextmanager
def _stream(path: Path):
    if path.suffix != ".zst":
        with path.open("rb") as fp:
            yield fp
        return
    exe = shutil.which("zstd")
    if not exe:
        raise ValueError("Install the zstd CLI to include compressed transcripts")
    with subprocess.Popen([exe, "-qdc", "--", str(path)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc.stdout
        finally:
            # A caller can close a child-agent transcript after just its metadata.
            proc.stdout.close()
        if proc.wait() != 0:
            raise ValueError("Could not read a compressed transcript. Check zstd and file integrity.")


def records(path: Path, before: str | None, counts: Counter, *, token_counts=False):
    """Stream objects, retaining undated metadata and counting incomplete rows."""
    cutoff = utc_stamp(before) if before else None
    if path.is_symlink():
        counts["skipped_symlinks"] += 1
        return
    with _stream(path) as fp:
        for line in fp:
            if line.isspace():
                continue
            # Skip high-volume Codex display events only with a known outer envelope.
            if line.startswith(b'{"timestamp":"'):
                start = line[:128]
                if b'","type":"event_msg","payload":{"type":"' in start:
                    if not (token_counts and b'"token_count"' in start) and not any(tag in start for tag in (
                        b'"task_started"', b'"task_complete"', b'"turn_aborted"',
                        b'"turn_started"', b'"turn_complete"', b'"turn_completed"', b'"task_aborted"'
                    )):
                        continue
                if b'","type":"response_item","payload":{"type":"message",' in start:
                    continue
            try:
                item = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                counts["invalid_rows"] += 1
                continue
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                counts["invalid_rows"] += 1
                continue
            if item.get("timestamp") is not None:
                try:
                    item["timestamp"] = utc_stamp(item["timestamp"])
                except ValueError:
                    counts["invalid_timestamps"] += 1
                    continue
                if cutoff and item["timestamp"] >= cutoff:
                    continue
            yield item


def doc_shape(out: str) -> bool:
    """A structural match is a pickup candidate, never proof of a skill invocation."""
    return all(re.search(pattern, out, re.I) for pattern in (
        r"\b1\.\s*Objective and scope", r"\b2\.\s*Verified current state",
        r"\b9\.\s*Next concrete task", r"\b11\.\s*Handoff history"))


def read_call(cmd: str) -> bool:
    if not isinstance(cmd, str):
        return False
    cmd = cmd.replace("\\n", "\n")
    return bool(re.search(r"handoff\.md\b", cmd, re.I)
                and re.search(r"\b(cat|head|tail|sed|less|read_text|read_file|open|"
                              r"Get-Content|readFileSync|readFile)\b", cmd, re.I))


def doc_head(out: str, commit: str | None) -> bool | None:
    if not isinstance(commit, str) or not commit:
        return None
    header = re.split(r"\b1\.\s*Objective and scope", out.replace("\\n", "\n"), flags=re.I)[0]
    ids = re.findall(r"(?im)\bHEAD\s*[:：]\s*[\x60'\"]?([a-f0-9]{7,40})\b", header)
    return commit.lower().startswith(ids[0].lower()) if len(set(ids)) == 1 else None


def usage(raw: dict, claude: bool = False) -> dict:
    """Split cache reads out of input. Reasoning tokens already count as output."""
    if not isinstance(raw, dict):
        raise ValueError("Missing token usage")

    def count(key, default=None):
        value = raw.get(key, default)
        if type(value) is not int or value < 0:
            raise ValueError("Invalid or missing token count")
        return value

    cached = count("cache_read_input_tokens" if claude else "cached_input_tokens", 0)
    inp, out = count("input_tokens"), count("output_tokens")
    if claude:
        inp += cached + count("cache_creation_input_tokens", 0)
    elif count("total_tokens", inp + out) != inp + out:
        raise ValueError("Inconsistent Codex token total")
    if cached > inp:
        raise ValueError("Invalid cache breakdown")
    return dict(input=inp, cache_read=cached, non_read_input=inp-cached,
                output=out, total=inp+out)


def med(values):
    return median(values) if values else None


def combine(rows):
    return {k: sum(r[k] for r in rows) for k in rows[0]} if rows else None


def describe(rows):
    totals = combine(rows) or {}
    return {"n": len(rows), "medians": {k: med([r[k] for r in rows]) for k in totals},
            "sum": totals, "mean": {k: v / len(rows) for k, v in totals.items()}}


def comparison(pairs):
    h = [a for a, b in pairs]
    c = [b for a, b in pairs]
    keys = h[0] if h else {}
    return dict(handoff=describe(h), compact=describe(c),
                handoff_lower_count={k: sum(a[k] < b[k] for a, b in pairs) for k in keys},
                handoff_higher_count={k: sum(a[k] > b[k] for a, b in pairs) for k in keys},
                handoff_minus_compact_median={k: med([a[k]-b[k] for a, b in pairs]) for k in keys})
