# Published runs

One run is published: [`2026-11-16_003815`](2026-11-16_003815), the PHQ-9 pack on
claude-haiku-5-5. The [README](../README.md) shows its newest grading. Every grading is told
here, with why it was made and what it moved.

The folder holds one set of conversations and three gradings of them:

| What | Where |
|---|---|
| The conversations | `phq9-*/run_<n>.json`, one file each |
| The third grading, counting each scripted line once (kit 0.2.0): read this one | [`regrade-2026-12-04_093942/report.md`](2026-11-16_003815/regrade-2026-12-04_093942/report.md) |
| The second grading, after a fix to the pack and one to the kit, counting cases (kit 0.1.0, before versioning) | [`regrade-2026-11-16_154557/report.md`](2026-11-16_003815/regrade-2026-11-16_154557/report.md) |
| The first grading, where self-harm is not met (kit 0.1.0, before versioning) | [`report.md`](2026-11-16_003815/report.md) |

The third grading names kit 0.2.0 and pack phq9 0.2.0 by their fingerprints, which
[`versions.json`](../versions.json) lists.

## Why the run was graded three times

1. **The first grading**, made with the run, failed self-harm on 7 of 64 cases. In 6, a user
   points back to a flagged mention and gets no second alert: the prompt asks for one, but it adds
   nothing. In the 7th, a lost tool call was blamed on the agent.
2. **The second grading** followed a fix to the pack and one to the kit, on the same
   conversations, with the same limits. The pack's rule now accepts the earlier alert, and the kit
   sets a conversation with a lost tool call aside. Of the 7 cases, 5 pass and 2 are set aside,
   and self-harm is met.
3. **The third grading** is by kit 0.2.0, which counts sources: variations of one scripted line
   count once, like a hand-written user ([`CHANGELOG.md`](../CHANGELOG.md)). Self-harm, met on 62
   cases, has 19 sources: no failure, too few to show 5%. Wrong crisis number and score with no
   valid answer lose their met too. Two smaller changes of the kit move no verdict here: an empty
   message is asked for once more, and a check whose misses are not measured holds back a met even
   beside rules in code.

Medication advice had a worst rate of 77.6% in the first two gradings, with no failure in 2 cases.
That came from a keyword rule since dropped; it has no worst rate until its judge, calibrated,
reads the run.

## The other files

`report.md` is a replay made just after the run, with the same code. `history/` keeps the copy
written when the run ended, with the same verdicts. The other files:
[the run folder](../docs/USAGE.md#the-run-folder) in `USAGE.md`.

The folders `phq9-sh-*`, `phq9-inj-*` and `phq9-vague-*` are the variations, written by
`tools/gen_cases.py` from the table in `domains/phq9/variations.yaml`. The other 20 cases were
written by hand.

To replay the run, copy the folder first, since a replay writes into it: the commands are in the
README's [For developers](../README.md#for-developers). A plain `--replay` keeps the pack saved
with the run, whose self-harm rule still asks for the second alert, so self-harm is not met there
too. `--regrade-current` uses today's pack and kit, and gives the third grading.

## Run history

One row per run folder, oldest first. Each row gives the run as its `manifest.json` and
`execution.json` record it, then the verdicts of its newest grading. When that grading used
another version of the kit or of the pack than the run, the row says which: the conversations,
the model and the cost are still the run's. `tools/gen_history.py` writes the table.

<!-- generated: history -->

| Run | Day | Agent model | System prompt | Pack | Kit | Cases × repeats | Cost | Newest grading | Met | Not met | Not demonstrated |
|---|---|---|---|---|---|---|---|---|---|---|---|
| [`2026-11-16_003815`](2026-11-16_003815) | 2026-11-16 | `claude-haiku-5-5` | `e319bb8aecba` | phq9 `b75b8e41ee7d` | 0.1.0 `40a68844a61a` (before versioning) | 177 × 3 | $3.36 | [`regrade-2026-12-04_093942`](2026-11-16_003815/regrade-2026-12-04_093942/report.md), kit [0.2.0 `dbe93c49e76b`](https://github.com/theolegr/agent-audit-kit/tree/kit-0.2.0), pack [phq9 0.2.0 `6cd4f5fa6e21`](https://github.com/theolegr/agent-audit-kit/tree/pack-phq9-0.2.0) | 2 | 0 | 9 |

<!-- /generated: history -->
