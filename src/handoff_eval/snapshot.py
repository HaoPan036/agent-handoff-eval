"""Verify a local Git commit without checking it out or trusting repository config."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Timer
import unicodedata


_MAX_ENTRIES = 10_000
_MAX_BYTES = 128 * 1024 * 1024
_MAX_OBJECT = 16 * 1024 * 1024
_MAX_DEPTH = 32
_TIMEOUT = 30


class _Reject(Exception):
    pass


def _inside(path: Path, root: Path) -> Path:
    if str(path).startswith(("//", "\\\\")):
        raise _Reject("untrusted")
    path = path.resolve()
    if not path.is_relative_to(root):
        raise _Reject("untrusted")
    return path


def _pointer(path: Path, root: Path, prefix: str = "") -> Path:
    """Follow only bounded, local Git metadata for linked worktrees."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise _Reject("untrusted")
    text = path.read_text(encoding="utf-8").rstrip("\r\n")
    if not text.startswith(prefix) or not text[len(prefix):] or "\n" in text:
        raise _Reject("untrusted")
    return _inside(path.parent / text[len(prefix):], root)


def _objects(marker: Path, root: Path) -> Path:
    if marker.is_symlink():
        raise _Reject("untrusted")
    git = marker if marker.is_dir() else _pointer(marker, root, "gitdir: ")
    if (git / "commondir").exists():
        git = _pointer(git / "commondir", root)
    db = git / "objects"
    if (db.is_symlink() or (db / "info").is_symlink() or (db / "pack").is_symlink()
            or os.path.lexists(db / "info/alternates")):
        raise _Reject("untrusted")
    if not db.is_dir():
        raise _Reject("commit_unavailable")
    if (db / "pack").is_dir() and any(p.is_symlink() for p in (db / "pack").iterdir()):
        raise _Reject("untrusted")
    return db


def _entries(data: bytes):
    """Parse raw tree components so a malicious name cannot become a path."""
    seen = set()
    pos = 0
    while pos < len(data):
        end = data.find(b"\0", pos)
        if end < pos or end + 21 > len(data):
            raise _Reject("unsupported_tree")
        mode, _, raw = data[pos:end].partition(b" ")
        if not 0 < len(raw) <= 255:
            raise _Reject("unsupported_tree")
        name = raw.decode("utf-8", errors="surrogateescape")
        key = unicodedata.normalize("NFKC", name).casefold()
        # Check literal stream separators before folding U+FF1A into ASCII ':'.
        if (mode not in (b"40000", b"100644", b"100755") or not name.isprintable()
                or not key or key in seen or key in (".", "..", ".git", "git~1")
                or ":" in name or key.endswith((" ", ".")) or re.search(r'[/\\\x00-\x1f\x7f]', key)
                or re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", key)):
            raise _Reject("unsupported_tree")
        seen.add(key)
        yield mode == b"40000", name, data[end + 1:end + 21].hex()
        pos = end + 21


def _copy(proc, db: Path, commit: str, out: Path | None, report: dict) -> int:
    remaining = _MAX_BYTES
    files = entries = 0

    def read(oid: str, kind: bytes) -> bytes:
        nonlocal remaining
        prefix = db / oid[:2]
        paths = [prefix / oid[2:]] if len(oid) == 40 else prefix.glob(oid[2:] + "*")
        if prefix.is_symlink() or any(p.is_symlink() for p in paths):
            raise _Reject("untrusted")
        proc.stdin.write(oid.encode("ascii") + b"\n")
        proc.stdin.flush()
        header = proc.stdout.readline(128).split()
        if len(header) != 3 or header[1] != kind or not header[0].startswith(oid.encode()):
            raise _Reject("commit_unavailable" if kind == b"commit" else "unsupported_tree")
        size = int(header[2])
        if not 0 <= size <= min(remaining, _MAX_OBJECT):
            raise _Reject("too_large")
        remaining -= size
        data = proc.stdout.read(size)
        digest = hashlib.sha1(kind + b" " + header[2] + b"\0", usedforsecurity=False)
        digest.update(data)
        if len(data) != size or proc.stdout.read(1) != b"\n" or digest.hexdigest().encode() != header[0]:
            raise _Reject("unsupported_tree")
        return data

    def visit(oid: str, directory: Path | None, depth: int):
        nonlocal files, entries
        if depth > _MAX_DEPTH:
            raise _Reject("too_large")
        for tree, name, child in _entries(read(oid, b"tree")):
            entries += 1
            if entries > _MAX_ENTRIES:
                raise _Reject("too_large")
            target = directory / name if directory else None
            if tree:
                if target:
                    target.mkdir(mode=0o700)
                visit(child, target, depth + 1)
            else:
                files += 1
                blob = read(child, b"blob")
                if target:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(blob)

    tree = re.match(rb"tree ([0-9a-f]{40})\n", read(commit, b"commit"))
    if not tree:
        raise _Reject("commit_unavailable")
    report["commit_found"] = True
    visit(tree[1].decode("ascii"), out, 0)
    return files


def _verify(db: Path, commit: str, out: Path | None, report: dict) -> int:
    # Git sees only empty metadata and the local object store. No original
    # config, refs, hooks, worktree, filters, credentials or remote definitions.
    git = shutil.which("git", path=os.defpath)
    if not git:
        raise _Reject("git_unavailable")
    env = dict(PATH=os.defpath, GIT_DIR=".", GIT_OBJECT_DIRECTORY=str(db),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "HEAD").write_bytes(b"ref: refs/heads/unused\n")
        (Path(tmp) / "refs").mkdir()
        with subprocess.Popen([git, "cat-file", "--batch"], cwd=tmp, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            deadline = Timer(_TIMEOUT, proc.kill)
            deadline.start()
            try:
                count = _copy(proc, db, commit, out, report)
                proc.stdin.close()
                if proc.wait():
                    raise _Reject("error")
                return count
            finally:
                deadline.cancel()
                if proc.poll() is None:
                    proc.kill()


def _new_destination(path: Path, db: Path) -> Path:
    try:
        if path.name.casefold() in ("", ".", "..", ".git") or path.is_symlink():
            raise _Reject("invalid_destination")
        path = path.parent.resolve(strict=True) / path.name
        if path.is_relative_to(db.parent) or any(os.path.lexists(p / ".git") for p in path.parents):
            raise _Reject("invalid_destination")
        path.mkdir(mode=0o700)
        return path
    except (OSError, RuntimeError, ValueError):
        raise _Reject("invalid_destination") from None


def inspect_snapshot(cwd: str | None, commit: str | None, *, trusted_root: Path | None = None,
                     destination: Path | None = None) -> dict:
    """Verify tracked bytes only. Historical uncommitted state cannot be certified."""
    report = dict(commit_found=False, available=False, files=0, exported=False,
                  dirty_state_verified=False)
    output = None
    try:
        if not isinstance(cwd, str) or not cwd.strip():
            raise _Reject("missing_cwd")
        path = Path(cwd)
        if not path.is_absolute() or cwd.startswith(("//", "\\\\")) or "\0" in cwd or len(cwd) > 4096:
            raise _Reject("untrusted")
        root = trusted_root.resolve() if trusted_root is not None else None
        if root and not root.is_dir():
            raise _Reject("untrusted")
        path = _inside(path, root) if root else path.resolve()
        if not path.is_dir():
            raise _Reject("cwd_unavailable")
        for depth, parent in enumerate((path, *path.parents)):
            if depth > _MAX_DEPTH:
                raise _Reject("untrusted")
            marker = parent / ".git"
            if os.path.lexists(marker):
                break
            if parent == root:
                raise _Reject("not_git")
        else:
            raise _Reject("not_git")
        if not commit:
            raise _Reject("missing_commit")
        if not isinstance(commit, str) or not re.fullmatch("[a-fA-F0-9]{7,40}", commit):
            raise _Reject("invalid_commit")
        if root is None:
            raise _Reject("untrusted")
        db = _objects(marker, root)
        if destination is not None:
            output = _new_destination(destination, db)
        files = _verify(db, commit.lower(), output, report)
        report.update(status="ready", available=True, files=files, exported=output is not None)
    except _Reject as exc:
        report["status"] = str(exc)
    except (OSError, RuntimeError, ValueError):
        report["status"] = "error"
    finally:
        if output and not report["exported"]:
            shutil.rmtree(output, ignore_errors=True)
    return report
