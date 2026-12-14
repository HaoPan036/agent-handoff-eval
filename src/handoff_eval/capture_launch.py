"""Optional per-user macOS timer for local checkpoint discovery."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile


def _label(store):
    key = hashlib.sha256(os.fsencode(store.resolve())).hexdigest()[:16]
    return "org.agent-handoff-eval.capture." + key


def _invoke(*args):
    try:
        result = subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=10, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError("Timed out checking the capture LaunchAgent") from None
    return result.returncode


def _target(store):
    return f"gui/{os.getuid()}/{_label(store)}"


def loaded(store: Path) -> bool:
    """A registered timer need not have a process running between polls."""
    return sys.platform == "darwin" and _invoke("print", _target(store)) == 0


def _definition(store, argv):
    if sys.platform != "darwin":
        raise ValueError("The LaunchAgent timer requires macOS")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv)
            or not Path(argv[0]).is_absolute()):
        raise ValueError("Expected absolute capture executable and argument list")
    label = _label(store)
    folder = Path.home() / "Library" / "LaunchAgents"
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("Refusing a linked LaunchAgents directory")
    data = plistlib.dumps(dict(Label=label, ProgramArguments=argv, StartInterval=60,
                                Umask=0o077, StandardOutPath=os.devnull, StandardErrorPath=os.devnull))
    return folder / (label + ".plist"), data


def _matches(path, expected):
    """Only manage our exact, unmodified job. Never replace user-authored files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and not info.st_mode & 0o022 and info.st_size == len(expected)):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if os.path.samestat(os.fstat(fd), info) and handle.read(len(expected) + 1) == expected:
                return True
    raise ValueError("Unrecognized capture LaunchAgent. Existing definition was preserved")


def _install(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".capture-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(fd)
        os.link(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def enable(store: Path, argv: list[str]) -> None:
    """Install without replacing any existing job or modifying disabled overrides."""
    path, data = _definition(store, argv)
    exists = _matches(path, data)
    if loaded(store):
        if not exists:
            raise ValueError("A different LaunchAgent already uses the capture label")
        return
    if not exists:
        _install(path, data)
    try:
        result = _invoke("bootstrap", f"gui/{os.getuid()}", str(path))
        if result and not loaded(store):
            raise ValueError("Could not register the capture LaunchAgent")
    except (ValueError, OSError):
        if not exists and _matches(path, data):
            path.unlink()
        raise


def disable(store: Path, argv: list[str]) -> None:
    """Boot out only our job, then remove the unchanged plist from the login folder."""
    path, data = _definition(store, argv)
    exists = _matches(path, data)
    if loaded(store):
        if not exists:
            raise ValueError("Cannot verify ownership of the loaded capture LaunchAgent")
        if _invoke("bootout", _target(store)) and loaded(store):
            raise ValueError("Could not unregister the capture LaunchAgent")
    if exists and _matches(path, data):
        path.unlink()
