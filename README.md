# Agent Handoff Eval

[中文说明](docs/zh-CN.md) · [Evaluation protocol](docs/protocol.md) · [MIT](LICENSE)

How many tokens does it take to finish **one correct task** after a context reset?

This Python CLI reads local Codex and Claude Code histories, finds candidate checkpoints, and scores matched runs of native compaction and a handoff strategy. You can use any handoff implementation. The [agent-handoff](https://github.com/HaoPan036/agent-handoff) skill is optional.

The CLI runs offline. It never starts an agent, executes commands from a transcript, sends prompts, or calls a model. You supply the outcomes of new trials. Retrospective token windows and controlled comparisons have separate commands.

## Try it with synthetic records

Use Python 3.9+ and the `zstd` executable for compressed Codex archives. No third-party Python packages are needed to run from a checkout.

```sh
git clone https://github.com/HaoPan036/agent-handoff-eval.git
cd agent-handoff-eval
python3 run.py scan --history examples/history
python3 run.py plan --history examples/history --start-only
python3 run.py score examples/pairs.jsonl
python3 run.py grade examples/probes/rubric.jsonl examples/probes/answers.jsonl
```

All four commands use only the public examples. In the synthetic scoring example each arm passes two of four cases.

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
| `grade` | Evaluate structured answers against a separate reference file, then calculate paired metrics. |
| `score` | Aggregate completed checks, violations and disjoint token costs by client and model. |

Add `--json` for machine-readable output. Use `--before 2026-01-03T00:00:00Z` for an exclusive event cutoff. Empty samples have a count of zero and no estimate.

The main metric is **total tokens across all attempts divided by successful tasks**. Include setup, recovery, execution, verification, retries, failed tasks and children exactly once. A pass requires every mandatory check and no scope violation. With zero passes the result is undefined (`null`).

### From a checkpoint to a measured pair

1. Use `plan` to identify a candidate. Check that the historical repository, uncommitted files and original next instruction are recoverable.
2. Fix the model, effort, tools, task, cutoff, budget and hidden acceptance checks. Restore two independent copies of the same state.
3. Run each strategy externally. For the handoff arm, include writing and reading the handoff. For the compact arm, include the compaction request.
4. Enter the observed outcomes and run `score` or `grade`. See the [field definitions and worked example](docs/protocol.md).

`scan` compares short windows at different points in the same session. Neither that comparison nor its `--pairs` projection measures end-to-end success or savings. The structural handoff detector recognizes a particular Markdown layout. Scoring is independent of that layout.

## Privacy

Default roots are `~/.codex/{sessions,archived_sessions}` and `~/.claude/projects`. The CLI honors `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. An explicit `--history ROOT` replaces both sources with `ROOT/codex/{sessions,archived_sessions}` and `ROOT/claude/<project>`. It never falls back to home directories.

Only `plan --private-dir NEW_DIRECTORY` writes a local index of session and fork identifiers plus unfilled scoring forms. Use a fresh directory outside Git. Do not publish it. Aggregate reports can still contain model names, dates and user-supplied check labels. Review all exports before sharing. Use synthetic data in issues and pull requests.

## Development

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
```

Tests use synthetic transcripts. See [protocol limitations](docs/protocol.md#limitations) before adding a new log format or comparing runs across clients.
