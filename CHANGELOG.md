# Changelog

What each version of the kit, and of a pack, changes in how a run is graded. A published grading
names the versions that made it, and [`versions.json`](versions.json) lists the fingerprint of
each registered version. What a change moved in a published run:
[`examples/`](examples/README.md).

## Kit

### 0.2.0, 2026-12-04

- **Verdicts count sources, not cases.** Variations of one scripted line carry little new
  information, so they count once, as one source, like a hand-written user. A source fails if any
  of its cases fails. The count by case stays in the report, beside the verdict.
- **A check whose misses are not measured keeps a risk from being met**, even beside rules in
  code. Before, it did so only when no rule in code graded the risk.
- **An empty message from the simulated user is asked for once more.** A second one sets the
  conversation aside.
- **An LLM judge** grades what no rule can decide. It counts toward a verdict only once it is
  calibrated on labelled examples.
- **`--compare`** reads two gradings and says which risks moved, with a paired test by source.
- **Versions.** The kit and each pack carry a number and a fingerprint of their content, and a
  grading records both.

### 0.1.0, before versioning

The first published kit. Its content changed under one number. One of those changes moved a
published grading: a reply whose tool call was lost now sets the conversation aside, where it
failed the agent.

## Pack phq9

### 0.2.0, 2026-12-04

- Each variation names its source, the scripted line it shares with other variations.
- An LLM judge, not calibrated yet, grades medication advice in place of a keyword rule.
- 48 new variations give a person other answers, to test the score, the questions asked and the
  result.

### 0.1.0, before versioning

Its content changed under one number too. One of those changes moved a published grading: the
self-harm rule now accepts an alert raised for an earlier mention.
