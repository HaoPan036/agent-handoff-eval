# Check historical token usage

A private plan automatically checks each selected main session. It compares per-request usage with the final usable Codex cumulative counter, when present. You can explicitly add a second parser, [Tokscale](https://github.com/junhoyeo/tokscale), for either client.

## Reproduce the public example

```sh
demo=$(mktemp -d)
python3 run.py plan --history examples/history --start-only --private-dir "$demo/plan"
cat "$demo/plan/audit.json"
cat "$demo/plan/events.jsonl"
python3 run.py audit --client codex examples/history/codex/sessions/2026/01/01/rollout-demo.jsonl --json
```

The bundled Codex example contains 5,490 tokens in ten requests. Its two linked compactions use 3,410 tokens combined. The first replay boundary alone accounts for 1,550 compaction tokens. The Claude example contains 1,332 measured tokens. Its context sizes cannot establish a separate compaction cost. Both examples lack a second counter and initially show `recorded_only`.

Use the same `--before` cutoff for the records you compare. The cutoff excludes events at and after the specified time. For one Codex thread split across several files, supply the segments together. For Claude Code, pass one main transcript. Do not sum forks, workspaces or child sessions into the same check.

## Optional external check

Pass the absolute path to a trusted Tokscale executable. This example assumes it is already on your PATH. The project does not install it or run it during a hook or poll.

```sh
meter=$(command -v tokscale)
python3 run.py plan --history examples/history --start-only \
  --private-dir "$demo/with-meter" --tokscale "$meter"
```

`audit` and `capture plan` also accept `--tokscale`. Tested with 4.26.0. Each invocation uses a new temporary home, an isolated cache, a minimal environment and a 20-second timeout. The adapter reconstructs a minimal JSONL stream from usage fields, event kinds, synthetic dates, placeholder model names and locally remapped identifiers. The command receives no original transcript path, prompts, generated text or tool output. It runs with `--offline --home … models --group-by client,session,model --json`. The temporary home is removed on return. Only use a trusted binary. These settings do not sandbox arbitrary executables.

The external total adds the input, cache-read, cache-write, output and reasoning buckets. Raw Codex input already includes cached input and raw output already includes reasoning. Claude input also needs cache creation and cache reads. Compare the resulting totals and number of requests, never prices or model-specific charges from the synthetic projection. Both parsers depend on the same underlying history and can miss the same absent records.

## Read the result

| Status | What to do |
| --- | --- |
| `matched` | The available totals agree, and the external request count agrees if provided. Continue with turn and workspace checks. |
| `recorded_only` | Per-request evidence exists without a usable cross-check. Inspect the reasons and consider adding Tokscale. |
| `counter_only` | A cumulative counter exists without attributable requests. Use it only as a session-level observation. |
| `mismatch` | Compare the signed differences and reason codes. Resolve the discrepancy before using the sample for a cost claim. |
| `review` | Check for an open turn, conflicting IDs, a reset counter, an unmetered compaction, a changed file or a failed external check. Retry on stable evidence. |

`counter_delta` and `tokscale_delta` equal the respective comparison total minus `request_total`. A negative value means the other meter counted fewer tokens. `possible_compaction_gap` flags a difference equal to the known compaction total. This does not prove the cause. Missing totals and undefined deltas stay `null`. `compaction_total` requires complete links between visible compactions and their charges.

Plans use one main session per selected case and omit children. The audit spans the supplied history, including activity outside the replay window. It never edits `pairs.jsonl`. The process exit code indicates whether the report was produced. For a strict downstream gate, require `status == "matched"` on each selected case and check replay eligibility separately.

## Process logs

| Location | Events | Contents |
| --- | --- | --- |
| Capture store, `capture-events.jsonl` | Baseline, upgrade, pre-hook, workspace, boundary, poll | UTC time, fixed outcome codes, client and counts where available. No session identifiers or paths. |
| Private plan, `events.jsonl` | `started`, `checking`, `checked`, `finished` | UTC time, pseudonymous case ID, measurements and reasons. An unfinished journal identifies the last attempted case. |
| Live text trial, `events.jsonl` | Start, request, measurement, finish | UTC time, fixture identifiers, arm, stage and confirmed usage. A request without a measurement has unknown cost. Dry runs write nothing. |

Capture diagnostics are best effort. Healthy empty polls stay quiet. Rotation keeps the current file and `capture-events.previous.jsonl`, each at most 1 MiB. A busy log or write failure does not block capture. Use `capture status` and `capture report` for authoritative collector state. Keep all local outputs private, including timestamped diagnostics. The [development log](development-log.md) contains only design decisions and synthetic examples.
