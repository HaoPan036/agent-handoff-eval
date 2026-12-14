"""Best-effort, bounded capture diagnostics. Never log arbitrary event payloads."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import stat
import time


_CURRENT = "capture-events.jsonl"
_PREVIOUS = "capture-events.previous.jsonl"
_LIMIT = 1024 * 1024
_EVENTS = {"baseline", "pre_hook", "workspace", "boundary", "poll", "upgrade"}
_OUTCOMES = {
    "started", "checked", "upgraded", "ignored", "busy", "io_error", "invalid_event", "failed",
    "paused", "duplicate", "full", "pending_pre", "observed_after", "confirmed_pre",
    "unsupported_source", "outside_history", "sidechain", "short_file", "unreadable_record",
    "missing_session", "invalid_cut", "bad_marker", "historical", "session_mismatch",
    "unknown_directory", "too_late", "excluded", "not_git", "out_of_scope",
    "ready", "partial", "unsupported", "timeout", "error",
}
_COUNTS = ("files", "errors", "deferred", "oversized", "emitted", "changes", "excluded")


def _regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600)


def _append(store, line):
    import fcntl

    # Serialize rollover and append on the same directory inode. A busy log must
    # not hold up a native compaction hook.
    if store.resolve() != store or len(line) > _LIMIT:
        return
    directory = os.open(store, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return
        deadline = time.monotonic() + 0.02
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.001)
        try:
            current = os.stat(_CURRENT, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current:
            if not _regular(current):
                return
            if current.st_size + len(line) > _LIMIT:
                try:
                    if not _regular(os.stat(_PREVIOUS, dir_fd=directory, follow_symlinks=False)):
                        return
                except FileNotFoundError:
                    pass
                os.replace(_CURRENT, _PREVIOUS, src_dir_fd=directory, dst_dir_fd=directory)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(_CURRENT, flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if _regular(info) and info.st_size + len(line) <= _LIMIT:
                if os.write(fd, line) != len(line):
                    os.ftruncate(fd, info.st_size)
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def emit(store, event, outcome, *, client=None, counts=None):
    """Filter even internal reason codes so exception text cannot enter the journal."""
    try:
        if event not in _EVENTS:
            return
        row = dict(time=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                   event=event, outcome=outcome if outcome in _OUTCOMES else "unknown")
        if client in ("codex", "claude"):
            row["client"] = client
        if counts:
            for key in _COUNTS:
                value = counts.get(key)
                if type(value) is int and value >= 0:
                    row[key] = value
        _append(store, (json.dumps(row, separators=(",", ":")) + "\n").encode())
    except Exception:
        # The journal is diagnostic only. Preserve sample writes and cursor retries.
        pass
