# Development log

This file records design decisions and reproducible experiments. Session logs, machine identifiers and personal usage stay outside Git. User-facing changes are in the [changelog](../CHANGELOG.md).

## 2026-12-14 · Define a fair cost comparison

A continuation can look cheap after an expensive summary. We count preparation, recovery, execution and child tasks once per arm. The denominator is the number of tasks that pass every required check without violating scope. Failed attempts remain in the numerator. A group with no passes has no defined cost per pass.

The first iteration used historical observations to find possible checkpoints. Offline replay then checked anchor order, the next user request and available workspace evidence. A historical continuation cannot supply the missing result for the other strategy. The scoring form therefore starts blank.

## 2026-12-14 · Capture the workspace while the evidence exists

An old commit alone cannot reconstruct uncommitted edits. A pre-compaction hook can capture an eligible Git overlay and a digest of the log prefix. The background observer checks for the completed boundary. A boundary found only after the fact stays in the coverage report and cannot be promoted to a pre-compaction snapshot.

Operational evidence lives in [local journals](audit.md#process-logs). Runtime upgrades retain the original cursor and sample store. The test suite simulates failed hook writes and timer changes to check rollback.

## 2026-12-14 · Check token accounting before comparing strategies

A synthetic Codex session contains a 110-token request, a 540-token compaction and a 55-token continuation. In one encoding the cumulative counter stays flat during compaction. The final counter is 165 while the request ledger is 705. Both values belong in the audit. The signed difference of −540 is consistent with the missing compaction, but the tool does not fill the gap by guessing.

We compared twelve synthetic input variants with [Tokscale 4.26.0](https://github.com/junhoyeo/tokscale/tree/f0573fb48262fed38e24185b09d2a2f4b961735c). The request ledger produced the expected totals on ten and had no per-request evidence on two counter-only histories. Tokscale produced the expected totals on eleven and deferred one record at end of file. Appending a terminal event settled that record. These deliberately selected cases exercise format differences. They do not estimate accuracy on real sessions.

A second check uses the public examples. Codex records 5,490 tokens across ten requests, including two compactions totaling 3,410. Claude Code records 1,332 tokens across two requests. The latter transcript supplies context sizes but no separate compaction charge. A matching external total still leaves that cost unknown. Follow the [audit walkthrough](audit.md) or run the offline regression cases below.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p 'test_audit.py' -v
PYTHONPATH=src python3 -B -m unittest discover -s tests -p 'test_tokscale.py' -v
```

The next evidence needed for a report is a set of verified, independently graded pairs. Record exclusions alongside results and separate client and model versions. Repeated reads and user corrections can guide case review. They do not establish task failure.

## 2026-12-27 · Compare history lookup from the same Git commit

We borrowed the separation of [tasks, solvers and scorers](https://inspect.aisi.org.uk/tasks.html) from [Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai). The project is actively maintained, with [v0.3.298 released on December 16](https://github.com/UKGovernmentBEIS/inspect_ai/releases/tag/0.3.298). Its [MIT-licensed package](https://github.com/UKGovernmentBEIS/inspect_ai/blob/main/pyproject.toml) requires Python 3.11+ and additional dependencies. A two-entry mapping in the existing scorer lets this project retain Python 3.9 support. The [example scripts](../examples/history_lookup/) own the synthetic history and tool-specific output parsing. Capture, replay and live text trials remain recovery-specific.

The [history lookup protocol](protocol.md#run-a-history-lookup-pair) separates three kinds of evidence.

- **Synthetic scores.** Invented responses exercise a stale fix, a missed letter, a false alarm and a correct answer with a scope violation. Each arm passes one of three cases. All token values in that example were chosen by hand.
- **Scripted retrieval.** Git found the correct fix in all three histories. In the first two it located the later letter at line 9 of the revision that added it. The local Fix Echo prototype located the same fix independently. We checked which citations it displayed after that fix.
- **Agent comparison.** No agent ran these tasks. The next useful observation is whether an independently prompted agent narrows its search when the numbered reviews obscure the letter. Record each arm's actions, scope, correctness and measured costs before drawing any efficiency conclusion.

| Later records | Matches for `duplicate reminder` | Letter in first two excerpts | Letter at limit ten | Matches for `sent twice` |
| --- | ---: | --- | --- | ---: |
| Identical reviews and a letter | 16 | Yes | Yes | 1 |
| Numbered reviews and a letter | 16 | No | No | 1 |
| Numbered reviews alone | 15 | No letter exists | No letter exists | 0 |

The two numbered histories end with identical file contents. Expanding the excerpt limit still missed the letter. A more specific search revealed it. In the control, all 15 later mentions describe the original incident. The check reports visibility only. The [answer key](../examples/history_lookup/rubric.jsonl) stays outside both working copies.
