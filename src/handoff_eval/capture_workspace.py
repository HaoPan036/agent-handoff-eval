"""Bounded local Git overlays. The returned manifest and blobs are private."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from threading import Timer
import time
import unicodedata

from . import snapshot


_MAX_CHANGES = 100
_MAX_FILE = 256 * 1024
_MAX_BYTES = 2 * 1024 * 1024
_MAX_META = 2 * 1024 * 1024
_MAX_INDEX = 16 * 1024 * 1024
_TIMEOUT = 4
_CODE = set((".py .pyi .js .ts .jsx .tsx .mjs .cjs .mts .cts .rs .go .c .cpp .cc .h .hpp "
             ".cs .java .kt .kts .scala .swift .php .rb .ex .exs .sh .bash .zsh .fish .ps1 "
             ".css .scss .html .vue .svelte .dart .lua .r .jl .clj .hs .zig .m .mm").split())
_SENSITIVE_PATH = re.compile(
    r"(?:^|[._/-])(?:secrets?|private|tokens?|passwords?|credentials?|auth|config|settings|"
    r"api[_-]?keys?|id_rsa|id_ed25519|env|keychain|wallet|accounts?|finance|ledger)(?:[._/-]|$)"
    r"|账[本户号目]|财务|密码|密钥|结算|日记", re.I)
_SENSITIVE_DATA = re.compile(
    rb"-----BEGIN [^\r\n]{0,48}PRIVATE KEY-----|"
    rb"(?:api[_-]?key|access[_-]?key|secret[\w-]{0,48}|passw(?:or)?d|token|authorization|cookie|"
    rb"private[_-]?key|credentials?)['\"]?\s*[:=]\s*\S|"
    rb"\bbearer\s+[\w.-]{6,}|://[^\s/:]+:[^\s/]+@|"
    rb"\b(?:sk-[\w-]{15,}|gh[pousr]_[a-z0-9]{16,}|github_pat_\w+|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    rb"xox[baprs]-[\w-]{12,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)|"
    rb"(?<!\d)(?:\d[ -]?){15,19}(?!\d)", re.I)
_SHA1 = re.compile(r"[a-f0-9]{40}")
_MODE = {"100644", "100755"}


class _Skip(Exception):
    pass


def _valid_path(name):
    if not isinstance(name, str) or not name.isprintable() or len(name) > 4096 or ":" in name:
        return False
    parts = name.split("/")
    if len(parts) > 32:
        return False
    for part in parts:
        folded = unicodedata.normalize("NFKC", part).casefold()
        if (not folded or folded.startswith(".") or folded.endswith((" ", "."))
                or folded == "git~1" or "/" in folded or "\\" in folded):
            return False
    return not _SENSITIVE_PATH.search(name) and Path(name).suffix.lower() in _CODE


def _validate_content(data):
    if len(data) > _MAX_FILE:
        raise _Skip("large")
    try:
        data.decode("utf-8")
    except UnicodeError:
        raise _Skip("binary") from None
    if b"\0" in data or _SENSITIVE_DATA.search(data):
        raise _Skip("binary_or_sensitive")


def _read(path, limit):
    # Reject redirection, special files, multi-link files and changes during a read.
    if not path.is_absolute() or ".." in path.parts or path.anchor.startswith("//"):
        raise _Skip("unsafe_path")
    with ExitStack() as stack:
        parent = None
        for component in path.parent.parts:
            parent = os.open(component, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Skip("unsafe_file")
        if info.st_size > limit:
            raise _Skip("large")
        data = os.read(fd, info.st_size + 1)
        if info.st_size != len(data) or info.st_mtime_ns != os.fstat(fd).st_mtime_ns:
            raise _Skip("changed")
        return data, "100755" if info.st_mode & stat.S_IXUSR else "100644"


def _write(target, data):
    with os.fdopen(os.open(target, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)


def _metadata(root, trusted):
    marker = root / ".git"
    if marker.is_symlink():
        raise _Skip("unsafe_git")
    if marker.is_dir():
        return marker, marker
    # Only accept linked worktrees with mutually consistent Git metadata.
    header = _read(marker, 4096)[0].decode().rstrip("\r\n")
    if not header.startswith("gitdir: "):
        raise _Skip("unsafe_git")
    git = (root / header[8:]).absolute()
    common = git.parent.parent
    if (".." in git.parts or not git.is_relative_to(trusted) or not common.is_relative_to(trusted)
            or git.resolve(strict=True) != git or common.name != ".git" or git.parent.name != "worktrees"
            or _read(git / "commondir", 4096)[0].strip() != b"../.."
            or _read(git / "gitdir", 4096)[0].decode().strip() != str(marker)):
        raise _Skip("unsafe_git")
    return git, common


def _head(git, common):
    value = _read(git / "HEAD", 4096)[0].decode().strip()
    if value.startswith("ref: refs/heads/"):
        ref = value[5:]
        if not ref.isprintable() or "\\" in ref or any(p in {"", ".", ".."} for p in ref.split("/")):
            raise _Skip("invalid_ref")
        try:
            value = _read(common / ref, 4096)[0].decode().strip()
        except FileNotFoundError:
            if not (common / "packed-refs").is_file():
                raise _Skip("no_commit")
            lines = _read(common / "packed-refs", _MAX_META)[0].decode().splitlines()
            value = next((line[:40] for line in lines if line[40:] == " " + ref), "")
    if not _SHA1.fullmatch(value):
        raise _Skip("no_commit")
    return value


def _runner(root, tmp, db, deadline):
    # No original config, hooks, filters, external diff tools, remotes or lazy fetch.
    binary = shutil.which("git", path=os.defpath)
    if not binary:
        raise _Skip("git_missing")
    env = dict(PATH=os.defpath, GIT_DIR=str(tmp), GIT_OBJECT_DIRECTORY=str(db),
               GIT_WORK_TREE=str(root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_ATTR_NOSYSTEM="1", LC_ALL="C")

    def run(*args, limit=_MAX_META):
        if args[0] == "cat-file":
            prefix = db / args[-1][:2]
            if prefix.is_symlink() or (prefix / args[-1][2:]).is_symlink():
                raise _Skip("unsafe_object")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        with subprocess.Popen([binary, *args], env=env, cwd=root, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            timer = Timer(remaining, proc.kill)
            timer.start()
            try:
                data = proc.stdout.read(limit + 1)
                if len(data) > limit:
                    raise _Skip("large")
                rc = proc.wait()
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if rc:
                    raise _Skip("git_failed")
                return data
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()

    return run


def _dirty(row):
    if row.startswith("? "):
        yield row[2:], "untracked", None, None
        return
    if not row.startswith("1 "):
        raise _Skip("conflict")
    _, xy, sub, before, staged, current, _, oid, name = row.split(" ", 8)
    if (sub != "N..." or len(xy) != 2 or set(xy) - set("AMD.")
            or {before, staged, current} - _MODE - {"000000"}):
        raise _Skip("unsupported_mode")
    if xy[0] != ".":
        yield name, "index", staged, oid
    if xy[1] != ".":
        yield name, "worktree", current, None


def _record(report, dest, run, name, layer, mode, oid):
    if not _valid_path(name):
        raise _Skip("path_or_type")
    if len(report["changes"]) >= _MAX_CHANGES:
        raise _Skip("change_limit")
    sha = None
    data = b""
    if mode == "000000":
        mode = None
    else:
        if layer == "index":
            if not _SHA1.fullmatch(oid):
                raise _Skip("invalid_oid")
            data = run("cat-file", "blob", oid, limit=_MAX_FILE)
            header = b"blob %d\0" % len(data)
            if hashlib.sha1(header + data, usedforsecurity=False).hexdigest() != oid:
                raise _Skip("invalid_blob")
        else:
            data, mode = _read(Path(report["root"]) / name, _MAX_FILE)
        _validate_content(data)
        sha = hashlib.sha256(data).hexdigest()
        if not (dest / sha).exists():
            if report["bytes"] + len(data) > _MAX_BYTES:
                raise _Skip("byte_limit")
            _write(dest / sha, data)
            report["bytes"] += len(data)
    report["changes"].append(dict(path=name, layer=layer, mode=mode, sha256=sha, bytes=len(data)))


def _capture(root, dest, report, deadline, trusted):
    git, common = _metadata(root, trusted)
    db = snapshot._objects(common, common)
    commit = report["commit"] = _head(git, common)
    index_time = (git / "index").lstat().st_mtime_ns
    index = _read(git / "index", _MAX_INDEX)[0]
    skipped = report["skipped"]
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        (tmp / "refs").mkdir()
        _write(tmp / "HEAD", commit.encode() + b"\n")
        _write(tmp / "index", index)
        # A newer copy can make same-size, same-tick edits look clean to Git.
        # Preserve the original racy-clean window without hashing the entire tree.
        os.utime(tmp / "index", ns=(index_time, index_time))
        exclude = common / "info/exclude"
        if os.path.lexists(exclude):
            (tmp / "info").mkdir()
            _write(tmp / "info/exclude", _read(exclude, _MAX_FILE)[0])
        run = _runner(root, tmp, db, deadline)
        entries = run("ls-files", "-v", "--stage", "-z").split(b"\0")
        if any(e and not e.startswith((b"H 100644 ", b"H 100755 ")) for e in entries):
            skipped["special_index"] += 1
        status = run("status", "--porcelain=v2", "-z", "--untracked-files=all",
                     "--ignore-submodules=all", "--no-renames")
        for row in status.split(b"\0"):
            if not row:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                for args in _dirty(row.decode("utf-8")):
                    _record(report, dest, run, *args)
            except _Skip as e:
                skipped[str(e)] += 1
            except TimeoutError:
                raise
            except (ValueError, OSError):
                skipped["unreadable"] += 1
        if commit != _head(git, common) or _read(git / "index", _MAX_INDEX)[0] != index:
            skipped["repository_changed"] += 1


def capture(cwd: Path, dest: Path, *, trusted_root: Path | None = None) -> dict:
    """Write source overlays only to an existing private directory outside Git."""
    report = dict(status="unsupported", root=None, commit=None, cwd_rel=None, changes=[],
                  skipped=Counter(), bytes=0)
    try:
        cwd, dest = cwd.absolute(), dest.absolute()
        if (os.name != "posix" or cwd.resolve(strict=True) != cwd or not cwd.is_dir()
                or dest.resolve(strict=True) != dest or not dest.is_dir() or any(dest.iterdir())
                or dest.stat().st_mode & 0o077 or dest.stat().st_uid != os.getuid()
                or any(os.path.lexists(p / ".git") for p in (dest, *dest.parents))):
            raise _Skip("unsafe_directory")
        trusted = trusted_root.resolve(strict=True) if trusted_root is not None else None
        if trusted is not None and not cwd.is_relative_to(trusted):
            raise _Skip("untrusted")
        root = next((p for p in (cwd, *cwd.parents)
                     if (trusted is None or p.is_relative_to(trusted)) and os.path.lexists(p / ".git")), None)
        if root is None:
            report["status"] = "not_git"
            return report
        report.update(root=str(root), cwd_rel=str(cwd.relative_to(root)))
        _capture(root, dest, report, time.monotonic() + _TIMEOUT, trusted or root)
        report["status"] = "partial" if report["skipped"] else "ready"
    except (_Skip, snapshot._Reject) as exc:
        report["skipped"][str(exc)] += 1
    except TimeoutError:
        report["status"] = "timeout"
    except (ValueError, OSError, RuntimeError):
        report["status"] = "error"
    return report


def _overlay(manifest, blobs):
    changes, data, seen = manifest["changes"], {}, set()
    if not isinstance(changes, list) or len(changes) > _MAX_CHANGES:
        raise ValueError
    result, total = [], 0
    for row in changes:
        name, layer, sha, mode, size = (row[k] for k in ("path", "layer", "sha256", "mode", "bytes"))
        if (layer not in ("index", "worktree", "untracked") or not _valid_path(name)
                or type(size) is not int or not 0 <= size <= _MAX_FILE):
            raise ValueError
        key = (layer == "index", unicodedata.normalize("NFKC", name).casefold())
        if key in seen:
            raise ValueError
        seen.add(key)
        if mode is None:
            if sha is not None or size or layer == "untracked":
                raise ValueError
        else:
            if mode not in _MODE or not re.fullmatch("[0-9a-f]{64}", sha):
                raise ValueError
            if sha not in data:
                raw, _ = _read(blobs / sha, _MAX_FILE)
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError
                _validate_content(raw)
                data[sha] = raw
                total += len(raw)
                if total > _MAX_BYTES:
                    raise ValueError
            if size != len(data[sha]):
                raise ValueError
        result.append((layer != "index", mode is not None, name, data.get(sha)))
    if total != manifest["bytes"] or type(manifest["bytes"]) is not int:
        raise ValueError
    # Delete before adding within each layer, then apply worktree changes over the index.
    return sorted(result)


def restore(manifest: dict, blobs: Path, destination: Path, *, trusted_root: Path) -> dict:
    """Apply verified overlays exclusively to a fresh, isolated commit export."""
    created = False
    try:
        if manifest["status"] != "ready" or manifest["skipped"]:
            raise ValueError
        root, rel, commit = Path(manifest["root"]), Path(manifest["cwd_rel"]), manifest["commit"]
        blobs, destination = blobs.absolute(), destination.absolute()
        if (not root.is_absolute() or root.resolve(strict=True) != root
                or not root.is_relative_to(trusted_root.resolve(strict=True))
                or not (root / ".git").exists() or not _SHA1.fullmatch(commit)
                or rel.is_absolute() or ".." in rel.parts or "\\" in str(rel)
                or blobs.resolve(strict=True) != blobs or not blobs.is_dir()
                or destination.parent.resolve(strict=True) != destination.parent):
            raise ValueError
        overlay = _overlay(manifest, blobs)
        base = snapshot.inspect_snapshot(str(root), commit, trusted_root=trusted_root,
                                         destination=destination)
        if not base["exported"]:
            raise ValueError
        created = True
        for _, present, name, raw in overlay:
            path = destination / name
            if path.resolve() != path:
                raise ValueError
            if not present:
                path.unlink()
                parent = path.parent
                while parent != destination and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            else:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if path.exists():
                    path.unlink()
                _write(path, raw)
        if not (destination / rel).is_dir():
            raise ValueError
        return dict(status="ready", files=sum(p.is_file() for p in destination.rglob("*")),
                    changes=len(overlay), cwd_rel=str(rel))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, _Skip):
        if created:
            shutil.rmtree(destination, ignore_errors=True)
        raise ValueError("A complete, verified snapshot and a fresh destination are required") from None
