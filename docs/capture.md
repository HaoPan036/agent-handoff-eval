# Capture checkpoints during normal work

A refactor is half finished. You have staged one fix and changed the same file again. If the assistant compacts now, checking out the recorded commit later loses both edits. A capture hook can retain the two versions locally, together with a verifiable cutoff in the client's original transcript.

Capture makes no model requests, uploads nothing and never executes commands from a transcript. It supports Codex and Claude Code on POSIX systems. The optional background timer requires macOS. No client is configured until you run `capture install`.

## Install

Run from a checkout with Python 3.9+ or replace `python3 run.py` with the installed `handoff-eval` command. Use a stable Python interpreter. Choose an existing trusted code repository for the example below. Git is needed for workspace recovery and the `zstd` executable is needed to verify compressed Codex archives.

```sh
project="$HOME/projects/demo"
python3 run.py capture install --client both --workspace-root "$project" --watch
python3 run.py capture status
```

- On macOS, `--watch` registers a per-user LaunchAgent that requests a poll every 60 seconds. The process need not remain running. Elsewhere, omit this option and run `python3 run.py capture poll` periodically or after a compaction to confirm pending samples.
- Choose `--client codex` or `--client claude` if only one client is installed. Each selected client needs an existing home directory outside Git without symbolic links.
- Repeat `--workspace-root` to allow additional code roots. Omit it to record transcript references only. Repeat `--exclude PATH` to skip code capture for whole repositories intersecting a private path. Hidden working directories under a root are also skipped. A root controls Git file capture. Transcript metadata can still be recorded across the selected client's other sessions.
- The default private store is `~/.local/share/agent-handoff-eval`. To change it, put `--store PATH` between `capture` and the action in **every** command. Use an owner-only directory outside Git and outside all selected code roots. Keep it out of cloud sync.

Installation saves a versioned local copy of the collector, records the selected paths, establishes a baseline at the ends of existing active transcripts and registers one synchronous `PreCompact` command per client. The hook timeout is eight seconds. Both manual and automatic compactions are eligible. The command keeps stdout empty so its output cannot become part of a summary.

| Client | User configuration | What you need to do |
| --- | --- | --- |
| Codex | `$CODEX_HOME/hooks.json`, default `~/.codex/hooks.json` | In the Codex CLI open `/hooks`, inspect the user-level `PreCompact` command and trust that definition if it matches your installation. Changed definitions require another review. See [Codex hook trust](https://developers.openai.com/codex/hooks#review-and-trust-hooks). |
| Claude Code | `$CLAUDE_CONFIG_DIR/settings.json`, default `~/.claude/settings.json` | Check the event with `/hooks` in a normal session. The client must allow command hooks. Bare sessions skip them. See [Claude Code hooks](https://code.claude.com/docs/en/hooks#precompact). |

The installer preserves unrelated hook entries and leaves client trust controls unchanged. `registered: true` confirms a matching configuration entry only. Check actual delivery after the next compaction, especially if you use more than one client build or interface.

## Upgrade an existing installation

Use the same Python executable and store as the original install. Run these commands from the updated checkout.

```sh
python3 run.py capture upgrade
python3 run.py capture status
```

The upgrade checks the original runtime, registered commands and ownership receipts. It replaces the collector hooks and refreshes the macOS timer when enabled. It retains the sampling baseline, existing samples, scope, exclusions and pause state. A repeated upgrade to the same runtime returns `already_current`. Review the changed command in Codex `/hooks`. A registered command still requires client trust.

The store records capture events in a private, rotating `capture-events.jsonl` journal. Inspect [process logs](audit.md#process-logs) for outcomes and limits.

## Check the first sample

```sh
python3 run.py capture poll
python3 run.py capture status
python3 run.py capture list
python3 run.py capture report
```

Use `capture report` for per-client coverage counts. `pre_hook_share` divides confirmed pre-hooks by all detected completed boundaries. Pending attempts are listed separately. Missed events outside the logs are unknowable. The workspace count describes the recorded capture status, without checking current file availability or grading task success.

No new compaction means an empty sample list is expected. The initial poll skips pre-existing boundaries. Use [retrospective analysis](protocol.md#observe-and-select) for older history.

| Sample status | What happened | Eligible for restore? |
| --- | --- | --- |
| `pending_pre` | A native pre-hook recorded the last complete log line and attempted to save eligible edits. There is no matched completion yet. | No. Run `poll` after compaction. A canceled attempt may stay pending. |
| `confirmed_pre` | A later poll matched a completed compaction in the same session and file to a verified earlier prefix. | Only with a verified workspace and the original Git objects. |
| `observed_after` | A poll found a completed boundary without a matching pre-hook. Any file state seen at discovery can be later than the boundary. | No. Useful for coverage counts. |

The poller scans active Codex session JSONL files and top-level Claude Code project transcripts. It uses local cursors to avoid rereading unchanged files. A match requires an unchanged prefix, compatible timing and no intervening indexed boundary. Background polling alone cannot establish what the worktree contained before compaction.

### Reading the JSON output

| Command | Fields and interpretation |
| --- | --- |
| `status` | `status` is `not_installed`, `enabled`, `paused` or `uninstalled`. `registered` is per client. `watch_loaded` checks the macOS job. `last` shows the latest received hook result per client and latest poll if present. |
| `status` | `samples` counts each state. `workspace_roots` counts configured roots. `overlay_bytes` counts saved file data. `capacity_reached` indicates a collection limit. |
| `poll` | `log_files` counts files visited. `outcomes` counts new, matched, rejected or duplicate markers. Check `errors`, `deferred` and `oversized` for coverage gaps. |
| `list` | Each row includes a local `id`, UTC `captured_at`, `client`, `trigger`, sample `status` and separate `workspace` status. `changes` counts saved entries across layers and `excluded` counts exclusions. |
| `list` | `prefix_bytes` is the cutoff in the original transcript. `events` counts indexed event types. `limited_index` flags a bounded index, which can cover less than the hashed prefix. |
| `verify` | `prefix_verified` checks the saved byte range. `overlay_verified` checks captured file data. A null overlay result means no complete overlay was available to check. |

If the hook stays absent from `last`, inspect the selected client configuration and trust state. A process can time out before recording a result. If only `observed_after` appears, check native hook delivery before using these samples for an experiment. A missing or changed original transcript prevents verification.

## Verify and restore an isolated copy

Use an ID from `capture list` and an existing trusted parent for the output. The target directory must be new and outside Git.

```sh
sample="replace-with-sample-id"
python3 run.py capture verify "$sample"
python3 run.py capture restore "$sample" \
  --trusted-root "$project" --to "$HOME/recovered-demo"
```

Restore requires `confirmed_pre`, a matching transcript prefix and a complete, verified code overlay. The original repository and local commit objects must still be available under the trusted root. For linked worktrees the trusted root must also cover the associated Git object store. The [committed tree limits](protocol.md#check-or-export-a-committed-tree) still apply.

The export starts from the committed tree, applies staged edits and then applies working-tree and untracked changes. It creates a fresh directory of file contents. It does not change the source repository, recreate the Git index, restore executable bits, launch an agent or run tests. Committed files in the exported tree may include sensitive material outside the overlay allowlist. Keep the export private.

### What a code overlay can contain

- Both the recorded working directory and the repository root must fall under an allowed directory. Supported repositories use a local SHA-1 Git commit. Capture records the commit, relative working directory and eligible changes across the repository, including staged edits and deletions.
- Only selected UTF-8 source files qualify. Hidden paths, unsupported extensions, likely sensitive names or values, links and binary content can cause exclusions. The [capture implementation](../src/handoff_eval/capture_workspace.py) defines the exact filters. These heuristics cannot guarantee secret detection.
- Limits include 100 change entries, 256 KiB per file, 2 MiB of unique saved file data per sample and a four-second Git capture budget. A file edited in both layers can count twice. Ignored files, the environment, external services and browser state are outside the recovered state.
- `workspace: ready` means the supported capture finished with no recorded exclusions. `partial`, `timeout`, `unsupported` and `error` indicate incomplete capture. `out_of_scope` or `not_git` can still yield useful transcript references. Concurrent edits and background tasks can affect reconstruction.

## Prepare an experiment

Once the agent has continued past the compaction, use a new private directory outside Git.

```sh
python3 run.py capture plan --private-dir "$HOME/checkpoint-plan"
python3 run.py replay "$HOME/checkpoint-plan/anchors.jsonl" --json
```

The plan selects at most one verified, confirmed start-of-turn boundary per session with a recorded continuation. An eligible transcript may still require unavailable files or services. The directory contains private `anchors.jsonl`, blank `pairs.jsonl` and a `samples.json` map from case IDs to local sample IDs. It also contains a [token audit and event log](audit.md). Pass `--tokscale` with a trusted absolute path to check the selected usage with an additional parser offline. Use the same client history locations for replay. The ordinary `replay --snapshots` option exports the committed tree. Use `capture restore` with the mapped ID when you need the captured edits.

Freeze the acceptance criteria separately and restore two independent copies for paired execution. Capture does not invent a rubric, mark a task successful or send it to a model. Report the numbers of pending, observed, confirmed and eligible samples alongside exclusions to show which tasks the benchmark represents. See the [evaluation protocol](protocol.md).

## Pause, resume or uninstall

```sh
python3 run.py capture pause
python3 run.py capture resume
python3 run.py capture uninstall
```

Pause leaves the registrations in place and skips collection. Resume advances the eligibility cutoff. A future prefix may still reference earlier parts of the same conversation. Uninstall disables collection, removes unchanged entries owned by the installer and keeps the store, samples and runtime copies. A `preserved` result means an existing or modified entry was left for review. Uninstall before changing options or replacing the installed collector with a new version. Retain the same history roots if you need to verify old samples.

## Privacy and retention

The private manifest holds session identifiers, relative log locations, byte offsets, a SHA-256 prefix digest, event categories and optional Git paths and hashes. It does not persist a second transcript, summary or tool output. Verification and later analysis depend on the original client logs. Appending new messages preserves the digest. Rewriting, pruning or losing the prefix can invalidate it. Codex verification can also look for a moved or compressed archive.

Eligible changed code is saved locally as file bytes. Private directory permissions restrict access, but the collector does not encrypt the data. Keep the store and exported plans out of public reports. Review any aggregate data before sharing. The collector checks capacity before accepting new samples at 2,000 samples or 512 MiB of saved overlay data. It keeps existing samples when that limit is reached.

## Adding a client

Cursor and Antigravity are potential future integrations. A new adapter needs an explicit history layout and a way to distinguish user input, tool output, child sessions and completed compactions. Add the parser in [capture_source.py](../src/handoff_eval/capture_source.py), discovery in [capture_observe.py](../src/handoff_eval/capture_observe.py) and client configuration in [capture.py](../src/handoff_eval/capture.py). Add historical usage and continuation matching before exporting plans. A client that exposes only after-the-fact evidence should remain observational until a trusted pre-event is available. Test with synthetic event streams that include interrupted writes, duplicated boundaries, later messages and missing or rewritten history.
