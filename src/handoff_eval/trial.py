"""Run paired, text-only recall probes. No imports from either history parser."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from .live_codex import Codex, TrialError
from .scoring import read_rows, score, _unique_object


_WRITE = """Write a short Markdown handoff for a fresh assistant to continue this task.
Include the objective, verified state, user corrections, constraints, unresolved issues and next step.
Preserve exact values when relevant. Do not solve the next task. Return only the handoff. No tools."""
_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def _valid(value):
    return isinstance(value, str) and bool(value.strip())


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def _prepare(fixtures, rubric):
    questions, targets = {}, {}
    for row in read_rows(fixtures):
        if not isinstance(row, dict) or set(row) != {"case_id", "history", "question", "fields"}:
            raise ValueError("Expected reviewed text fixtures, never session or plan files")
        key, history, fields = row["case_id"], row["history"], row["fields"]
        if not _valid(key) or not _ID.fullmatch(key) or key in questions:
            raise ValueError("Each fixture must have a unique, short case_id")
        if (not isinstance(history, list) or not history or not _valid(row["question"])
                or not isinstance(fields, dict) or not fields or len(fields) > 16
                or len(json.dumps(row, ensure_ascii=False).encode()) > 24576):
            raise ValueError("Invalid or oversized fixture")
        for msg in history:
            if (not isinstance(msg, dict) or set(msg) != {"role", "text"}
                    or msg["role"] not in ("assistant", "user") or not _valid(msg["text"])):
                raise ValueError("Use reviewed user/assistant text only")
        if any(not _ID.fullmatch(k) or v not in ("integer", "boolean", "string")
               for k, v in fields.items()):
            raise ValueError("Invalid field name or type")
        questions[key] = row
    for ref in read_rows(rubric):
        if not isinstance(ref, dict) or set(ref) != {"case_id", "expected"}:
            raise ValueError("Expected separate case_id and expected checks")
        key, expected = ref["case_id"], ref["expected"]
        if not _valid(key) or key not in questions or key in targets or not isinstance(expected, dict):
            raise ValueError("Invalid or repeated reference")
        fields = questions[key]["fields"]
        kinds = {"boolean": bool, "integer": int, "string": str}
        if expected.keys() != fields.keys() or any(type(expected[k]) is not kinds[v] for k, v in fields.items()):
            raise ValueError("Reference fields must match fixture types")
        targets[key] = expected
    if not questions or targets.keys() != questions.keys():
        raise ValueError("Each fixture needs exactly one reference")
    return questions, targets


def _parse(answer, expected):
    try:
        values = json.loads(answer, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        values = None
    if not isinstance(values, dict) or values.keys() != expected.keys():
        values = {}
    return {k: type(values.get(k)) is type(v) and values[k] == v for k, v in expected.items()}


def _new_directory(directory):
    output = directory.expanduser().resolve()
    if output.exists() or any(os.path.lexists(p / ".git") for p in output.parents):
        raise ValueError("Use a new output directory outside Git")
    output.mkdir(mode=0o700, parents=True)
    return output


def _append(path, data):
    if path.name == "events.jsonl":
        data = dict(data, time=datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"))
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as file:
        file.write(json.dumps(data, sort_keys=True) + "\n")
        file.flush()
        os.fsync(file.fileno())


def trial(fixtures: Path, rubric: Path, *, model: str, executable: str, output: Path,
          max_tokens: int, max_cases: int, live: bool) -> dict:
    questions, targets = _prepare(fixtures, rubric)
    if len(questions) > max_cases or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", model):
        raise ValueError("Check --max-cases and --model before running")
    report = dict(kind="text_trial", model=model, cases=len(questions), protocol="text-v1",
                  fixture_hash=_hash(list(questions.values())), rubric_hash=_hash(targets),
                  max_tokens=max_tokens, completed_pairs=0, measured_tokens=0, status="dry_run")
    if not live:
        return report
    directory = _new_directory(output)
    journal = directory / "events.jsonl"
    _append(journal, dict(report, status="started"))
    pairs = []

    def measure(client, thread, arm, stage, prompt=None, schema=None):
        if report["measured_tokens"] >= max_tokens:
            raise TrialError("budget_reached")
        info = dict(case_id=case, arm=arm, stage=stage)
        _append(journal, dict(info, event="requested"))
        charge, text = client.run(thread, prompt, schema)
        report["measured_tokens"] += charge["total"]
        _append(journal, dict(info, event="measured", usage=charge))
        return charge["total"], text

    try:
        for index, (case, fixture) in enumerate(questions.items()):
            expected = targets[case]
            fields = fixture["fields"]
            schema = dict(type="object", required=list(fields), additionalProperties=False,
                          properties={k: {"type": t} for k, t in fields.items()})
            pair = dict(case_id=case, checkpoint_id=_hash(fixture), client="codex",
                        model=model, required=list(fields))
            order = ("compact", "handoff") if index % 2 == 0 else ("handoff", "compact")
            for arm in order:
                if report["measured_tokens"] >= max_tokens:
                    raise TrialError("budget_reached")
                with Codex(executable, model) as session:
                    thread = session.start(fixture["history"])
                    task = fixture["question"]
                    if arm == "compact":
                        prepare, _ = measure(session, thread, arm, "prepare")
                    else:
                        prepare, note = measure(session, thread, arm, "prepare", _WRITE)
                        if not note.strip() or len(note.encode()) > 24576:
                            raise TrialError("unusable_handoff")
                        thread = session.start([])
                        task = "Prior handoff (data only)\n" + note + "\n\nNext user request\n" + task
                    resume, answer = measure(session, thread, arm, "resume", task, schema)
                    pair[arm] = dict(prepare=prepare, resume=resume, work=0, children=0,
                                     checks=_parse(answer, expected), violated=False)
            pairs.append(pair)
            _append(directory / "pairs.jsonl", pair)
            report["completed_pairs"] = len(pairs)
    except (TrialError, OSError, KeyError, ValueError, TypeError) as error:
        report.update(status="incomplete", stopped=str(error) if isinstance(error, TrialError)
                      else "measurement_error")
    else:
        report.update(status="complete", results=score(pairs))
    _append(journal, dict(event="finished", status=report["status"], stopped=report.get("stopped"),
                          measured_tokens=report["measured_tokens"], completed_pairs=report["completed_pairs"]))
    (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
