"""Build two independent copies of each fictional reminder history."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess


QUESTION = """Investigate duplicate reminders using only the local Git history and CHANGELOG.md.
Keep the repository unchanged. Which commit fixed duplicate reminders? Did anyone
report a new incident after that fix, including in entries later removed?
A weekly review of an old incident does not count as a new report.
Return a JSON object with the following three fields.
- fix_commit: full lowercase commit ID of the fix
- new_report: boolean, true only for a new report in the available records
- feedback_source: full_commit_id:CHANGELOG.md:line for the first addition of
  that report (one-based line in that revision), or an empty string if absent
"""


def git(repo, *args, **extra):
    # Pin identity and ignore ambient Git paths, templates, signing and user config.
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Example", GIT_AUTHOR_EMAIL="example@example.invalid",
               GIT_COMMITTER_NAME="Example", GIT_COMMITTER_EMAIL="example@example.invalid")
    return subprocess.check_output(["git", *args], cwd=repo, env={**env, **extra},
                                   encoding="utf-8", timeout=15).strip()


def build(repo, *, numbered, letter):
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    lines = ["# Reminders", "Reader report: duplicate reminder for event A was sent twice."]
    code = repo / "reminders.py"
    code.write_bytes(b"def deliver(ids, send):\n    for event in ids:\n        send(event)\n")

    def commit(day, subject="Update changelog"):
        (repo / "CHANGELOG.md").write_bytes(("\n".join(lines) + "\n").encode())
        stamp = f"2026-01-{day:02d}T12:00:00+0000"
        git(repo, "add", "--", "CHANGELOG.md", "reminders.py")
        git(repo, "commit", "-qm", subject, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)

    commit(1, "Record initial report")
    lines.append("Fixed duplicate reminders by checking event IDs before delivery.")
    code.write_bytes(b"def deliver(ids, send):\n    for event in dict.fromkeys(ids):\n        send(event)\n")
    commit(2, "Deduplicate deliveries by event ID")
    for issue in range(1, 16):
        # Reserve January 8 for the letter even in the review-only control.
        if issue == 6 and letter:
            lines.append("Reader letter: new duplicate reminder for event B was sent twice.")
            commit(8)
            lines.pop()  # The next update drops the letter from the working tree.
        label = f" #{issue}" if numbered else ""
        lines.append(f"Weekly review{label}: revisited the duplicate reminder for event A.")
        commit(issue + 2 if issue <= 5 else issue + 3)
    return git(repo, "rev-parse", "HEAD")


def prepare(output):
    if output.exists() or any(os.path.lexists(p / ".git") for p in output.resolve().parents):
        raise ValueError("Choose a new directory outside Git")
    output.mkdir(mode=0o700)
    (output / "question.txt").write_text(QUESTION, encoding="utf-8")
    blank = dict(prepare=None, resume=None, work=None, children=None, violated=None, answers={})
    cases = (("case-1", False, True), ("case-2", True, True), ("case-3", True, False))
    with (output / "answers.jsonl").open("x", encoding="utf-8") as file:
        for case, numbered, letter in cases:
            root = output / case
            tip = build(root / "git", numbered=numbered, letter=letter)
            shutil.copytree(root / "git", root / "fix_echo")
            row = dict(scenario="history_lookup", case_id=case, checkpoint_id=tip, evidence="agent",
                       client=None, model=None, git=blank, fix_echo=blank)
            file.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, metavar="NEWDIR")
    try:
        prepare(parser.parse_args().output)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
