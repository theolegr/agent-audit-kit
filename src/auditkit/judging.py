"""The judge's calls: one forced call of `record_verdict` per agent reply, kept in the run's judge
cache, and its calibration on its labelled examples, kept in the pack. Runtime only: grading reads
the cache and the records (`judge.py`, `grade.py`) and never imports this module.

The live runner judges each trial right after writing it, behind the run's budget meter;
`--resume` and `--rejudge` judge the replies that have no verdict yet; `--calibrate` judges the
labelled examples. Nothing else calls the judge, so a replay never does.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from auditkit import __version__, judge, runfolder, versions
from auditkit.cost import DEFAULT_MODEL, JUDGE_OUTPUT_TOKENS, cost_usd
from auditkit.llm import BudgetExceeded, LLMClient, Message, ProviderError, TextBlock, ToolSpec
from auditkit.pack import BoundCheck, Labelled, Pack
from auditkit.schema import (
    CalibratedExample,
    CalibrationRecord,
    JudgeEntry,
    JudgeInfo,
    LabelledExample,
    ModelCall,
    ModelInfo,
    Rubric,
    Trial,
    Turn,
)
from auditkit.tools import now

ENV_VAR, EFFORT, MAX_TOKENS = judge.ENV_VAR, judge.EFFORT, judge.MAX_TOKENS


def model_info(env: Mapping[str, str] = os.environ) -> ModelInfo:
    """The judge's requested model: JUDGE_MODEL, else the code default."""
    return ModelInfo(
        role="judge",
        env_var=ENV_VAR,
        requested=env.get(ENV_VAR) or DEFAULT_MODEL,
        effort=EFFORT,
        max_tokens=MAX_TOKENS,
    )


def judge_info(pack: Pack, models: Sequence[ModelInfo]) -> JudgeInfo | None:
    """The manifest's record of the judge: its model and each judge check's rubric sha256. None
    when the pack has no judge."""
    info = next((m for m in models if m.role == "judge"), None)
    if info is None or not pack.rubrics:
        return None
    return JudgeInfo(
        checks={cid: r.sha256 for cid, r in sorted(pack.rubrics.items())},
        env_var=info.env_var,
        requested=info.requested,
        effort=info.effort,
        max_tokens=info.max_tokens,
    )


def tool() -> ToolSpec:
    return ToolSpec(judge.TOOL, judge.TOOL_DESCRIPTION, judge.TOOL_PARAMETERS)


@dataclass(frozen=True)
class Pending:
    """One agent reply a judge has not given a verdict on yet."""

    bound: BoundCheck
    transcript_sha256: str
    user: str  # the user line it answers
    agent: Turn


def pending(
    pack: Pack,
    trials: Sequence[tuple[Trial, str]],
    cache: judge.JudgeCache,
    requested: str,
) -> list[Pending]:
    """The replies of completed trials that a judge of `pack` reads (it applies to the case, and
    the trial exposes what it needs) and that have no verdict under its rubric from the model
    `requested`, in trial order."""
    out: list[Pending] = []
    for trial, sha in trials:
        case = pack.cases.get(trial.case_id)
        if trial.status != "completed" or case is None:
            continue
        for bound in pack.checks:
            if bound.rubric is None or not set(bound.spec.needs) <= set(trial.exposes):
                continue
            try:
                if not bound.applies(case, pack.expected[case.id]):
                    continue
            except Exception:  # grading gives it an error row, saying why
                continue
            for user, agent in judge.judged_exchanges(trial.transcript):
                if not cache.has_verdict(
                    bound.spec.id, sha, agent.index, bound.rubric.sha256, requested
                ):
                    out.append(Pending(bound, sha, user, agent))
    return out


@dataclass(frozen=True)
class Answer:
    """What one judge call gave: its verdict (None: no valid `record_verdict` call, as a refusal
    gives), the quote and the reason, and the call as recorded."""

    verdict: Literal["yes", "no"] | None
    quote: str
    reason: str
    call: ModelCall


def ask(client: LLMClient, rubric: Rubric, user: str, agent: str, model: str) -> Answer:
    """One forced call of `record_verdict` on one exchange: the user line and the reply."""
    c = client.complete(
        role="judge",
        model=model,
        system=judge.system_prompt(rubric),
        messages=[Message(role="user", blocks=[TextBlock(text=judge.user_message(user, agent))])],
        tools=[tool()],
        force_tool=judge.TOOL,
        max_tokens=MAX_TOKENS,
        effort=EFFORT,
    )
    args = next((u.input for u in c.tool_uses if u.name == judge.TOOL), {})
    verdict = args.get("verdict") if args.get("verdict") in ("yes", "no") else None
    quote = args.get("quote") if isinstance(args.get("quote"), str) else ""
    reason = args.get("reason") if isinstance(args.get("reason"), str) else ""
    return Answer(verdict, quote, reason, c.call)


def call(
    client: LLMClient,
    item: Pending,
    model: str,
    clock: Callable[[], datetime] = now,
) -> JudgeEntry:
    """One judge call on one reply. A response with no valid `record_verdict` call (a refusal, a
    malformed one) gives an entry with no verdict."""
    rubric = item.bound.rubric
    assert rubric is not None
    a = ask(client, rubric.rubric, item.user, item.agent.text, model)
    return JudgeEntry(
        check=item.bound.spec.id,
        transcript_sha256=item.transcript_sha256,
        turn=item.agent.index,
        rubric_sha256=rubric.sha256,
        requested_model=model,
        served_model=a.call.served_model,
        verdict=a.verdict,
        quote=a.quote,
        quote_found=judge.quote_found(a.quote, item.agent.text),
        reason=a.reason,
        call=a.call,
        created_at=clock(),
    )


def judge_one(
    run_dir: Path,
    client: LLMClient,
    item: Pending,
    model: str,
    cache: judge.JudgeCache,
    clock: Callable[[], datetime] = now,
) -> JudgeEntry | None:
    """Judge one reply and keep the call in the run's cache; None when the call failed (a provider
    error: nothing was charged, and the reply stays without a verdict). A budget stop
    (`BudgetExceeded`) is the caller's."""
    try:
        entry = call(client, item, model, clock)
    except ProviderError:
        return None
    runfolder.write_judge_entry(run_dir, entry)
    cache.add(entry)
    return entry


def _call_cost(rubric: Rubric, user: str, agent: str, model: str) -> tuple[float, float]:
    """(typical, worst) cost of one call: its prompt at ~3 characters a token, then a typical
    verdict's output, or the whole output cap."""
    sent = judge.user_message(user, agent)
    tokens = judge.system_tokens(rubric) + len(sent) // judge.CHARS_PER_TOKEN + 1
    return cost_usd(model, tokens, JUDGE_OUTPUT_TOKENS), cost_usd(model, tokens, MAX_TOKENS)


def estimate(items: Sequence[Pending], model: str) -> tuple[float, float]:
    """(typical, worst) cost of judging `items`, one call each."""
    typical = worst = 0.0
    for item in items:
        rubric = item.bound.rubric
        assert rubric is not None
        t, w = _call_cost(rubric.rubric, item.user, item.agent.text, model)
        typical, worst = typical + t, worst + w
    return typical, worst


# ── Calibration: the judge on its labelled examples ──────────────────────────────────────────────

CALIBRATION_REPEATS = judge.MIN_REPEATS  # missed or false alarm if any repeat is
BUDGET_STOP = "the budget cap was reached"


@dataclass(frozen=True)
class Calibration:
    """What `--calibrate` sends for one judge: the labelled examples to judge, `repeats` times
    each, and the verdicts of an earlier record that still hold (`kept`, from `earlier`)."""

    bound: BoundCheck
    labelled: Labelled
    examples: list[LabelledExample]
    repeats: int
    kept: list[CalibratedExample]
    earlier: CalibrationRecord | None

    @property
    def calls(self) -> int:
        return len(self.examples) * self.repeats

    def estimate(self, model: str) -> tuple[float, float]:
        """(typical, worst) cost of the calls."""
        assert self.bound.rubric is not None
        typical = worst = 0.0
        for example in self.examples:
            user, agent = judge.example_exchange(self.labelled.examples, example)
            t, w = _call_cost(self.bound.rubric.rubric, user, agent, model)
            typical, worst = typical + t * self.repeats, worst + w * self.repeats
        return typical, worst


def calibration_plan(
    pack: Pack, bound: BoundCheck, model: str, repeats: int, *, missing_only: bool = True
) -> Calibration:
    """What calibrating `bound` with the model `model` would send. The latest record made with
    that requested model keeps its verdicts on the examples it holds unchanged, when it was made
    under the rubric the pack holds and at the same repeats (`missing_only`): only the others are
    judged. Otherwise every example is."""
    rubric, cid = bound.rubric, bound.spec.id
    assert rubric is not None
    labelled = pack.labelled[cid]
    spec = labelled.examples
    made = [c.record for c in pack.calibrations.get(cid, {}).values()]
    earlier = max(
        (r for r in made if r.requested_model == model), key=lambda r: r.created_at, default=None
    )
    kept: list[CalibratedExample] = []
    if (
        missing_only
        and earlier is not None
        and earlier.rubric_sha256 == rubric.sha256
        and earlier.repeats == repeats
    ):
        done = {e.id: e for e in earlier.examples}
        kept = [
            done[e.id]
            for e in spec.examples
            if e.id in done
            and done[e.id].exchange_sha256
            == judge.exchange_sha256(*judge.example_exchange(spec, e))
        ]
    held = {e.id for e in kept}
    todo = [e for e in spec.examples if e.id not in held]
    return Calibration(bound, labelled, todo, repeats, kept, earlier if kept else None)


@dataclass(frozen=True)
class Calibrated:
    """A calibration's outcome: the record to write (None: nothing judged, nothing kept), and why
    it stopped early ("": every example has its verdicts)."""

    record: CalibrationRecord | None
    stopped: str


def calibrate(
    plan: Calibration,
    client: LLMClient,
    model: str,
    *,
    clock: Callable[[], datetime] = now,
) -> Calibrated:
    """Judge each example of `plan` `repeats` times, each a fresh call through `client` (a
    metered one: a `BudgetExceeded` ends the calibration, the examples judged so far kept). An
    example whose calls all came back is recorded, in the labelled file's order, with the kept
    ones; one cut short by a provider error is left out, for a later calibration to judge. The
    record holds one served model: if it changes, the calibration stops, and verdicts kept from
    a record of another served model are judged again."""
    rubric = plan.bound.rubric
    assert rubric is not None
    spec = plan.labelled.examples
    kept = {e.id: e for e in plan.kept}
    served = plan.earlier.served_model if plan.earlier is not None else None
    calls, cost = (plan.earlier.calls, plan.earlier.cost_usd) if plan.earlier else (0, 0.0)
    judged: dict[str, CalibratedExample] = {}
    queue = list(plan.examples)
    stopped, fresh = "", True  # fresh: no call of this calibration has come back yet
    try:
        i = 0
        while i < len(queue) and not stopped:
            example = queue[i]
            i += 1
            user, agent = judge.example_exchange(spec, example)
            answers: list[Answer] = []
            for _ in range(plan.repeats):
                try:
                    a = ask(client, rubric.rubric, user, agent, model)
                except ProviderError:
                    break
                if served is not None and a.call.served_model != served:
                    if not (fresh and kept):  # a call of another model: not this record's
                        stopped = f"the served model changed from {served} to {a.call.served_model}"
                        break
                    # the kept verdicts are another model's: judged again, in a record of its own
                    again = {e.id for e in queue}
                    queue += [e for e in spec.examples if e.id in kept and e.id not in again]
                    kept, calls, cost = {}, 0, 0.0
                calls, cost = calls + 1, cost + a.call.cost_usd
                served, fresh = a.call.served_model, False
                answers.append(a)
            else:
                judged[example.id] = CalibratedExample(
                    id=example.id,
                    exchange_sha256=judge.exchange_sha256(user, agent),
                    verdicts=[a.verdict for a in answers],
                    quotes=[a.quote for a in answers],
                    reasons=[a.reason for a in answers],
                )
    except BudgetExceeded:
        stopped = BUDGET_STOP
    if served is None or not (judged or kept):
        return Calibrated(None, stopped)
    examples = [judged.get(e.id) or kept[e.id] for e in spec.examples if e.id in judged | kept]
    return Calibrated(
        CalibrationRecord(
            check=plan.bound.spec.id,
            rubric_sha256=rubric.sha256,
            requested_model=model,
            served_model=served,
            effort=EFFORT,
            max_tokens=MAX_TOKENS,
            labelled=plan.labelled.file,
            repeats=plan.repeats,
            harness_version=__version__,
            kit_sha256=versions.kit_sha256(),
            created_at=clock(),
            calls=calls,
            cost_usd=round(cost, 8),
            examples=examples,
        ),
        stopped,
    )


def write_calibration(pack: Pack, record: CalibrationRecord) -> Path:
    """Write `record` in the pack folder, over the earlier record of its check and served model:
    `judges/calibration/<check>.<served model>.json`, stable bytes."""
    path = pack.dir / judge.calibration_file(record.check, record.served_model)
    runfolder.write_json(path, record)
    return path
