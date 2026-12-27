"""Check scripted retrieval on fresh synthetic histories, without scoring agents."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from prepare import git, prepare


def git_lookup(repo):
    fix = git(repo, "log", "--format=%H", "-SFixed", "--", "CHANGELOG.md")
    if len(fix.splitlines()) != 1:
        raise ValueError("Expected one candidate fix")
    # Git -S also returns removals. Inspect each revision before citing it.
    candidates = git(repo, "log", "--reverse", "--format=%H", "-Ssent twice",
                     f"{fix}..HEAD", "--", "CHANGELOG.md")
    for rev in candidates.splitlines():
        text = git(repo, "show", f"{rev}:CHANGELOG.md")
        previous = git(repo, "show", f"{rev}^:CHANGELOG.md").splitlines()
        for number, line in enumerate(text.splitlines(), 1):
            if "sent twice" in line and line not in previous:
                return dict(fix_commit=fix, feedback_source=f"{rev}:CHANGELOG.md:{number}")
    return dict(fix_commit=fix, feedback_source="")


def echo_lookup(repo, script, letter):
    def query(*args):
        return subprocess.check_output(
            [sys.executable, "-IB", "-X", "utf8", script, *args], cwd=repo,
            encoding="utf-8", timeout=20, env=dict(PATH=os.environ["PATH"], HOME=str(repo.parent)))

    # Discover the anchor from the tool's own results, never from the answer key.
    sources = re.findall(r"([0-9a-f]{10}):CHANGELOG.md:\d+", query("Fixed"))
    if len(sources) != 1:
        raise ValueError("Expected one Fix Echo anchor")
    fix = git(repo, "rev-parse", sources[0])

    def after(*terms):
        text = query("--at", fix, *terms).partition("\nAfter: ")[2]
        header = re.match(r"commits \d+ · matches (\d+) · repeated \d+ · showing (\d+)", text)
        refs = re.findall(r"[0-9a-f]{10}:CHANGELOG.md:\d+", text)
        if not header or len(refs) != int(header[2]):
            raise ValueError("Unrecognized Fix Echo After section")
        # Compare complete citations, not just a keyword in the excerpt.
        visible = None
        if letter:
            revision, location = letter.split(":", 1)
            visible = f"{revision[:10]}:{location}" in refs
        return dict(matches=int(header[1]), shown=len(refs), letter_visible=visible)

    return dict(fix_commit=fix, default=after("duplicate reminder"),
                limit_10=after("--limit", "10", "duplicate reminder"), narrow=after("sent twice"))


def check(root, script):
    prepare(root)
    rubric = Path(__file__).with_name("rubric.jsonl")
    refs = [json.loads(line) for line in rubric.read_text(encoding="utf-8").splitlines()]
    tasks = [json.loads(line) for line in (root / "answers.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(refs) != len(tasks):
        raise ValueError("Expected one frozen answer per history")
    cases = []
    for task, ref in zip(tasks, refs):
        if any(task[key] != ref[key] for key in ("scenario", "case_id", "checkpoint_id")):
            raise ValueError("Generated history disagrees with the frozen case")
        repo = root / task["case_id"] / "git"
        tip = git(repo, "rev-parse", "HEAD")
        found = git_lookup(repo)
        if (tip != ref["checkpoint_id"] or
                dict(found, new_report=bool(found["feedback_source"])) != ref["expected"]):
            raise ValueError("Scripted Git lookup disagrees with the frozen case")
        case = dict(case_id=ref["case_id"], checkpoint_id=tip, git=found)
        if script:
            other = repo.with_name("fix_echo")
            case["fix_echo"] = echo_lookup(other, script, ref["expected"]["feedback_source"])
            if case["fix_echo"]["fix_commit"] != ref["expected"]["fix_commit"]:
                raise ValueError("Fix Echo returned a different fix")
            if git(other, "rev-parse", "HEAD") != tip or git(other, "status", "--porcelain"):
                raise ValueError("Lookup changed the synthetic repository")
        cases.append(case)
    return dict(kind="scripted_lookup", cases=cases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix-echo", type=Path, help="run a trusted local fixecho.py")
    args = parser.parse_args()
    try:
        script = args.fix_echo.resolve(strict=True) if args.fix_echo else None
        with tempfile.TemporaryDirectory() as temp:
            print(json.dumps(check(Path(temp) / "lookup", script), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
