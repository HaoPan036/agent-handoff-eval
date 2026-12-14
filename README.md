# Agent Handoff Eval

[中文说明](docs/zh-CN.md) · [Evaluation protocol](docs/protocol.md) · [MIT](LICENSE)

How many tokens does it take to finish **one correct task** after a context reset?

This Python CLI reads local Codex and Claude Code histories, finds candidate checkpoints, and scores matched runs of native compaction and a handoff strategy. You can use any handoff implementation. The [agent-handoff](https://github.com/HaoPan036/agent-handoff) skill is optional.

The five offline commands `scan`, `plan`, `replay`, `score` and `grade` make no model calls, send no context and never execute commands from a transcript. Use them to inspect historical usage and score trial outcomes separately. The optional `trial --live` command uses Codex on explicitly supplied text fixtures and consumes tokens.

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

## Use your own history

```sh
python3 run.py scan --client codex --pairs 10
python3 run.py scan --client claude --json
python3 run.py plan --limit 3 --start-only
```

| Command | What it does |
| --- | --- |
| `scan` | Read main sessions, match compaction requests and structural handoff reads, and summarize token usage. |
| `plan` | Rank candidate cut points and select at most one per session. Default output contains pseudonymous case IDs. |
| `replay` | Match a saved start-of-turn plan to the original records. Check the next user input, turn completion, historical usage and environment dependencies. |
| `grade` | Evaluate structured answers against a separate reference file, then calculate paired metrics. |
| `score` | Aggregate completed checks, violations and disjoint token costs by client and model. |

Add `--json` for machine-readable output. For `scan` and `plan`, use `--before 2026-01-03T00:00:00Z` for an exclusive event cutoff. Empty samples have a count of zero and no estimate.

The main metric is **total tokens across all attempts divided by successful tasks**. Include setup, recovery, execution, verification, retries, failed tasks and children exactly once. A pass requires every mandatory check and no scope violation. With zero passes the result is undefined (`null`).

### Check a saved plan offline

Choose a new directory outside Git. Use the same history source for both commands.

```sh
python3 run.py plan --start-only --limit 3 --private-dir "$HOME/handoff-trial-01"
python3 run.py replay "$HOME/handoff-trial-01/anchors.jsonl" --json
```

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

Default roots are `~/.codex/{sessions,archived_sessions}` and `~/.claude/projects`. The CLI honors `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. An explicit `--history ROOT` replaces both sources with `ROOT/codex/{sessions,archived_sessions}` and `ROOT/claude/<project>`. It never falls back to home directories.

`plan --private-dir NEW_DIRECTORY` writes a local index of session and fork identifiers plus unfilled scoring forms. `replay --snapshots` can copy private repository contents. Keep both outputs outside Git and do not publish them. Aggregate reports can still contain model names, dates and user-supplied check labels. Review all exports before sharing. Use synthetic data in issues and pull requests.

## Development

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
```

Tests use synthetic transcripts. See [protocol limitations](docs/protocol.md#limitations) before adding a new log format or comparing runs across clients.
