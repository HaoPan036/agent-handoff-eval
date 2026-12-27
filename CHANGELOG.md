# Changelog

Versions refer to the source package. See the [development log](docs/development-log.md) for measurement decisions and worked examples.

## Unreleased

- `score` and `grade` now compare Git alone with Git plus optional Fix Echo in a [history lookup scenario](docs/protocol.md#run-a-history-lookup-pair). Results stay separate by scenario and evidence. Existing recovery commands and unlabelled reports keep their original format.
- Added three fictional Git histories, a frozen answer key, synthetic scoring examples and scripts for checking citations or preparing independent checkouts. The optional Fix Echo check requires a trusted local copy.

## 0.4.0 · 2026-12-14

### Added

- `audit` checks one Codex thread or Claude Code transcript. It reports recorded requests, linked compaction costs and the final usable Codex cumulative counter separately. Optional [Tokscale](https://github.com/junhoyeo/tokscale) verification compares total tokens and request counts in an isolated temporary home.
- Private exports from `plan` and `capture plan` now include `audit.json` and a UTC event journal. Unfinished turns, conflicting records, mismatches and missing costs remain visible. Historical totals never fill the blank scoring form.
- The local collector records capture attempts, workspace outcomes, confirmed boundaries and errors in a rotating private journal. Empty, healthy polls stay quiet.
- `capture upgrade` replaces the installed runtime references while preserving the sampling baseline, scope, paused state, cursors and retained samples. The command checks the installed hooks and can roll back a failed update.

### Changed

- Live text trials timestamp the existing request and measurement events. The final event includes confirmed usage and completed pairs, even if the trial stopped early.
- Compact JSONL parsing can retain `event_msg.token_count` during audits without changing the historical scan totals.

### Upgrade

Use the same Python interpreter as the original installation and run `python3 run.py capture upgrade`. Review the changed Codex hook in `/hooks`. The upgrade does not grant trust. See the [capture guide](docs/capture.md) and [audit reference](docs/audit.md).

## 0.3.0 · 2026-12-14

- Added opt-in local capture around compaction, background boundary discovery, Git overlays, verification, isolated restore and private plan export for Codex and Claude Code.
- Isolated the macOS timer probe in the rollback test so the offline suite can run on Linux.

## 0.2.0 · 2026-12-14

- Added offline checkpoint replay, optional Git snapshot inspection and metered Codex text trials with separate grading criteria and a token budget.

## 0.1.0 · 2026-12-14

- Added historical scans, candidate selection, paired scoring, structured answer grading and synthetic examples for comparing context recovery strategies.
