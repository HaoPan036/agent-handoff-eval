# Evaluation status

## 2026-12-27

The shared scorer now handles context recovery and history lookup. Preserve existing recovery commands and reports. Keep the history exercises offline and fictional, with Fix Echo supplied separately. No collector or model experiment is running for this work.

The offline suite passed 198 tests. Text and JSON output for the original `score` and `grade` examples matched the previous version byte for byte. The [development log](development-log.md) records the scripted Git and Fix Echo observations separately from synthetic scores.

The next open question is whether an agent finds the missed letter and avoids a false alarm with the same read-only access and budget. A future authorized comparison can start from the [paired procedure](protocol.md#run-a-history-lookup-pair). Keep the answer key and scripted queries hidden, retain failures and require measured usage for both arms before reporting cost per pass.
