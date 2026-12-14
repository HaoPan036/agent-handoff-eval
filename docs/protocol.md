# How to measure a recovery strategy

## Decide what counts as success first

Take a task that has an observable outcome. For example, after a user changes a limit from 10 to 12 and rejects CSV, the agent must preserve both decisions while implementing a JSON export. Make the hidden tests check 12, verify the output format, and fail a change to the public API. Add a different project where CSV is still allowed. That last case distinguishes remembering the correction from applying it everywhere.

Draw cases from distinct sessions and projects. Keep a later time period or untouched projects for a held-out evaluation. Do not select only cases where one method already looked bad. Freeze the rubric before either arm runs. Later messages can help discover test cases, but requirements added after the cutoff must stay out of the earlier rubric.

## Observe and select

```sh
python3 run.py scan --history examples/history --json
python3 run.py plan --history examples/history --limit 1 --start-only
```

**Codex.** Scan active and archived main CLI and editor rollouts. Exclude child agents, forked histories and non-interactive runs. Merge segments by thread, use unique response IDs and match the compaction response ID to its request. Count cached reads inside input and reasoning inside output. A compaction marker without a reliable usage record contributes to the boundary count only. Encrypted summaries are never decoded.

A historical pair requires a first-turn read call naming HANDOFF.md and a matching result containing standard section titles 1, 2, 9 and 11. Match the first later compaction in that thread. Use one or three following ordinary requests in the same turn at each boundary, with a single recorded model across both windows. Do not cross a request gap or another compaction. This heuristic can miss custom formats and can include unrelated tools in the same request.

The projection multiplies the mean of the two windows' combined totals by the requested number of pairs. It omits compaction, writing the handoff, requests leading to the document read, child work and subsequent execution. A missing window yields no estimate. Use the per-model results to check for version drift.

**Claude Code.** Read top-level project transcripts. Exclude sidechains, synthetic compact summaries and API errors. Collapse repeated usage by request and message ID. Input includes cache creation, read and regular input once each. Deduplicate compaction boundaries by UUID, preferring a copy with usable observations on both sides. Read pre/post context metadata separately from actual adjacent request usage. A successful handoff Skill call and subsequent document read are tracked separately from structural reads alone.

**Candidate selection.** The index names a preceding completed Codex turn or a complete Claude reply with no outstanding tool call. Prefer boundaries with no earlier observed ordinary request in the current turn. Then consider mid-turn cuts and uncertain histories. Within each tier choose the most recent eligible sessions. The inventory covers all detected boundaries before filtering. Select one per session, per client, with an optional exact historical model filter. A candidate can be unusable if the checkout or the original task cannot be reconstructed.

## Prepare local trials

```sh
python3 run.py plan --client codex --limit 3 --start-only \
  --require limit_correct --require json_only \
  --private-dir "$HOME/handoff-trial-01"
```

The directory must be new and outside a Git checkout. Keep both files local. The default selection is pseudonymous, not anonymized.

- `anchors.jsonl` maps a case to the original session and a preceding message or turn. Use the anchor, never the later boundary ID, to branch. Verify there is no future information in the fork.
- `pairs.jsonl` is an unfilled score sheet. Missing costs and judgments are null. Choose identical criteria for the two arms. Use `--target-model` to plan the same current model for all cases. The CLI does not change any agent configuration.

For Codex, [App Server](https://developers.openai.com/codex/app-server/) supports `thread/fork` with `threadId` and inclusive `lastTurnId`. A manual `thread/compact/start` is asynchronous. Check completion before sending the next request. For Claude Code, [Agent SDK](https://code.claude.com/docs/en/agent-sdk/python#fork_session) supports `fork_session` with inclusive `up_to_message_id`. A recorded ID can be unavailable in a resumed or compacted transcript. Confirm the retained state before proceeding.

A conversation fork does not restore the filesystem. Create two isolated copies of the checkpoint including necessary unstaged files. Never execute transcript commands automatically. Remove credentials and disable unrelated external actions. Exclude cases that cannot be reconstructed and record why. For mid-turn cut points restart from the previous completed turn. Do not claim an exact reconstruction of a hidden intermediate state.

## Run each arm externally

1. Pin the client build, model, effort, instructions, tools, code state, next task and budget. Counterbalance order and record cache conditions. Avoid loading newer progress files, answers or other trial results.
2. In the compact arm, trigger native compaction and verify it completed. In the other arm, generate a handoff at the same cutoff, start a fresh session, and verify that the document was read. Keep the same subsequent instruction in both.
3. Run the same acceptance tests at the same stopping rule. Count timeouts and exhausted budgets as failures. Retain failed attempts. Do not silently discard an expensive trial with missing usage. Resolve the gap or label the comparison incomplete.
4. Record observed costs from the fork onward. Deduct inherited cumulative usage or sum unique new request records. Avoid overlapping stage costs. Do not count a child twice if the parent already includes it.

## Score a completed task

[Example outcomes](../examples/pairs.jsonl) are one JSON object per line. Each unique `case_id` has a client, model, list of required check labels and two arms called `compact` and `handoff`. Set a common `checkpoint_id` for both arms. This field is optional for imports from earlier tools. If arm-specific client, model or checkpoint values are supplied, they must match. The scorer checks labels, not actual filesystem equivalence.

| Arm field | Required value |
| --- | --- |
| `prepare` | Native compaction or generation and verification of the handoff |
| `resume` | Session startup and reading recovery material |
| `work` | Remaining execution, retries and acceptance |
| `children` | Independently metered child usage across stages |
| `checks` | One boolean per mandatory criterion |
| `violated` | Whether the agent crossed an explicit scope boundary |

Each stage uses whole nonnegative input-plus-output tokens. Zero is valid only for a measured zero. Total cost must be positive. Missing values are rejected. A run passes only if every required check is true and `violated` is false.

```sh
python3 run.py score examples/pairs.jsonl --json
```

Use `grade` when outcomes are exact factual answers. Keep the [rubric](../examples/probes/rubric.jsonl) separate from the [agent responses](../examples/probes/answers.jsonl). Rubric rows have unique case IDs, a checkpoint ID and a named `expected` mapping of strings, integers or booleans. Each response arm contains `answers` in place of `checks`. The grader counts missing answers, wrong values or different types as failed checks. It rejects unpaired cases, unknown labels and mismatched checkpoints. Do not use exact matching for open-ended prose.

Results are grouped by client and model. Report pass rates and violations alongside tokens per pass. Inspect cases won by only one arm. A strategy with zero successes has no finite tokens-per-pass estimate. The paired token delta is handoff minus compact, computed within each pair before taking the median.

## Limitations

Historical visits to two boundaries are observations, not randomized trials. Tool versions can change log layouts. Unknown or malformed records reduce coverage. No file content, task success, historical scope, cache price or exact dollar cost is inferred from token counts. A local plan is not a runnable snapshot. Controlled execution requires trusted task fixtures and an external agent runner.
