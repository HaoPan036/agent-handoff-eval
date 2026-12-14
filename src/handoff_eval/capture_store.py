"""Local compaction samples. Only a matching native boundary confirms an attempt."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from . import capture_journal, capture_observe, capture_source, capture_workspace


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def private(path):
    if path.is_symlink() or any(os.path.lexists(p / ".git") for p in (path, *path.parents)):
        raise ValueError("Choose a private directory outside Git")
    path.mkdir(exist_ok=True, parents=True, mode=0o700)
    info = path.stat()
    if path.resolve() != path or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Capture directories must be private, owned by you and free of links")
    return path


@contextmanager
def lock(directory):
    import fcntl
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def save(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a local record")
    try:
        item = json.loads(path.read_bytes())
        if isinstance(item, dict):
            return item
    except (ValueError, RecursionError):
        pass
    raise ValueError("Invalid local record")


def roots(config):
    return {k: Path(p) for k, p in config["roots"].items()}


def sample(store, name):
    if not re.fullmatch(r"[a-f0-9]{20}", name):
        raise ValueError("Invalid sample ID")
    directory = store / "samples" / name
    if directory.is_symlink() or directory.resolve() != directory:
        raise ValueError("Invalid sample directory")
    return read(directory / "sample.json")


def samples(store):
    for directory in sorted((store / "samples").glob("*")):
        if re.fullmatch(r"[a-f0-9]{20}", directory.name):
            yield sample(store, directory.name)


def _workspace(config, cwd, blobs, after):
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or "\0" in cwd:
        return dict(status="unknown_directory")
    if after and (datetime.now(timezone.utc) - datetime.fromisoformat(
            after["timestamp"][:-1] + "+00:00")).total_seconds() > 180:
        return dict(status="too_late")
    path = Path(cwd)
    for trusted in map(Path, config["workspaces"]):
        if not path.is_relative_to(trusted) or ".." in path.parts:
            continue
        excluded = [Path(p) for p in config.get("excluded", [])]
        if any(path.is_relative_to(p) for p in excluded):
            return dict(status="excluded")
        if path.resolve() != path or any(part.startswith(".") for part in path.relative_to(trusted).parts):
            continue
        git_root = next((p for p in (path, *path.parents) if os.path.lexists(p / ".git")), None)
        if not git_root:
            return dict(status="not_git")
        if any(p.is_relative_to(git_root) or git_root.is_relative_to(p) for p in excluded):
            return dict(status="excluded")
        if git_root.is_relative_to(trusted):
            return capture_workspace.capture(path, blobs, trusted_root=trusted)
    return dict(status="out_of_scope")


def _match(old, ref, root):
    """Require the same file, chronological order and unchanged prefix, with no intervening boundary."""
    prev, after = old["ref"], ref["boundary"]
    if prev["source"] != ref["source"] or prev["size"] > after["offset"]:
        return False
    delay = (datetime.fromisoformat(after["timestamp"][:-1] + "+00:00")
             - datetime.fromisoformat(old["captured_at"][:-1] + "+00:00")).total_seconds()
    if not -2 <= delay <= 900:
        return False
    if ref["limited"] and (not ref["events"] or prev["size"] < ref["events"][0][0]):
        return False
    if ref["invalid_rows"] or prev["invalid_rows"]:
        return False
    for field in ("turn_id", "trigger"):
        if (prev.get(field) not in (None, "unknown") and ref.get(field) not in (None, "unknown")
                and prev[field] != ref[field]):
            return False
    if any(start >= prev["size"] and k not in ("usage", "context") for start, _, k in ref["events"]):
        return False
    return capture_source.verify(prev, root)


def record(store, config, client, path, *, hook=None, offset=None):
    """Never treat worktree bytes seen after compaction as a pre-compaction state."""
    if (store / "paused").exists() or not config.get("enabled"):
        return "paused"
    captured = now()
    root = roots(config)[client]
    ref, cwd = capture_source.point(client, root, path, hook=hook, offset=offset,
                                    since=config["installed_at"])
    after = ref["boundary"]
    identity = [client, ref["session_id"], ref["source"], ref["size"], ref["digest"],
                after["id"] if after else config["installed_at"]]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20]
    location = private(store / "samples")
    with lock(location):
        live = read(store / "config.json")
        if ((store / "paused").exists() or not live["enabled"]
                or live["installed_at"] != config["installed_at"]):
            return "paused"
        existing = list(samples(store))
        if after:
            candidates = []
            for item in existing:
                prev = item["ref"]
                if (prev["client"], prev["session_id"]) != (client, ref["session_id"]):
                    continue
                if prev["boundary"]:
                    if prev["boundary"]["id"] == after["id"]:
                        return "duplicate"
                elif item["captured_at"] >= config["installed_at"] and _match(item, ref, root):
                    candidates.append(item)
            if candidates:
                item = max(candidates, key=lambda s: s["captured_at"])
                item["ref"]["boundary"] = after
                item["status"] = "confirmed_pre"
                save(location / item["id"] / "sample.json", item)
                return "confirmed_pre"
        if (location / key).exists():
            return "duplicate"
        if len(existing) >= config["max_samples"] or sum(
                s["workspace"].get("bytes", 0) for s in existing) >= config["max_bytes"]:
            return "full"
        status = "observed_after" if after else "pending_pre"
        with tempfile.TemporaryDirectory(dir=location) as tmp:
            work = Path(tmp) / "new"
            work.mkdir(mode=0o700)
            blobs = work / "blobs"
            blobs.mkdir(mode=0o700)
            workspace = _workspace(config, cwd, blobs, after)
            save(work / "events.json", {"events": ref["events"]})
            ref["counts"] = Counter(row[2] for row in ref.pop("events"))
            save(work / "sample.json", dict(version=1, id=key, captured_at=captured,
                                           ref=ref, workspace=workspace, status=status))
            work.rename(location / key)
    capture_journal.emit(store, "workspace", workspace["status"], client=client, counts={
        "changes": len(workspace.get("changes", [])),
        "excluded": sum(workspace.get("skipped", {}).values()),
    })
    return status


def hook_event(store, config, client, raw):
    """The actual command always exits zero without stdout, even on client schema changes."""
    result = "ignored"
    if (store / "paused").exists() or not config.get("enabled"):
        return
    capture_journal.emit(store, "pre_hook", "started", client=client)
    try:
        event = json.loads(raw)
        if isinstance(event, dict) and isinstance(event.get("transcript_path"), str):
            result = record(store, config, client, Path(event["transcript_path"]), hook=event)
    except capture_source.Skip as exc:
        result = str(exc)
    except BlockingIOError:
        result = "busy"
    except OSError:
        result = "io_error"
    except (KeyError, ValueError, TypeError, RecursionError):
        result = "invalid_event"
    capture_journal.emit(store, "pre_hook", result, client=client)
    save(store / ("last-" + client + ".json"), dict(time=now(), result=result))


def baseline(store, config):
    """Forget cursors only, at install or explicit resume. Never index the paused interval."""
    cursor = private(store / "cursor")
    with lock(cursor):
        (cursor / "cursor.json").unlink(missing_ok=True)
        info = capture_observe.poll(roots(config), cursor, lambda *_: None)
        save(store / "last-poll.json", dict(status="baseline", time=now(), log_files=info["files"],
                                           errors=info["errors"], outcomes={}))
    capture_journal.emit(store, "baseline", "checked", counts=info)


def poll(store, config):
    if (store / "paused").exists() or not config.get("enabled"):
        return {"status": "paused"}
    stats = Counter()

    def emit(client, path, offset):
        try:
            outcome = record(store, config, client, path, offset=offset)
        except capture_source.Skip as exc:
            outcome = str(exc)
        except (ValueError, TypeError, KeyError, RecursionError):
            outcome = "invalid_event"
        capture_journal.emit(store, "boundary", outcome, client=client)
        stats[outcome] += 1

    try:
        cursor = private(store / "cursor")
        with lock(cursor):
            info = capture_observe.poll(roots(config), cursor, emit)
            report = dict(status="checked", time=now(), log_files=info["files"],
                          errors=info["errors"], deferred=info["deferred"],
                          oversized=info["oversized"], outcomes=dict(stats))
            save(store / "last-poll.json", report)
    except Exception as exc:
        reason = "failed"
        if isinstance(exc, BlockingIOError):
            reason = "busy"
        elif isinstance(exc, OSError):
            reason = "io_error"
        capture_journal.emit(store, "poll", reason)
        raise
    if stats or info["errors"] or info["deferred"] or info["oversized"]:
        capture_journal.emit(store, "poll", "checked", counts=info)
    return report


def public(item):
    ref, workspace = item["ref"], item["workspace"]
    counts = ref["counts"]
    return dict(id=item["id"], captured_at=item["captured_at"], client=ref["client"],
                status=item["status"], trigger=ref["trigger"], workspace=workspace["status"],
                changes=len(workspace.get("changes", [])), excluded=sum(workspace.get("skipped", {}).values()),
                prefix_bytes=ref["size"], limited_index=ref["limited"], events=dict(counts))


def verify(store, config, item):
    from .capture_workspace import _overlay
    ref, workspace = item["ref"], item["workspace"]
    valid = capture_source.verify(ref, roots(config)[ref["client"]])
    blobs_ok = None
    if workspace["status"] == "ready":
        try:
            list(_overlay(workspace, store / "samples" / item["id"] / "blobs"))
            blobs_ok = True
        except (OSError, ValueError, KeyError, TypeError, capture_workspace._Skip):
            blobs_ok = False
    return dict(public(item), prefix_verified=valid, overlay_verified=blobs_ok)


def report(store, config):
    """Coverage, including failures and exclusions. No paths, task text, IDs or model calls."""
    grouped = {}
    for client in config["roots"]:
        grouped[client] = dict(samples=0, completed_boundaries=0, pre_hook_share=None,
                               status=Counter(), trigger=Counter(), workspace=Counter(),
                               confirmed_with_ready_workspace=0, restricted_indexes=0)
    for item in samples(store):
        case = public(item)
        if case["client"] not in grouped:
            continue
        row = grouped[case["client"]]
        row["samples"] += 1
        for field in ("status", "trigger", "workspace"):
            row[field][case[field]] += 1
        row["restricted_indexes"] += int(case["limited_index"])
        if case["status"] == "confirmed_pre" and case["workspace"] == "ready":
            row["confirmed_with_ready_workspace"] += 1
    for row in grouped.values():
        matched = row["status"]["confirmed_pre"]
        count = matched + row["status"]["observed_after"]
        row["completed_boundaries"] = count
        row["pre_hook_share"] = matched / count if count else None
    return dict(kind="capture_coverage", clients=grouped)


def export_plan(store, config, output, *, executable=None):
    """Bind verified pre-hooks to the standard replay format only after the subsequent request exists."""
    from . import claude, codex, planning
    candidates, selected, links, sources = {}, [], {}, {}
    for item in samples(store):
        if item["status"] != "confirmed_pre":
            continue
        ref = item["ref"]
        candidates[ref["client"], ref["session_id"], ref["boundary"]["id"]] = item
    for name, client in (("codex", codex), ("claude", claude)):
        if not any(k[0] == name for k in candidates):
            continue
        _, events = client.scan(roots(config)[name], sources=sources)
        matched = [e for e in events if (name, e["session_id"], e["boundary_id"]) in candidates
                   and e.get("after_input") is not None]
        for event in planning.select(matched, len(matched), start_only=True):
            item = candidates[name, event["session_id"], event["boundary_id"]]
            if capture_source.verify(item["ref"], roots(config)[name]):
                selected.append(event)
                links[planning.key(event)] = item["id"]
    if not selected:
        raise ValueError("No confirmed, verifiable start-of-turn samples with a continuation yet")
    from .audit import check_plan
    output = planning.export(output, selected, None, ["task_passed", "scope_preserved"])
    save(output / "samples.json", links)
    return dict(status="exported", cases=len(links), audit=check_plan(
        output, selected, sources, executable=executable))
