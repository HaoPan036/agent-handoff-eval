"""Score paired compact and handoff outcomes without reading transcripts."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from statistics import median


_STAGES = ("prepare", "resume", "work", "children")


def _unique_object(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON key")
    return result


def read_rows(path: Path) -> Iterator[dict]:
    with path.open("rb") as source:
        for line_no, raw in enumerate(source, 1):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            except (ValueError, RecursionError):
                raise ValueError(f"Line {line_no} needs UTF-8 JSON with unique keys") from None
            yield row


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_run(run: dict, goals: set[str], where: str) -> None:
    if not isinstance(run, dict):
        raise ValueError(f"{where} needs a result object")
    checks = run.get("checks")
    if not isinstance(checks, dict) or checks.keys() != goals:
        raise ValueError(f"{where} checks must match required criteria exactly")
    if any(type(value) is not bool for value in checks.values()):
        raise ValueError(f"{where} checks must be boolean")
    if type(run.get("violated")) is not bool:
        raise ValueError(f"{where} needs boolean violated status")
    for stage in _STAGES:
        if type(run.get(stage)) is not int or run[stage] < 0:
            raise ValueError(f"{where} needs nonnegative integer {stage} tokens")
    if not any(run[stage] for stage in _STAGES):
        raise ValueError(f"{where} needs positive total token usage")


def _validated(rows: Iterable[dict]) -> Iterator[dict]:
    if not isinstance(rows, Iterable):
        raise ValueError("Expected an iterable of measured pairs")
    seen = set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {index} needs a JSON object")
        for key in ("case_id", "client", "model"):
            if not _label(row.get(key)):
                raise ValueError(f"Row {index} needs a nonempty {key}")
        if row["case_id"] in seen:
            raise ValueError(f"Row {index} repeats case_id")
        seen.add(row["case_id"])

        goals = row.get("required")
        if not isinstance(goals, list) or not goals or not all(map(_label, goals)):
            raise ValueError(f"Row {index} needs a nonempty list of required criteria")
        required = set(goals)
        if len(required) != len(goals):
            raise ValueError(f"Row {index} repeats a criterion")

        if "checkpoint_id" in row and not _label(row["checkpoint_id"]):
            raise ValueError(f"Row {index} needs a nonempty checkpoint_id")
        for name in ("compact", "handoff"):
            run = row.get(name)
            where = f"Row {index} {name}"
            _validate_run(run, required, where)
            for key in ("client", "model", "checkpoint_id"):
                if key in run and (not _label(run[key]) or (key in row and run[key] != row[key])):
                    raise ValueError(f"{where} has a mismatched {key}")

        if ("checkpoint_id" not in row
                and row["compact"].get("checkpoint_id") != row["handoff"].get("checkpoint_id")):
            raise ValueError(f"Row {index} needs matching checkpoint_id values on both runs")
        yield row
    if not seen:
        raise ValueError("No measured pairs supplied")


def load_pairs(path: Path) -> list[dict]:
    """Load validated UTF-8 JSONL pairs, ignoring blank lines."""
    try:
        return list(_validated(read_rows(path)))
    except OSError:
        raise ValueError("Cannot read the paired results file") from None


def _passed(run: dict) -> bool:
    return all(run["checks"].values()) and not run["violated"]


def _summary(runs: list[dict]) -> dict:
    stages = {key: sum(run[key] for run in runs) for key in _STAGES}
    total = sum(stages.values())
    passed = sum(map(_passed, runs))
    criteria = {}
    for run in runs:
        for key, ok in run["checks"].items():
            counts = criteria.setdefault(key, {"passed": 0, "total": 0})
            counts["passed"] += ok
            counts["total"] += 1
    return {
        "passed": passed,
        "accuracy": passed / len(runs),
        "violations": sum(run["violated"] for run in runs),
        "total_tokens": total,
        "tokens_per_pass": total / passed if passed else None,
        "stage_tokens": stages,
        "criteria": criteria,
    }


def score(rows: Iterable[dict]) -> list[dict]:
    """Group pairs by client and model. Failed attempts count toward all costs."""
    groups = defaultdict(list)
    for row in _validated(rows):
        groups[row["client"], row["model"]].append(row)

    reports = []
    for (client, model), cases in groups.items():
        outcomes = Counter((_passed(p["compact"]), _passed(p["handoff"])) for p in cases)
        deltas = (
            sum(p["handoff"][key] - p["compact"][key] for key in _STAGES)
            for p in cases
        )
        reports.append({
            "client": client,
            "model": model,
            "pairs": len(cases),
            "compact": _summary([p["compact"] for p in cases]),
            "handoff": _summary([p["handoff"] for p in cases]),
            "only_compact_passed": outcomes[True, False],
            "only_handoff_passed": outcomes[False, True],
            "both_passed": outcomes[True, True],
            "both_failed": outcomes[False, False],
            "median_handoff_minus_compact": median(deltas),
        })
    return reports
