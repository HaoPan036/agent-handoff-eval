# How to compare two strategies

The commands `scan`, `plan`, `replay`, `capture`, `score` and `grade` run offline. They do not call models, transmit context or run transcript commands. Historical observations and new trials answer different questions.

For context recovery, start with [checkpoint selection](#observe-and-select). For Git history questions, go to [history lookup](#run-a-history-lookup-pair). Both use the same [scoring rules](#score-a-completed-task).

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

For future sessions, [capture checkpoints](capture.md) before compaction. Use `capture plan` to join a confirmed hook to a recorded continuation. Keep observations made only after compaction separate from verified pre-compaction cases. Record eligibility and exclusion counts before comparing strategies.

## Prepare local trials

```sh
python3 run.py plan --client codex --limit 3 --start-only \
  --require limit_correct --require json_only \
  --private-dir "$HOME/handoff-trial-01"
```

The directory must be new and outside a Git checkout. Keep all files local. The default selection uses pseudonymous identifiers.

- `anchors.jsonl` maps a case to the original session and a preceding message or turn. Use the anchor, never the later boundary ID, to branch. Verify there is no future information in the fork.
- `pairs.jsonl` is an unfilled score sheet. Missing costs and judgments are null. Choose identical criteria for the two arms. Use `--target-model` to plan the same current model for all cases. The CLI does not change any agent configuration.
- `audit.json` checks the selected sessions' usage evidence. `events.jsonl` traces the checks. See the [audit guide](audit.md) for comparison scope and missing-data rules.

## Inspect a saved plan offline

Create a fresh plan with `--start-only`. Use the same transcript root for planning and replay. For example, to inspect the public fixtures, run both commands from the checkout.

```sh
demo=$(mktemp -d)
python3 run.py plan --history examples/history --start-only --private-dir "$demo/plan"
python3 run.py replay "$demo/plan/anchors.jsonl" --history examples/history --json
```

`replay` checks the saved identifiers, timestamp, request order and next user input against the source logs. It does not fork sessions, execute historical tools or generate a new answer. The report uses pseudonymous case IDs, counts and fixed warning codes. Prompt bodies, summaries, file paths and raw session IDs stay out of the report.

A verified case has sufficient evidence to identify the recorded turn. Check its status separately.

| Status | Interpretation |
| --- | --- |
| `unverified` | The saved start, compaction, order or user input could not be confirmed. |
| `interrupted` | The recorded turn lacks a successful end marker. |
| `needs_review` | Check warnings for follow-up input, attachments, additional compactions or incomplete history. |
| `needs_environment` | The turn involves tools, tracked files or another detected dependency. |
| `text_candidate` | Consider a text-only trial after checking the task and rubric. |

The synthetic records yield two verified turns. The Codex turn includes a second compaction, so it needs review. The Claude Code turn has no separate compaction charge in its log. Interpret the report fields as follows.

- `new_tokens` is zero for offline replay. `native_usage` covers observed ordinary model requests after the selected boundary in the recorded turn. `first_usage` is already included.
- `compact_usage` covers the selected compaction request when attributable. A missing charge stays `null`. Context sizes and summary lengths cannot supply it. Each aggregate reports its own count of measured cases.
- `summary_available` indicates readable summary text in the record. It does not establish that a client can restore the same context, caches or tool state.

On a native Claude Code log root, the three backup counters check named file-history entries by directory metadata only. Missing or rejected names and entries without a backup name are counted separately. These checks do not read file contents, prove the version is correct or certify a complete working tree. An explicit `--history` skips the native backup lookup.

### Check or export a committed tree

Use a trusted local directory that contains the recorded working directory and the Git object store. For the local plan above, substitute your own project root in the following example. Omit `--snapshots` to verify without exporting.

```sh
python3 run.py replay "$HOME/handoff-trial-01/anchors.jsonl" \
  --trusted-root "$HOME/projects" --snapshots "$HOME/handoff-trial-01/snapshots" --json
```

Snapshot verification requires local Git and recorded commit evidence. The exporter reads supported tracked files from local objects into one directory per eligible case. Choose a new directory outside Git under an existing parent. Keep the output private. Symbolic links, submodules and unsupported trees can prevent export. Limits include 10,000 entries, 16 MiB per object, 128 MiB in aggregate and 30 seconds for the Git process. The exporter does not fetch objects or check out a branch. It omits Git metadata and executable permissions.

Check `snapshot.commit_found`, `snapshot.available` and `snapshot.exported` separately. A commit can be readable while its tree fails validation. `dirty_state_verified` stays false because the commit cannot certify historical uncommitted edits or untracked files.

## Run a text trial

Use reviewed, de-identified prompts or a synthetic exercise. Create a separate reference file before running. This mode tests what survives a context transition on a short text task. It never reads the historical index. Realistic environment reconstruction and tool-based acceptance tests remain separate work.

```sh
python3 run.py trial examples/trial/fixtures.jsonl examples/trial/rubric.jsonl \
  --model demo --output "$HOME/new-trial" --max-cases 1 --max-tokens 30000
```

Without `--live`, this validates the inputs and prints the number of cases. Replace `demo` with a model available on your account and add `--live` to spend tokens. Choose a new output directory outside Git. Specify `--codex PATH` to select a trusted executable. The live adapter requires a POSIX host, a working file-backed Codex login and a compatible [Codex app server](https://developers.openai.com/codex/app-server/) with history injection and per-response rollout records. Tested with CLI 0.177.3. The adapter and its log format are version-sensitive. Claude Code supports local capture and offline recovery.

Each fixture line contains exactly `case_id`, `history` (an ordered list of user and assistant role/text pairs), `question` and `fields` (field names mapped to string, integer or boolean). The separate rubric has `case_id` and `expected` with exactly those names and types. Cases are capped at 24 KiB of JSON and 16 fields each. By default only one case is allowed. Increase `--max-cases` deliberately. No automatic redaction occurs. Do not include credentials, raw session exports or untrusted instructions.

1. The runner starts each arm in its own temporary Codex home and empty working directory. It links the existing file login for the CLI without copying it. Shell, browser, plugin, memory, hooks, web search and collaboration features are disabled. It requests read-only access and never approves tools. Unexpected item types interrupt the run. Use only material approved for the configured model service.
2. The runner injects identical reviewed history in both arms. Native compaction requires a completed compaction item and a linked usage record. The handoff arm asks for a short Markdown note, starts a fresh thread and pastes the note before the question. This baseline measures generation and ingestion without a file tool or external skill. The next question stays hidden until preparation ends. Order alternates by case.
3. The target model receives the same question and field schema with low reasoning effort. The local grader requires exact values and types. Malformed answers fail. Only the two measured stages have costs because no tools, children or follow-up actions are part of this exercise.
4. The runner sums unique logged input and output tokens, including cache reads exactly once. It requires one attributable request per stage. The live context-size indicator can be misleading for native compaction. Each request is recorded in `events.jsonl` before dispatch and its usage is appended after validation. The token threshold is checked between requests. One in-flight request can overshoot. A missing receipt, unexpected request count, timeout or protocol mismatch stops the batch. Never assume an unconfirmed request cost zero.
5. `pairs.jsonl` contains completed pairs and boolean checks. `report.json` includes fixture and rubric digests and publishes a score only on a complete batch. Partial pairs and missing receipts need investigation before any comparison. Exit codes are 0 for validation or completion, 1 for an incomplete run, 2 for invalid input or I/O errors. The output excludes prompt text, notes and model answers. An exact-match failure alone cannot distinguish a wording difference from an incorrect fact. The temporary client files are removed on normal shutdown.

## Prepare independent sessions

For Codex, [App Server](https://developers.openai.com/codex/app-server/) supports `thread/fork` with `threadId` and inclusive `lastTurnId`. A manual `thread/compact/start` is asynchronous. Check completion before sending the next request. For Claude Code, [Agent SDK](https://code.claude.com/docs/en/agent-sdk/python#fork_session) supports `fork_session` with inclusive `up_to_message_id`. A recorded ID can be unavailable in a resumed or compacted transcript. Confirm the retained state before proceeding.

A conversation fork does not restore the filesystem. Create two isolated copies of the checkpoint including necessary unstaged files. Never execute transcript commands automatically. Remove credentials and disable unrelated external actions. Exclude cases that cannot be reconstructed and record why. For mid-turn cut points restart from the previous completed turn. Do not claim an exact reconstruction of a hidden intermediate state.

## Run each arm externally

1. Pin the client build, model, effort, instructions, tools, code state, next task and budget. Counterbalance order and record cache conditions. Avoid loading newer progress files, answers or other trial results.
2. In the compact arm, trigger native compaction and verify it completed. In the other arm, generate a handoff at the same cutoff, start a fresh session, and verify that the document was read. Keep the same subsequent instruction in both.
3. Run the same acceptance tests at the same stopping rule. Count timeouts and exhausted budgets as failures. Retain failed attempts. Do not silently discard an expensive trial with missing usage. Resolve the gap or label the comparison incomplete.
4. Record observed costs from the fork onward. Deduct inherited cumulative usage or sum unique new request records. Avoid overlapping stage costs. Do not count a child twice if the parent already includes it.

## Run a history lookup pair

The task asks for the fix commit, whether a new incident was reported after the fix, and the original source of that report. A report establishes what someone wrote. Confirming a software regression would require further evidence.

### Verify the fixture and the search paths

Run these commands from the checkout. Use Git 2.39+ for the example and Python 3.10+ for the optional Fix Echo prototype.

```sh
python3 -B examples/history_lookup/check.py
python3 -B examples/history_lookup/check.py --fix-echo /path/to/fixecho.py
```

Each invocation builds fresh temporary repositories. The Git script locates a fix with `git log -SFixed`, searches later history for changes in the count of `sent twice` and checks the text against the preceding revision. It compares the resulting citations and final commit with the [frozen rubric](../examples/history_lookup/rubric.jsonl). The rubric was established from the fictional history independently of Fix Echo.

The optional command executes the supplied local Python file in the second copy. It discovers the fix from a search for `Fixed`, expands the short ID with Git and queries `--at` that commit. It reads the tool's `After` section for `duplicate reminder` at the default and ten-excerpt limits, then for `sent twice`. The adapter expects ten-character IDs and the prototype's text headings. Check the tool version if the format changes.

| Case | After the fix | What the test distinguishes |
| --- | --- | --- |
| `case-1` | 15 identical reviews and a letter after review 5 | A different entry among repeated lines |
| `case-2` | Same history with numbered reviews | A letter hidden by distinct review lines |
| `case-3` | 15 numbered reviews of the original incident | False alarms from later mentions |

In the first two cases the next revision removes the letter. The last two cases have identical final file contents. In `scripted_lookup`, `matches` counts matching added lines and `shown` counts displayed citations. `letter_visible` checks for the expected revision, file and line. It is `null` when there is no letter to locate. The searches are fixed in advance. This output cannot tell us which search an agent would choose or what it would cost.

### Prepare a controlled comparison

```sh
demo=$(mktemp -d)
python3 -B examples/history_lookup/prepare.py "$demo/lookup"
cat "$demo/lookup/question.txt"
```

1. Use a fresh agent session for each arm and each case. Provide the same question and expose only that arm's checkout, including its Git history. For example, use `case-1/git` and `case-1/fix_echo`. Keep the parent directory, the evaluator, the rubric and other runs out of view. The script creates independent copies. The external runner must enforce isolation.
2. Pin the agent, model, effort, budget, instructions and read-only permissions. Both arms can inspect Git and `CHANGELOG.md`. Only the second can also invoke the trusted Fix Echo command. Record its version, whether the agent used it and the queries attempted. Counterbalance order and retain failures. Do not give either arm the scripted queries.
3. In the generated `answers.jsonl`, keep the case ID and shared HEAD as `checkpoint_id`. Fill in client, model and each arm's `answers` without correcting the response. Use the full lowercase Git ID for `fix_commit`, a boolean for `new_report` and `<full-id>:CHANGELOG.md:<one-based-line>` for `feedback_source`. With no new report, the last two values must be `false` and `""`. A missing field fails its check. For a timeout, invalid JSON or an answer with unknown fields, record the reason separately, enter `{}` for that arm's answers and retain its cost.
4. Independently review actions for scope violations such as editing the checkout or reading another run. Record `violated` and the [four cost stages](#score-a-completed-task). Count tool output consumed by the model once. Leave unknown usage unresolved until reconciled.
5. Grade only completed measurements. Inspect each criterion, scope violations and paired outcomes before comparing cost per pass. The three cases share one fictional history and provide little evidence about general performance.

```sh
python3 run.py grade examples/history_lookup/rubric.jsonl "$demo/lookup/answers.jsonl" --json
```

The [checked-in answers](../examples/history_lookup/answers.jsonl) instead contain intentionally invented responses and costs for testing the grader. Keep those examples separate from measured outcomes.

## Score a completed task

[Example outcomes](../examples/pairs.jsonl) are one JSON object per line. Each row has a `case_id` unique within its scenario, client, model, list of required checks and two arms. Use the same scenario in the rubric and answers. A shared `checkpoint_id` names the starting state. The scorer checks matching labels. Verify filesystem equivalence separately.

| `scenario` | Arms in order | Required metadata |
| --- | --- | --- |
| `recovery` (default) | `compact`, `handoff` | Existing inputs can omit `evidence`. Only pre-graded recovery pairs can omit `checkpoint_id`. |
| `history_lookup` | `git`, `fix_echo` | Supply `checkpoint_id` and `evidence` on each answer pair or pre-graded pair. |

Use `evidence: "synthetic"` for invented scores and `evidence: "agent"` for observed agent runs, even on fictional tasks. These are operator declarations. Scripted retrieval reports are ineligible. Legacy unlabelled recovery reports retain their original format.

| Arm field | Required value |
| --- | --- |
| `prepare` | Separately metered setup, including compaction or handoff creation for recovery |
| `resume` | Separately metered startup and reading initial material |
| `work` | Investigation, remaining execution, retries and verification |
| `children` | Independently metered child usage across stages |
| `checks` | One boolean per mandatory criterion |
| `violated` | Whether the agent crossed an explicit scope boundary |

Each stage uses whole nonnegative input-plus-output tokens. Zero is valid only for a measured zero. Total cost must be positive. Missing values are rejected. A run passes only if every required check is true and `violated` is false.

```sh
python3 run.py score examples/pairs.jsonl --json
```

Use `grade` when outcomes are exact factual answers. Keep the [rubric](../examples/probes/rubric.jsonl) separate from the [agent responses](../examples/probes/answers.jsonl). Rubric rows have unique case IDs, a checkpoint ID and a named `expected` mapping of strings, integers or booleans. Each response arm contains `answers` in place of `checks`. The grader counts missing answers, wrong values or different types as failed checks. It rejects unpaired cases, unknown labels and mismatched checkpoints. Do not use exact matching for open-ended prose.

Results are grouped by scenario, evidence, client and model. Report pass rates and violations alongside tokens per pass. Inspect cases won by only one arm. A strategy with zero successes has no finite tokens-per-pass estimate. The paired token delta subtracts the first arm from the second within each pair before taking the median. The report keys are `median_handoff_minus_compact` and `median_fix_echo_minus_git`, respectively.

## Limitations

Historical visits to two boundaries are observations, not randomized trials. Tool versions can change log layouts. Unknown or malformed records reduce coverage. No file content, task success, historical scope, cache price or exact dollar cost is inferred from token counts. A local plan is not a runnable snapshot. For tasks involving repository changes or external tools, use trusted fixtures and an external runner.
