# Agent Handoff Eval

[中文说明](docs/zh-CN.md) · [Checkpoint capture](docs/capture.md) · [Evaluation protocol](docs/protocol.md) · [Changelog](CHANGELOG.md) · [Development log](docs/development-log.md) · [MIT](LICENSE)

How many tokens does it take to finish **one correct task**?

This Python CLI scores paired runs in two scenarios. Each pair uses the same task, starting state, client and model.

| Scenario | First strategy | Second strategy |
| --- | --- | --- |
| Context recovery | Native compaction | A handoff of your choice, such as [agent-handoff](https://github.com/HaoPan036/agent-handoff) |
| [History lookup](#try-history-lookup) | Read Git history and the changelog | Same access, with Fix Echo available |

For recovery, the CLI can also find candidate checkpoints in local Codex and Claude Code histories. The history lookup example builds fictional Git repositories from scratch.

The offline commands `scan`, `audit`, `plan`, `replay`, `capture`, `score` and `grade` make no model calls, send no context and never execute commands from a transcript. Use them to inspect historical usage and score trial outcomes separately. The optional `trial --live` command uses Codex on explicitly supplied text fixtures and consumes tokens.

## Try it with synthetic records

Use Python 3.9+ and the `zstd` executable for compressed Codex archives. No third-party Python packages are needed to run from a checkout.

```sh
git clone https://github.com/HaoPan036/agent-handoff-eval.git
cd agent-handoff-eval
python3 run.py scan --history examples/history
demo=$(mktemp -d)
python3 run.py plan --history examples/history --start-only --private-dir "$demo/plan"
python3 run.py replay "$demo/plan/anchors.jsonl" --history examples/history --json
python3 run.py score examples/pairs.jsonl
python3 run.py grade examples/probes/rubric.jsonl examples/probes/answers.jsonl
```

The demo uses only public examples. `plan` writes a new directory under the temporary folder. `replay` verifies two historical turns and reports `new_tokens: 0`. One turn contains another compaction and needs review.

The independent scoring example has four cases. Each arm passes two.

| Strategy | Tokens across all four attempts | Tokens per pass | Scope violations |
| --- | ---: | ---: | ---: |
| Compact | 3,600 | 1,800 | 0 |
| Handoff | 3,300 | 1,650 | 1 |

The cheaper arm violates scope once. Inspect which tasks each strategy failed before drawing a conclusion. These numbers illustrate the scorer only.

For an installed command, run `python3 -m pip install .` inside a virtual environment and use `handoff-eval` in place of `python3 run.py`.

## Try history lookup

Which commit fixed duplicate reminders? Did anyone report a new incident after the fix? In two cases, a letter disappears from the next revision. In the third, weekly reports only revisit the original incident.

```sh
# Grade deliberately invented answers and token counts.
python3 run.py grade examples/history_lookup/rubric.jsonl examples/history_lookup/answers.jsonl --json

# Check the actual citations in temporary repositories with local Git.
python3 -B examples/history_lookup/check.py
```

If you have a trusted local copy of Fix Echo, add `--fix-echo /path/to/fixecho.py` to the second command. It checks whether three preset searches display the letter. These scripted observations carry no agent scores or token costs. See the [history lookup protocol](docs/protocol.md#run-a-history-lookup-pair) to prepare identical copies and a blank answer sheet for an external comparison.

## Capture future checkpoints

On macOS, the following opt-in setup adds a user-level `PreCompact` hook to Codex and Claude Code and registers a one-minute background poll. Replace the example directory with an existing trusted code repository. Choose `--client codex` or `--client claude` for one client.

```sh
python3 run.py capture install --client both --workspace-root "$HOME/projects/demo" --watch
python3 run.py capture status
python3 run.py capture list
```

**Open `/hooks` in the Codex CLI and review the new command.** Codex requires your trust before the hook can run. On other POSIX hosts omit `--watch` and use `capture poll` to confirm completed compactions.

The collector saves local references to the original logs and can retain eligible uncommitted code under selected roots. Omit `--workspace-root` for references only. Keep the logs and the private store. A confirmed sample with a verified overlay can restore file contents into a fresh directory. See the [capture guide](docs/capture.md) for verification, privacy, pause, resume, uninstall and experiment planning.

## Use your own history

```sh
python3 run.py scan --client codex --pairs 10
python3 run.py scan --client claude --json
python3 run.py plan --limit 3 --start-only
```

| Command | What it does |
| --- | --- |
| `capture` | Observe future compactions, verify saved cutoffs and prepare local replay plans. |
| `scan` | Read main sessions, match compaction requests and structural handoff reads, and summarize token usage. |
| `audit` | Check main-session token counts, linked compactions and discrepancies. See [usage checks and process logs](docs/audit.md). |
| `plan` | Rank candidate cut points and select at most one per session. Default output contains pseudonymous case IDs. |
| `replay` | Match a saved start-of-turn plan to the original records. Check the next user input, turn completion, historical usage and environment dependencies. |
| `grade` | Evaluate structured answers against a separate reference file, then calculate paired metrics. |
| `score` | Aggregate checks, violations and disjoint token costs by scenario, evidence, client and model. |

Add `--json` for machine-readable output. For `scan`, `plan` and `audit`, use `--before 2026-01-03T00:00:00Z` for an exclusive event cutoff. Empty samples have a count of zero and no estimate.

The main metric is **total tokens across all attempts divided by successful tasks**. Include setup, recovery, execution, verification, retries, failed tasks and children exactly once. A pass requires every mandatory check and no scope violation. With zero passes the result is undefined (`null`).

### Check a saved plan offline

Choose a new directory outside Git. Use the same history source for both commands.

```sh
python3 run.py plan --start-only --limit 3 --private-dir "$HOME/handoff-trial-01"
python3 run.py replay "$HOME/handoff-trial-01/anchors.jsonl" --json
```

Each private plan now includes `audit.json` and a UTC `events.jsonl` journal. Read the [audit guide](docs/audit.md) before using historical costs. The default audit runs locally with no additional dependencies. Pass `--tokscale /absolute/path/to/tokscale` for an optional offline comparison using de-identified usage records.

A verified case links the recorded checkpoint, compaction and next user input. Check its `status` and `warnings` before selecting it. Replay inspects existing records without forking a session or generating an answer. Historical usage remains separate from new token consumption. Missing compaction usage is `null`.

To verify a recorded Git commit, pass `--trusted-root PATH`. Add `--snapshots NEWDIR` to export supported tracked files outside Git. Uncommitted edits and external services need separate reconstruction. See the [replay checks and snapshot limits](docs/protocol.md#inspect-a-saved-plan-offline).

### Compare two ways to recover a text task

Validate a [synthetic fixture](examples/trial/fixtures.jsonl) and its [separate answer key](examples/trial/rubric.jsonl) without launching Codex.

```sh
demo=$(mktemp -d)
python3 run.py trial examples/trial/fixtures.jsonl examples/trial/rubric.jsonl \
  --model demo --max-tokens 30000 --output "$demo/run"
```

For a real run, replace `demo` after `--model` with an available model ID and append `--live`. This sends the reviewed fixture to the Codex service. The runner compares native compaction against a model-written Markdown handoff read by a fresh thread. It measures both preparation and the structured answer. It does not accept raw history or anchor files. The threshold stops subsequent requests and the last request may exceed it. Read the [requirements and scope](docs/protocol.md#run-a-text-trial) first.

### From a checkpoint to a measured pair

1. Use `plan` to identify a candidate. Check that the historical repository, uncommitted files and original next instruction are recoverable.
2. Fix the model, effort, tools, task, cutoff, budget and hidden acceptance checks. Restore two independent copies of the same state.
3. Run each strategy externally. For the handoff arm, include writing and reading the handoff. For the compact arm, include the compaction request.
4. Enter the observed outcomes and run `score` or `grade`. See the [field definitions and worked example](docs/protocol.md).

`scan` compares short windows at different points in the same session. Neither that comparison nor its `--pairs` projection measures end-to-end success or savings. The structural handoff detector recognizes a particular Markdown layout. Scoring is independent of that layout.

## Privacy

Default roots are `~/.codex/{sessions,archived_sessions}` and `~/.claude/projects`. The CLI honors `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. For `scan`, `plan` and `replay`, an explicit `--history ROOT` replaces both sources with `ROOT/codex/{sessions,archived_sessions}` and `ROOT/claude/<project>`. It never falls back to home directories.

`plan --private-dir NEW_DIRECTORY` writes a local index of session and fork identifiers, unfilled scoring forms, a usage audit and an event journal. `replay --snapshots` can copy private repository contents. Keep both outputs outside Git and do not publish them. Aggregate reports can still contain model names, dates and user-supplied check labels. Review all exports before sharing. Use synthetic data in issues and pull requests.

## Development

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
```

Tests use synthetic transcripts and temporary Git repositories. They require Git and run without Fix Echo. See [protocol limitations](docs/protocol.md#limitations) before adding a new log format or comparing runs across clients.
