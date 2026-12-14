"""Register one synchronous PreCompact command without editing client trust."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

from .scoring import _unique_object


def _entry(command):
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError("Invalid capture hook command")
    return {"hooks": [{"type": "command", "command": command, "timeout": 8}]}


def _nonfinite(_):
    raise ValueError("Nonfinite JSON number")


def _check_directory(directory):
    # macOS exposes temporary folders via the system-owned /var and /tmp aliases.
    directory = directory.absolute()
    for folder in (directory, *directory.parents):
        if folder.is_symlink() and folder.parent != Path("/"):
            raise ValueError("Refusing linked hook directory")


def _read(path):
    """Never follow a link or block on a named pipe. Keep source bytes in memory."""
    _check_directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}, None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("Expected an owned, regular hook file")
        data = source.read()
    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                            parse_constant=_nonfinite)
        if not isinstance(result, dict):
            raise ValueError()
    except (ValueError, RecursionError):
        raise ValueError("Invalid hook configuration JSON") from None
    return result, (info.st_dev, info.st_ino, info.st_ctime_ns, data)


def _groups(config):
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Invalid hooks section")
    groups = hooks.get("PreCompact", [])
    if not isinstance(groups, list) or any(
            not isinstance(group, dict) or not isinstance(group.get("hooks"), list)
            or any(not isinstance(h, dict) for h in group["hooks"]) for group in groups):
        raise ValueError("Invalid PreCompact hooks")
    return groups


def registered(path: Path, command: str) -> bool:
    """Check configuration only. Neither client trust nor actual delivery is implied."""
    try:
        return _entry(command) in _groups(_read(path)[0])
    except (OSError, ValueError, AttributeError):
        return False


@contextmanager
def _lock(directory):
    import fcntl
    _check_directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _replace(path, previous, obj):
    """Compare the original again immediately before publishing the new bytes."""
    temp = None
    try:
        if obj is not None:
            encoded = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
            name = path.with_name(".capture-" + secrets.token_hex(12))
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            temp = name
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(fd)
        if _read(path)[1] != previous:
            raise ValueError("Hook settings changed during configuration")
        if obj is None:
            path.unlink()
        elif previous is None:
            os.link(temp, path)
        else:
            os.replace(temp, path)
            temp = None
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def _change(path, client, command, state, remove):
    config, previous = _read(path)
    groups = _groups(config)
    request = _entry(command)
    key = hashlib.sha256(json.dumps([client, str(path.absolute()), command]).encode()).hexdigest()
    receipt = state / ("hook-" + key + ".json")
    metadata, saved = _read(receipt)
    matching = [h for group in groups for h in group["hooks"] if h.get("command") == command]
    if remove:
        if not matching:
            if saved:
                _replace(receipt, saved, None)
            return "not_registered"
        if not saved or len(matching) != 1 or request not in groups:
            return "preserved"
        if (metadata.keys() != {"file", "hooks", "event"}
                or any(type(flag) is not bool for flag in metadata.values())):
            raise ValueError("Invalid capture hook receipt")
        groups.remove(request)
        if not groups and not metadata["event"]:
            del config["hooks"]["PreCompact"]
        if not config["hooks"] and not metadata["hooks"]:
            del config["hooks"]
        _replace(path, previous, config if config or metadata["file"] else None)
        _replace(receipt, saved, None)
        return "removed"

    if matching:
        return "already_registered" if request in groups else "preserved"
    # Store only which containers existed, never the user's settings or command.
    flags = {"file": previous is not None, "hooks": "hooks" in config,
             "event": "PreCompact" in config.get("hooks", {})}
    config.setdefault("hooks", {}).setdefault("PreCompact", []).append(request)
    _replace(path, previous, config)
    _replace(receipt, saved, flags)
    return "installed"


def configure(paths: dict[str, Path], commands: dict[str, str], state: Path, *,
              remove: bool = False) -> dict[str, str]:
    """Install or remove our exact, separately owned hook group in each client."""
    if os.name != "posix" or paths.keys() != commands.keys():
        raise ValueError("Expected POSIX client paths and matching commands")
    result = {}
    try:
        with ExitStack() as locks:
            # Cooperating installers may share a config directory or use different state roots.
            directories = {state.absolute()} | {path.absolute().parent for path in paths.values()}
            for directory in sorted(directories):
                locks.enter_context(_lock(directory))
            # Catch malformed settings before changing either client.
            for client, path in paths.items():
                _entry(commands[client])
                _groups(_read(path)[0])
            for client, path in paths.items():
                result[client] = _change(path, client, commands[client], state, remove)
    except OSError:
        raise ValueError("Cannot safely update hook files. Check directories and concurrent edits.") from None
    return result
