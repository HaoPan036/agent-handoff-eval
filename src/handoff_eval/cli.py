"""CLI for retrospective observations, local plans and controlled outcome scoring."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from . import __version__, planning
from .common import utc_stamp
from .scoring import load_pairs, score


def _positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def parser():
    root = argparse.ArgumentParser(prog="handoff-eval", description=__doc__)
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    history = argparse.ArgumentParser(add_help=False)
    history.add_argument("--client", choices=("both", "claude", "codex"), default="both")
    history.add_argument("--before", help="exclude events at or after this ISO 8601 timestamp with zone")
    history.add_argument("--history", type=Path, help="use only ROOT/codex and ROOT/claude, never your home")
    history.add_argument("--json", action="store_true", help="emit a machine-readable report")
    scan = commands.add_parser("scan", parents=[history], help="measure historical usage locally")
    scan.add_argument("--pairs", type=_positive, default=3, help="size of the continuation-only estimate")
    plan = commands.add_parser("plan", parents=[history], help="find candidate cuts before compaction")
    plan.add_argument("--limit", type=_positive, default=3, help="at most N distinct sessions per client")
    plan.add_argument("--start-only", action="store_true", help="require zero known requests earlier in the turn")
    plan.add_argument("--model", help="filter by historical model label")
    plan.add_argument("--target-model", help="model label planned for both new arms")
    plan.add_argument("--require", action="append", help="repeat to set mandatory checks in the scoring form")
    plan.add_argument("--private-dir", type=Path, help="write local fork IDs and blank score forms outside Git")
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
        criteria = args.require if args.require is not None else ["task_passed", "scope_preserved"]
        if (any(not x.strip() for x in criteria) or len(set(criteria)) != len(criteria)
                or (args.target_model is not None and not args.target_model.strip())):
            raise ValueError("Provide distinct nonempty checks and a nonempty model")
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
        data, events = (codex if client == "codex" else claude).scan(directory, cutoff)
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
        planning.export(args.private_dir, selected, args.target_model, criteria)
        result["private_plan_written"] = True
    return result


def _number(value):
    return "n/a" if value is None else f"{value:,.0f}"


def _text(result):
    if isinstance(result, list):
        for report in result:
            print(f"{report['client']} / {report['model']}   {report['pairs']} paired cases")
            for arm in ("compact", "handoff"):
                r = report[arm]
                print(f"  {arm:<8}  {r['passed']}/{report['pairs']} passed   "
                      f"{r['total_tokens']:,} tokens   {_number(r['tokens_per_pass'])} tokens/pass   "
                      f"{r['violations']} violations")
            print(f"  Only compact passed: {report['only_compact_passed']}   "
                  f"Only handoff passed: {report['only_handoff_passed']}")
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


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            _text(result)
        return 0
    except ValueError as error:
        print(f"handoff-eval: {error}", file=sys.stderr)
    except OSError as error:
        print(f"handoff-eval: input/output failure ({error.strerror or 'check files'})", file=sys.stderr)
    return 2
