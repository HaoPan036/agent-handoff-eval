"""Deterministic exact scoring for task facts supplied separately from answers."""
from __future__ import annotations

from pathlib import Path

from .scoring import ARMS, read_rows, scenario_of, score


def _id(row):
    if not isinstance(row, dict):
        raise ValueError("Expected one JSON object per line")
    for field in ("case_id", "checkpoint_id"):
        if not isinstance(row.get(field), str) or not row[field].strip():
            raise ValueError("Probes require case_id and checkpoint_id")
    return scenario_of(row), row["case_id"]


def grade(rubric: Path, answers: Path) -> list[dict]:
    """Match one answer pair to each frozen case. Do not export reference answers."""
    targets = {}
    for row in read_rows(rubric):
        key, expected = _id(row), row.get("expected")
        if key in targets:
            raise ValueError("Duplicate rubric case")
        if (not isinstance(expected, dict) or not expected or
                any(not k.strip() or type(v) not in (str, int, bool) for k, v in expected.items())):
            raise ValueError("Expected checks must be named string, integer or boolean values")
        targets[key] = row["checkpoint_id"], expected

    graded = []
    for row in read_rows(answers):
        scenario, case_id = _id(row)
        ref = targets.pop((scenario, case_id), None)
        if ref is None or row["checkpoint_id"] != ref[0]:
            raise ValueError("Unknown, repeated or mismatched answer pair")
        expected = ref[1]
        row["required"] = list(expected)
        for name in ARMS[scenario]:
            arm = row.get(name)
            if not isinstance(arm, dict) or not isinstance(arm.get("answers"), dict):
                raise ValueError("Both arms need an answers object")
            if "checks" in arm:
                raise ValueError("Specify answers only, not pre-scored checks")
            actual = arm.pop("answers")
            if actual.keys() - expected.keys():
                raise ValueError("Answer contains an unknown check")
            # Missing answers, wrong types and stale values count as failures.
            arm["checks"] = {
                k: type(actual.get(k)) is type(v) and actual[k] == v for k, v in expected.items()
            }
        graded.append(row)
    if targets:
        raise ValueError("Missing paired outcomes for one or more rubric cases")
    return score(graded)
