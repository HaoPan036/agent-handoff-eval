"""Install or inspect an opt-in, local-only capture service."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

from . import capture_hooks, capture_journal, capture_launch, capture_store as db, capture_workspace

_DEFAULT = Path.home() / ".local" / "share" / "agent-handoff-eval"
_LAUNCHER = b"""import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff_eval.cli import main
raise SystemExit(main())
"""


def arguments(commands):
    cmd = commands.add_parser("capture", help="local compaction checkpoints and workspace recovery")
    cmd.add_argument("--store", type=Path, default=_DEFAULT, help="private directory outside Git")
    actions = cmd.add_subparsers(dest="action", required=True)
    for action in ("install", "upgrade", "status", "list", "report", "poll", "hook", "pause", "resume",
                   "uninstall", "verify", "restore", "plan"):
        p = actions.add_parser(action)
        p.add_argument("--json", action="store_true")
        if action == "install":
            p.add_argument("--client", choices=("both", "codex", "claude"), default="both")
            p.add_argument("--watch", action="store_true", help="install a per-user macOS timer")
            p.add_argument("--exclude", action="append", type=Path, default=[],
                           help="skip code repositories intersecting these private paths")
            p.add_argument("--workspace-root", action="append", type=Path, default=[],
                           help="repeat for trusted code roots eligible for Git deltas")
        if action == "hook":
            p.add_argument("client", choices=("codex", "claude"))
        if action in ("verify", "restore"):
            p.add_argument("sample_id")
        if action == "restore":
            p.add_argument("--trusted-root", required=True, type=Path)
            p.add_argument("--to", required=True, type=Path, help="new private copy outside Git")
        if action == "plan":
            p.add_argument("--private-dir", required=True, type=Path)
            p.add_argument("--tokscale", type=Path, metavar="ABSOLUTE_PATH",
                           help="check with a trusted offline Tokscale during plan export only")


def _runtime_files(source):
    files = {"run.py": _LAUNCHER}
    for path in sorted(source.glob("*.py")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("Invalid runtime source")
        files["handoff_eval/" + path.name] = path.read_bytes()
    return files


def _digest(files):
    digest = hashlib.sha256()
    for name, content in files.items():
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()[:20]


def _bundle(store):
    """Use a content-addressed copy, independent of subsequent edits in a checkout."""
    files = _runtime_files(Path(__file__).parent)
    base = db.private(store / "runtime")
    directory = base / _digest(files)
    if not directory.exists():
        with tempfile.TemporaryDirectory(dir=base) as temp:
            new = Path(temp) / "build"
            (new / "handoff_eval").mkdir(parents=True, mode=0o700)
            new.chmod(0o700)
            for name, content in files.items():
                with (new / name).open("xb") as f:
                    f.write(content)
            new.rename(directory)
    db.private(directory)
    db.private(directory / "handoff_eval")
    if any((directory / n).is_symlink() or (directory / n).read_bytes() != b for n, b in files.items()):
        raise ValueError("Installed capture runtime failed its integrity check")
    return [sys.executable, "-I", "-S", "-B", str(directory / "run.py"), "capture", "--store", str(store)]


def _paths(config):
    return {k: Path(v) for k, v in config["settings"].items()}


def _commands(config):
    return {k: shlex.join(config["argv"] + ["hook", k]) for k in config["roots"]}


def _clients(client):
    paths, roots = {}, {}
    if client in ("codex", "both"):
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        paths["codex"], roots["codex"] = str(home / "hooks.json"), str(home)
    if client in ("claude", "both"):
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
        paths["claude"], roots["claude"] = str(home / "settings.json"), str(home / "projects")
    for path in map(Path, paths.values()):
        home = path.parent
        if not home.is_dir() or home.resolve() != home or any(
                os.path.lexists(p / ".git") for p in (home, *home.parents)):
            raise ValueError("Use an existing client home outside Git, without symlinks")
    return paths, roots


def _install(store, args):
    settings, roots = _clients(args.client)
    allowed = []
    for directory in args.workspace_root:
        path = directory.expanduser().resolve(strict=True)
        if not path.is_dir() or path == Path(path.anchor) or store.is_relative_to(path):
            raise ValueError("Select a project directory separate from the capture store")
        allowed.append(str(path))
    excluded = {str(path.expanduser().resolve()) for path in args.exclude}
    options = dict(settings=settings, roots=roots, workspaces=sorted(set(allowed)),
                   excluded=sorted(excluded),
                   watch=args.watch, argv=_bundle(store), max_samples=2000, max_bytes=512 * 1024**2)
    location = store / "config.json"
    if location.exists():
        prev = db.read(location)
        if prev["enabled"]:
            if any(prev[k] != v for k, v in options.items()):
                raise ValueError("Uninstall this capture configuration before replacing it. Samples are kept.")
            result = capture_hooks.configure(_paths(prev), _commands(prev), store)
            if prev["watch"]:
                capture_launch.enable(store, prev["argv"] + ["poll"])
            return dict(status="already_installed", hooks=result, watch=prev["watch"])
    config = dict(options, installed_at=db.now(), enabled=True)
    if args.watch and sys.platform != "darwin":
        raise ValueError("The background timer requires macOS. Use capture poll on this host.")
    db.save(location, dict(config, enabled=False))
    timer_created = False
    try:
        (store / "paused").unlink(missing_ok=True)
        db.baseline(store, config)
        hooks = capture_hooks.configure(_paths(config), _commands(config), store)
        if args.watch:
            existed = capture_launch.loaded(store)
            capture_launch.enable(store, config["argv"] + ["poll"])
            timer_created = not existed
        db.save(location, config)
    except Exception:
        try:
            if timer_created:
                capture_launch.disable(store, config["argv"] + ["poll"])
        finally:
            capture_hooks.configure(_paths(config), _commands(config), store, remove=True)
        raise
    return dict(status="installed", hooks=hooks, watch=args.watch, workspace_roots=len(allowed))


def _check_runtime(store, config):
    # A rollback may re-register the old timer. Never pass arbitrary saved argv to launchd.
    argv = config.get("argv")
    if not isinstance(argv, list) or len(argv) != 8 or not isinstance(argv[4], str):
        raise ValueError("Invalid installed capture command")
    runtime = Path(argv[4]).parent
    expected = [sys.executable, "-I", "-S", "-B", str(runtime / "run.py"), "capture", "--store", str(store)]
    package = runtime / "handoff_eval"
    if (argv != expected or runtime.parent != store / "runtime" or runtime.resolve() != runtime
            or package.is_symlink() or not package.is_dir()
            or {p.name for p in runtime.iterdir()} != {"run.py", "handoff_eval"}
            or any(p.suffix != ".py" for p in package.iterdir())
            or (runtime / "run.py").is_symlink() or not (runtime / "run.py").is_file()
            or (runtime / "run.py").read_bytes() != _LAUNCHER
            or _digest(_runtime_files(package)) != runtime.name):
        raise ValueError("Verify the original runtime and use the same Python executable to upgrade")
    for client, path in _paths(config).items():
        name = {"codex": "hooks.json", "claude": "settings.json"}.get(client)
        root = path.parent / "projects" if client == "claude" else path.parent
        if not path.is_absolute() or path.name != name or str(root) != config["roots"].get(client):
            raise ValueError("Invalid installed client settings")


def _upgrade(store, config):
    """Change runtime references only. Preserve the capture baseline and saved samples."""
    if not config.get("enabled"):
        raise ValueError("Capture is not installed")
    _check_runtime(store, config)
    updated = dict(config, argv=_bundle(store))
    changed = updated != config
    if changed:
        _check_runtime(store, updated)
    location = store / "config.json"
    with db.lock(db.private(store / "cursor")), db.lock(db.private(store / "samples")), \
            capture_hooks.upgrading(_paths(config), _commands(config), _commands(updated), store), \
            ExitStack() as rollback:
        if db.read(location) != config:
            raise ValueError("Capture configuration changed during upgrade")
        if changed and config["watch"]:
            if not capture_launch.loaded(store):
                raise ValueError("Expected a registered capture timer. Existing settings were preserved.")
            old, new = config["argv"] + ["poll"], updated["argv"] + ["poll"]
            rollback.callback(capture_launch.enable, store, old)
            capture_launch.disable(store, old)
            rollback.callback(capture_launch.disable, store, new)
            capture_launch.enable(store, new)
        if changed:
            db.save(location, updated)
        rollback.pop_all()
    if changed:
        capture_journal.emit(store, "upgrade", "upgraded")
    return dict(status="upgraded" if changed else "already_current", watch=config["watch"],
                runtime=Path(updated["argv"][4]).parent.name, paused=(store / "paused").exists())


def _status(store, config):
    summary = Counter()
    total = 0
    for item in db.samples(store):
        summary[item["status"]] += 1
        total += item["workspace"].get("bytes", 0)
    commands = _commands(config)
    registered = {k: capture_hooks.registered(p, commands[k]) for k, p in _paths(config).items()}
    state = "paused" if (store / "paused").exists() else "enabled"
    recent = {}
    for source in (*commands, "poll"):
        file = store / ("last-" + source + ".json")
        if file.exists():
            recent[source] = db.read(file)
    return dict(status=state if config["enabled"] else "uninstalled", registered=registered,
                runtime=Path(config["argv"][4]).parent.name,
                watch_loaded=bool(config["watch"] and capture_launch.loaded(store)),
                last=recent, samples=dict(summary), workspace_roots=len(config["workspaces"]),
                exclusions=len(config.get("excluded", [])), overlay_bytes=total, capacity_reached=sum(summary.values()) >= config["max_samples"]
                or total >= config["max_bytes"])


def run(args):
    store = args.store.expanduser().absolute()
    if args.action == "hook":
        try:
            if store.is_dir() and (store / "config.json").is_file():
                config = db.read(db.private(store) / "config.json")
                if args.client in config["roots"]:
                    db.hook_event(store, config, args.client, sys.stdin.buffer.read(2 * 1024**2))
        except Exception:
            # A hook must not block compaction or inject an error into the summary.
            pass
        return None
    if os.name != "posix":
        raise ValueError("Local capture currently requires POSIX")
    if args.action == "install":
        return _install(db.private(store), args)
    if not (store / "config.json").exists() and args.action == "status":
        return dict(status="not_installed")
    location = db.private(store) / "config.json"
    config = db.read(location)
    if args.action == "status":
        return _status(store, config)
    if args.action == "upgrade":
        return _upgrade(store, config)
    if args.action == "uninstall":
        with db.lock(db.private(store / "samples")):
            db.save(location, dict(config, enabled=False))
        try:
            if config["watch"]:
                capture_launch.disable(store, config["argv"] + ["poll"])
        finally:
            hooks = capture_hooks.configure(_paths(config), _commands(config), store, remove=True)
        return dict(status="uninstalled", hooks=hooks, samples_kept=True)
    if args.action in ("pause", "resume"):
        if not config["enabled"]:
            raise ValueError("Capture is not installed")
        if args.action == "pause":
            with db.lock(db.private(store / "samples")):
                db.save(store / "paused", {})
            return dict(status="paused")
        if (store / "paused").exists():
            db.baseline(store, config)
            config["installed_at"] = db.now()
            db.save(location, config)
            (store / "paused").unlink()
        return dict(status="enabled")
    if args.action == "poll":
        return db.poll(store, config)
    if args.action == "report":
        return db.report(store, config)
    if args.action == "list":
        return dict(samples=[db.public(item) for item in sorted(
            db.samples(store), key=lambda s: s["captured_at"], reverse=True)])
    if args.action == "plan":
        return db.export_plan(store, config, args.private_dir.expanduser(), executable=args.tokscale)
    item = db.sample(store, args.sample_id)
    result = db.verify(store, config, item)
    if args.action == "verify":
        return result
    if (item["status"] != "confirmed_pre" or not result["prefix_verified"]
            or not result["overlay_verified"]):
        raise ValueError("Restore needs a confirmed pre-hook, matching log prefix and complete code overlay")
    status = capture_workspace.restore(item["workspace"], store / "samples" / args.sample_id / "blobs",
                                       args.to.expanduser(), trusted_root=args.trusted_root.expanduser())
    return dict(status=status["status"], files=status["files"], changes=status["changes"])
