"""Incrementally locate desktop log boundaries. The caller serializes polls and captures."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Callable


_MAX_LINE = 32 * 1024**2
_MAX_BYTES = 64 * 1024**2
_SECONDS = 2.0
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _files(root, client, counts):
    """Ignore archived, compressed, nested Claude agent and symlinked histories."""
    if root.is_symlink():
        return
    base = root / "sessions" if client == "codex" else root
    stack = [(base, 0)]
    while stack:
        directory, depth = stack.pop()
        if directory.is_symlink():
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if depth < (5 if client == "codex" else 1):
                            stack.append((Path(entry.path), depth + 1))
                    elif (entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False)
                          and (client == "codex" or (depth == 1 and not entry.name.startswith("agent-")))):
                        info = entry.stat(follow_symlinks=False)
                        yield Path(entry.path), info
        except FileNotFoundError:
            continue
        except OSError:
            counts["errors"] += 1


def _open(path, info):
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        actual = os.fstat(fd)
        if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(info, actual):
            raise OSError("File changed during discovery")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _tail(stream, end):
    # Detect truncation followed by regrowth between polls without retaining log text.
    n = min(64, end)
    stream.seek(end - n)
    data = stream.read(n)
    if len(data) != n:
        raise OSError("File changed during discovery")
    return hashlib.sha256(data).hexdigest()[:32]


def _main_codex(stream):
    stream.seek(0)
    line = stream.readline(1024 * 1024)
    if not line.endswith(b"\n"):
        return False
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return False
    if not isinstance(row, dict) or row.get("type") != "session_meta":
        return False
    meta = row.get("payload")
    return (isinstance(meta, dict) and meta.get("source") in ("cli", "vscode")
            and not any(meta.get(k) for k in ("parent_thread_id", "forked_from_id", "agent_path")))


def _marker(client, raw):
    if (b'"compacted"' if client == "codex" else b'"compact_boundary"') not in raw:
        return False
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    if not isinstance(row, dict) or row.get("isSidechain"):
        return False
    if client == "codex":
        return row.get("type") == "compacted" and isinstance(row.get("payload"), dict)
    return row.get("type") == "system" and row.get("subtype") == "compact_boundary"


def _scan(stream, client, info, prev, counts, deadline, remaining):
    end = info.st_size
    offsets = []
    if prev and end >= prev[1] and prev[3] == _tail(stream, prev[1]):
        pos, skipping = prev[0], prev[4]
    else:
        pos, skipping = 0, False
    counts["scanned"] += 1
    if client == "codex" and not _main_codex(stream):
        return [end, end, info.st_mtime_ns, _tail(stream, end), False], offsets, 0
    stream.seek(pos)
    used = 0
    while pos < end and used < remaining and time.monotonic() < deadline:
        raw = stream.readline(min(_MAX_LINE + 1, end - pos))
        if not raw:
            raise OSError("File changed while reading")
        used += len(raw)
        if skipping or len(raw) > _MAX_LINE:
            if not skipping:
                counts["oversized"] += 1
            skipping = not raw.endswith(b"\n")
        elif not raw.endswith(b"\n"):
            # Re-read this row only after the writer appends the rest.
            break
        elif _marker(client, raw):
            offsets.append(pos)
        pos += len(raw)
    else:
        if pos < end:
            counts["deferred"] += 1
            end = pos  # mark the unread suffix as pending, even on an unchanged file
    return [pos, end, info.st_mtime_ns, _tail(stream, end), skipping], offsets, used


def _load(file, counts):
    if file.is_symlink():
        raise ValueError("Cursor must be a regular file")
    try:
        data = json.loads(file.read_bytes())
        if not isinstance(data, dict):
            raise ValueError
        for records in data.values():
            if not isinstance(records, dict):
                raise ValueError
            for item in records.values():
                if (not isinstance(item, list) or len(item) != 5
                        or not all(type(i) is int and i >= 0 for i in item[:3])
                        or item[0] > item[1] or not isinstance(item[3], str)
                        or not isinstance(item[4], bool)):
                    raise ValueError
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        counts["errors"] += 1
        return {}  # Unknown cursor coverage must never trigger a history import.


def _save(file, data):
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".cursor-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as dest:
            json.dump(data, dest, separators=(",", ":"))
        os.replace(tmp, file)
    finally:
        Path(tmp).unlink(missing_ok=True)


def poll(roots: dict[str, Path], state: Path, emit: Callable[[str, Path, int], None]) -> dict:
    """Baseline each source at EOF, then deliver byte offsets for complete new markers.

    The caller holds a lock and deduplicates event identities, including redelivery
    after an interrupted callback. Only the caller may decide sample eligibility.
    """
    if state.is_symlink() or not state.is_dir():
        raise ValueError("Missing private cursor directory")
    counts = dict(files=0, baselined=0, scanned=0, emitted=0, errors=0, deferred=0, oversized=0)
    file = state / "cursor.json"
    old = _load(file, counts)
    updated = dict(old)
    deadline, remaining = time.monotonic() + _SECONDS, _MAX_BYTES
    for client in ("codex", "claude"):
        root = roots.get(client)
        if root is None:
            continue
        source = client + "-" + hashlib.sha256(os.fsencode(root.absolute())).hexdigest()[:16]
        previous = old.get(source, {})
        current = {}
        for path, info in _files(root, client, counts):
            key = f"{info.st_dev}-{info.st_ino}"
            if key in current:
                continue
            counts["files"] += 1
            prev = previous.get(key)
            if prev:
                current[key] = prev
                if prev[1:3] == [info.st_size, info.st_mtime_ns]:
                    continue
            if source in old and (remaining <= 0 or time.monotonic() >= deadline):
                counts["deferred"] += 1
                continue
            try:
                with _open(path, info) as stream:
                    if source not in old:
                        end = info.st_size
                        current[key] = [end, end, info.st_mtime_ns, _tail(stream, end), False]
                        counts["baselined"] += 1
                        continue
                    cursor, offsets, used = _scan(stream, client, info, prev, counts, deadline, remaining)
                    remaining -= used
            except OSError:
                counts["errors"] += 1
                continue
            for offset in offsets:
                emit(client, path, offset)
                counts["emitted"] += 1
            current[key] = cursor
        updated[source] = current
    if updated != old:
        _save(file, updated)
    return counts
