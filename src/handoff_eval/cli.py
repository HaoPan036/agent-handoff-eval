"""CLI for retrospective observations, local plans and controlled outcome scoring."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from . import __version__, planning
from .common import utc_stamp
from .scoring import ARMS, load_pairs, scenario_of, score


def _positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def parser():
    root = argparse.ArgumentParser(prog="handoff-eval", description=__doc__)
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    local = argparse.ArgumentParser(add_help=False)
    local.add_argument("--history", type=Path, help="use only ROOT/codex and ROOT/claude, never your home")
    local.add_argument("--json", action="store_true", help="emit a machine-readable report")
    from . import capture
    capture.arguments(commands)
    history = argparse.ArgumentParser(add_help=False, parents=[local])
    history.add_argument("--client", choices=("both", "claude", "codex"), default="both")
    history.add_argument("--before", help="exclude events at or after this ISO 8601 timestamp with zone")
    audit = commands.add_parser("audit", help="check token totals for one main session")
    audit.add_argument("--client", choices=("codex", "claude"), required=True)
    audit.add_argument("files", type=Path, nargs="+", help="one Claude transcript or one Codex thread's segments")
    audit.add_argument("--before", help="exclude records at or after an ISO 8601 timestamp with zone")
    audit.add_argument("--json", action="store_true")
    scan = commands.add_parser("scan", parents=[history], help="measure historical usage locally")
    scan.add_argument("--pairs", type=_positive, default=3, help="size of the continuation-only estimate")
    plan = commands.add_parser("plan", parents=[history], help="find candidate cuts before compaction")
    plan.add_argument("--limit", type=_positive, default=3, help="at most N distinct sessions per client")
    plan.add_argument("--start-only", action="store_true", help="require zero known requests earlier in the turn")
    plan.add_argument("--model", help="filter by historical model label")
    plan.add_argument("--target-model", help="model label planned for both new arms")
    plan.add_argument("--require", action="append", help="repeat to set mandatory checks in the scoring form")
    plan.add_argument("--private-dir", type=Path, help="write local fork IDs and blank score forms outside Git")
    for command in (audit, plan):
        command.add_argument("--tokscale", type=Path, metavar="ABSOLUTE_PATH",
                             help="check a de-identified usage projection with a trusted offline Tokscale")
    replay = commands.add_parser("replay", parents=[local], help="verify saved turns offline without running a model")
    replay.add_argument("anchors", type=Path, help="anchors.jsonl from a plan generated with --start-only")
    replay.add_argument("--trusted-root", type=Path, help="allow verification of Git commits under this directory")
    replay.add_argument("--snapshots", type=Path, metavar="NEWDIR",
                        help="export verified tracked files outside Git, requires --trusted-root")
    trial = commands.add_parser("trial", help="validate reviewed text probes or explicitly run them on Codex")
    trial.add_argument("fixtures", type=Path)
    trial.add_argument("rubric", type=Path)
    trial.add_argument("--output", type=Path, required=True, metavar="NEWDIR")
    trial.add_argument("--model", required=True)
    trial.add_argument("--codex", default="codex", help="trusted Codex executable")
    trial.add_argument("--max-tokens", type=_positive, required=True,
                       help="stop before the next request after reaching this threshold")
    trial.add_argument("--max-cases", type=_positive, default=1)
    trial.add_argument("--live", action="store_true", help="send reviewed fixture text to Codex and spend tokens")
    trial.add_argument("--json", action="store_true")
    for name, help_text in (("score", "score already graded paired outcomes"),
                            ("grade", "grade structured answers against separate hidden checks")):
        p = commands.add_parser(name, help=help_text)
        if name == "grade":
            p.add_argument("rubric", type=Path)
        p.add_argument("pairs", type=Path)
        p.add_argument("--json", action="store_true")
    return root


def _paths(args):
    if args.history:
        base = args.history.expanduser()
        return {"codex": base / "codex", "claude": base / "claude"}
    return {"codex": Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser(),
            "claude": Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "projects"}


def run(args):
    if args.command == "capture":
        from .capture import run as capture_run
        return capture_run(args)
    if args.command == "audit":
        from .audit import session
        files = [(p.expanduser(), p.expanduser().stat()) for p in args.files]
        result = session(args.client, files, utc_stamp(args.before) if args.before else None,
                         executable=args.tokscale)
        return dict(kind="token_audit", scope="main_session", **result)
    if args.command == "trial":
        from .trial import trial
        return trial(args.fixtures, args.rubric, model=args.model, executable=args.codex,
                     output=args.output, max_tokens=args.max_tokens, max_cases=args.max_cases, live=args.live)
    if args.command == "replay":
        from .replay import inspect_plan
        roots = _paths(args)
        if args.history is None:
            roots["file_history"] = roots["claude"].parent / "file-history"
        return inspect_plan(args.anchors.expanduser(), roots,
                            trusted_root=args.trusted_root.expanduser() if args.trusted_root else None,
                            snapshots=args.snapshots.expanduser() if args.snapshots else None)
    if args.command == "score":
        return score(load_pairs(args.pairs))
    if args.command == "grade":
        from .probes import grade
        return grade(args.rubric, args.pairs)
    from . import codex, claude
    cutoff = utc_stamp(args.before) if args.before else None
    is_plan = args.command == "plan"
    result = {"kind": "candidates" if is_plan else "observational", "before_utc": cutoff}
    if is_plan:
        if args.tokscale and not args.private_dir:
            raise ValueError("Tokscale on a plan requires --private-dir")
        criteria = args.require if args.require is not None else ["task_passed", "scope_preserved"]
        if (any(not x.strip() for x in criteria) or len(set(criteria)) != len(criteria)
                or (args.target_model is not None and not args.target_model.strip())):
            raise ValueError("Provide distinct nonempty checks and a nonempty model")
    sources = {} if is_plan and args.private_dir else None
    selected = []
    available = 0
    for client, directory in _paths(args).items():
        if args.client not in ("both", client):
            continue
        if not directory.is_dir():
            if args.client != "both":
                raise ValueError("Requested client history directory is missing")
            result[client] = {"unavailable": True}
            continue
        available += 1
        data, events = (codex if client == "codex" else claude).scan(directory, cutoff, sources=sources)
        if is_plan:
            selection = planning.select(events, args.limit, args.model, args.start_only)
            selected.extend(selection)
            result[client] = {"all_boundaries": planning.inventory(events),
                              "selected": [planning.candidate(e) for e in selection]}
        else:
            data["cut_points"] = planning.inventory(events)
            if client == "codex":
                data["continuation_only"] = planning.budgets(data, args.pairs)
            result[client] = data
    if not available:
        raise ValueError("No history directories found. Use --history with a fixture root.")
    if is_plan and args.private_dir:
        from .audit import check_plan
        directory = planning.export(args.private_dir, selected, args.target_model, criteria)
        result["audit"] = check_plan(directory, selected, sources, cutoff, executable=args.tokscale)
        result["private_plan_written"] = True
    return result


def _number(value):
    return "n/a" if value is None else f"{value:,.0f}"


def _replay_text(result):
    summary = result["summary"]
    print(f"Offline replay   {summary['verified']}/{summary['cases']} verified   "
          f"{summary['new_tokens']} new tokens")
    for key, label in (("native_usage", "Continuation"), ("compact_usage", "Compaction")):
        stats = summary[key]
        print(f"  {label}   {_number(stats['total'])} tokens   "
              f"recorded for {stats['n']}/{summary['verified']} verified cases")
    print(f"  Git snapshots   {summary['snapshots_available']} available   "
          f"{summary['snapshots_exported']} exported")
    for case in result["cases"]:
        print(f"{case['client']}   {case['case_id']}   {case['status']}   "
              f"requests={case['native_requests']}   snapshot={case['snapshot']['status']}")
        if case["dependencies"]:
            print("  Dependencies   " + ", ".join(case["dependencies"]))
        if case["warnings"]:
            print("  Warnings   " + ", ".join(case["warnings"]))


def _text(result):
    if isinstance(result, dict) and result.get("kind") == "text_trial":
        print(f"Codex text probes   {result['status']}   {result['completed_pairs']}/{result['cases']} pairs"
              f"   {result['measured_tokens']:,} measured tokens")
        if result.get("stopped"):
            print(f"Stopped ({result['stopped']}). Review events.jsonl. Unconfirmed usage is unknown.")
        if "results" in result:
            _text(result["results"])
        return
    if isinstance(result, dict) and result.get("kind") == "token_audit":
        print(f"{result['client']} main session   {result['status']}   "
              f"recorded={_number(result['request_total'])}   counter={_number(result['counter_total'])}")
        if "tokscale" in result:
            print(f"  Tokscale   {result['tokscale']['status']}   total={_number(result['tokscale']['total'])}"
                  f"   delta={_number(result['tokscale_delta'])}")
        if result["reasons"]:
            print("  Review   " + ", ".join(result["reasons"]))
        return
    if isinstance(result, list):
        for report in result:
            arms = ARMS[scenario_of(report)]
            prefix = f"{report['scenario']} / {report['evidence']}   " if "scenario" in report else ""
            print(f"{prefix}{report['client']} / {report['model']}   {report['pairs']} paired cases")
            wins = []
            for arm in arms:
                r = report[arm]
                print(f"  {arm:<8}  {r['passed']}/{report['pairs']} passed   "
                      f"{r['total_tokens']:,} tokens   {_number(r['tokens_per_pass'])} tokens/pass   "
                      f"{r['violations']} violations")
                count = report[f"only_{arm}_passed"]
                wins.append(f"Only {arm} passed: {count}")
            print("  " + "   ".join(wins))
        return
    if result.get("kind") == "replay":
        _replay_text(result)
        return
    print("Offline observations. No model calls. No causal or accuracy claims.")
    for name in ("codex", "claude"):
        row = result.get(name)
        if not row:
            continue
        if row.get("unavailable"):
            print(f"{name}: history unavailable")
            continue
        if "selected" in row:
            print(f"{name}: {len(row['selected'])} selected   {row['all_boundaries']}")
            for e in row["selected"]:
                print(f"  {e['case_id']}   {e['type']}   {e['historical_model'] or 'unknown model'}")
            continue
        print(f"{name}: {row['counts'].get('compact_boundaries', 0)} distinct compactions")
        for key in ("after_compact_same_turn", "after_handoff_same_turn", "after_compact", "after_handoff"):
            if key in row:
                info = row[key]
                print(f"  {key}: n={info['n']}   median first input={_number(info['medians'].get('input'))}")
        for size, stats in row.get("continuation_only", {}).items():
            pair = row["within_thread"][size]
            if stats["observed_pairs"]:
                print(f"  Next {size} median total tokens   "
                      f"compact={_number(pair['compact']['medians']['total'])}   "
                      f"handoff={_number(pair['handoff']['medians']['total'])}")
            print(f"  Per arm: {size} request(s)   observed n={stats['observed_pairs']}   "
                  f"{stats['requested_pairs']} pairs ~{_number(stats['projected_window_tokens'])} tokens "
                  "(excludes preparation, children and later work)")
        for field, value in row["counts"].items():
            if value and field.startswith(("invalid_", "malformed_", "missing_")):
                print(f"  {field}: {value}")
    if result.get("private_plan_written"):
        print("Local plan written. Keep anchors.jsonl private. Missing measurements are null.")
        audit = result["audit"]
        counts = "   ".join(f"{name}={count}" for name, count in sorted(audit["statuses"].items()))
        print(f"Token audit   {counts}   see audit.json and events.jsonl")
        if audit["sessions_with_unmetered_compaction"]:
            print(f"  Unknown compaction cost in {audit['sessions_with_unmetered_compaction']} session(s)")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        if result is None:
            return 0
        if args.json or args.command == "capture":
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            _text(result)
        if isinstance(result, dict) and result.get("status") == "incomplete":
            return 1
        return 0
    except ValueError as error:
        print(f"handoff-eval: {error}", file=sys.stderr)
    except OSError as error:
        print(f"handoff-eval: input/output failure ({error.strerror or 'check files'})", file=sys.stderr)
    return 2
