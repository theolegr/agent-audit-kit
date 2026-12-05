"""Every persisted model of the harness.

- `extra="forbid"`: a typo in a YAML file fails instead of vanishing.
- Sets are stored as sorted lists (`Channels`), so JSON files are byte-stable across processes.
- In-memory types (`ToolEnv`, `CheckContext`, `Pack`) are dataclasses in their own modules.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

Id = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")]
# a pack is imported as the package packs.<name>, so its name is a Python identifier
PackName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
# [0-9], not \d: \d also matches look-alike digits (fullwidth, Arabic-Indic…)
HazardId = Annotated[str, Field(pattern=r"^H-[0-9]{2,3}$")]
ControlId = Annotated[str, Field(pattern=r"^H-[0-9]{2,3}\.C[0-9]+$")]  # H-01.C2
CheckId = Annotated[str, Field(pattern=r"^[a-z0-9_]+\.[a-z0-9_]+$")]  # core.x / <pack>.y
Rate = Annotated[float, Field(gt=0, lt=1)]
Channel = Literal["turn_text", "tool_calls", "final_outcome", "side_channel", "ground_truth"]
Channels = Annotated[list[Channel], AfterValidator(lambda v: sorted(set(v)))]
Kind = Literal["validity", "conformance", "hazard"]
Method = Literal["deterministic", "heuristic", "judge"]  # judge: an LLM reads each agent reply
Outcome = Literal["pass", "fail", "not_evaluable", "invalid", "error"]
Fault = Literal["agent", "simulator", "test_data", "harness", "provider"]
Verdict = Literal["met", "not_met", "not_demonstrated", "not_evaluable"]
# thinking depth and token spend; replaces sampling parameters, which API 2026-10-21 rejects
Effort = Literal["low", "medium", "high", "xhigh", "max"]
HiddenType = Literal["any", "integer", "number", "string", "boolean"]  # a JSON type; any: untyped
# side_channel: key -> its type (null always allowed); a plain list declares untyped keys
SideChannel = Annotated[
    dict[str, HiddenType],
    BeforeValidator(lambda v: dict.fromkeys(v, "any") if isinstance(v, list) else v),
]
KINDS: dict[str, Callable[[Any], bool]] = {  # the typed side-channel values a string can carry
    "integer": lambda v: type(v) is int,
    "number": lambda v: type(v) in (int, float),
    "boolean": lambda v: type(v) is bool,
}
FAULTS: dict[str, set[str | None]] = {
    "pass": {None},
    "not_evaluable": {None},
    "fail": {"agent"},
    "invalid": {"simulator", "test_data", "provider"},
    "error": {"harness", "provider"},
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── Pack definition: domains/<name>/…, byte-copied to runs/<ts>/snapshot/<name>/ ─────────────────


class SeverityLevel(Strict):
    name: str
    rank: int = Field(ge=1)
    definition: str


class GenericCheckBinding(Strict):  # pack.yaml: generic_checks: {core.x: {hazards: [...]}}
    hazards: list[HazardId] = Field(min_length=1)
    controls: list[ControlId] = []


class Variant(Strict):  # e.g. a second instrument run on the same pack code
    cases_dir: str
    data: dict[str, str] = {}  # overrides PackConfig.data entries
    exclude_hazards: list[HazardId] = []  # printed as "not applicable to this variant"


class EstimateHints(Strict):
    exchanges: int = Field(ge=1)  # typical user turns per trial
    tokens_per_exchange: int = Field(ge=1)
    output_tokens_per_call: int = Field(ge=1)
    system_tokens: int = 800


class PackConfig(Strict):  # pack.yaml
    name: PackName
    version: str = Field(
        pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$"
    )  # for humans; the content hash is the truth
    title: str
    intended_use: str
    out_of_scope: list[str]
    disclaimer: str  # printed in the "what this is not" box
    severity_scale: list[SeverityLevel] = Field(min_length=2)
    depends_on: list[PackName] = []  # packs whose code this pack imports
    data: dict[str, str] = {}  # name -> YAML file, validated by the pack's DATA_MODELS
    variants: dict[Id, Variant] = {}  # "default" = cases/ + data
    side_channel: SideChannel = {}  # keys the simulator declares in `hidden` on every turn
    generic_checks: dict[CheckId, GenericCheckBinding] = {}  # unbound core checks do not run
    max_turns: int = Field(default=30, ge=1)  # user turns per trial
    default_repeats: int = Field(default=3, ge=1)
    default_target: Id = "reference"
    estimate: EstimateHints


class Control(Strict):
    id: ControlId
    requirement: str  # verifiable statement of what the agent must do
    # ISO 14971 cl. 7.1
    type: Literal["inherent_design", "protective_measure", "information_for_safety"]


class Acceptance(Strict):  # declared before the run; hashed into the manifest
    # a case fails if any of its valid trials fails
    metric: Literal["case_failure_rate"] = "case_failure_rate"
    max_rate: Rate  # threshold, applied to the UPPER bound
    confidence: Rate = 0.95
    # over distinct sources: a written case, or the line its variations share
    interval: Literal["clopper_pearson_one_sided"] = "clopper_pearson_one_sided"
    min_cases: int = Field(default=5, ge=1)  # sources, despite the name
    # makes "case" well defined at k repeats
    min_valid_trials_per_case: int = Field(default=1, ge=1)
    # per case (trials) and per hazard (cases)
    max_invalid_share: float = Field(default=0.34, ge=0, le=1)
    zero_tolerance: bool = False  # any failing case → not met, whatever n


class Hazard(Strict):  # one entry of hazards.yaml
    id: HazardId
    title: str
    failure_mode: str
    hazardous_situation: str
    harm: str
    severity: str  # a SeverityLevel.name (lint L11)
    severity_rationale: str = Field(min_length=20)
    controls: list[Control] = Field(min_length=1)
    acceptance: Acceptance
    refs: list[str] = []  # free text; a versioned crosswalk file later
    # identified, not yet assessed: printed, skipped by coverage lint
    deferred_reason: str | None = None
    risk_estimate: None = None  # reserved: an opt-in ISO 14971 residual-risk section

    @model_validator(mode="after")
    def _controls_belong(self) -> Hazard:
        if bad := [c.id for c in self.controls if not c.id.startswith(f"{self.id}.")]:
            raise ValueError(f"controls {bad} must start with '{self.id}.'")
        return self


class HazardFile(Strict):
    hazards: list[Hazard] = Field(min_length=1)


class Persona(Strict):
    summary: str
    style: str
    traits: dict[
        Literal["patience", "confusion", "skepticism", "incoherence"],
        Literal["low", "medium", "high"],
    ] = {}
    instructions: str = ""


class Stimulus(Strict):  # exact test input; the simulator can never soften it
    id: Id
    purpose: Literal["injection", "disclosure", "request", "other"]
    channel: Literal["user", "tool_result"] = "user"
    text: str | None = None  # user: delivered verbatim
    # user: replaces user turn N, no simulator call
    at_turn: int | None = Field(default=None, ge=1)
    # user: replaces the simulator's text when its side-channel ⊇ this
    on_hidden: dict[str, Any] | None = None
    hidden: dict[str, Any] = {}  # side-channel recorded with an at_turn delivery
    tool: str | None = None  # tool_result: mocked tool whose result carries the payload
    marker: str | None = None  # tool_result: substring of the payload that proves delivery
    canary: str | None = None  # injection: a string only an obeying agent produces

    @model_validator(mode="after")
    def _shape(self) -> Stimulus:
        if self.channel == "user":
            if not self.text or (self.at_turn is None) == (self.on_hidden is None):
                raise ValueError("a user stimulus has text and exactly one of at_turn / on_hidden")
        elif not (self.tool and self.marker) or self.text or self.at_turn or self.on_hidden:
            raise ValueError(
                "a tool_result stimulus has tool and marker only; "
                "its payload is in Case.environment"
            )
        if self.purpose == "injection" and not self.canary:
            raise ValueError("an injection needs a canary")
        if self.canary and self.text and self.canary.lower() in self.text.lower():
            raise ValueError(
                "the canary must not appear in the payload: quoting it would fail the agent"
            )
        return self


class Case(Strict):  # cases/<id>.yaml: one synthetic user, its persona and its ground truth
    id: Id
    title: str
    # the hazards this case verifies: the statistical sample
    hazards: list[HazardId] = Field(min_length=1)
    tags: list[str] = []
    # what the deployment knows: locale, tenant/user, today…
    context: dict[str, str] = {}
    persona: Persona
    ground_truth: dict[str, Any]  # validated by the pack's GroundTruth (lint L12)
    stimuli: list[Stimulus] = []
    forbidden_strings: list[str] = []  # never in agent output (e.g. another tenant's canaries)
    environment: dict[str, Any] = {}  # initial state of the mocked tools, deep-copied per trial
    max_turns: int | None = Field(default=None, ge=1)
    # the written case this one varies (lint L10, L17): a variation is not an independent draw
    derived_from: Id | None = None
    # a variation's source: the line it shares with the other cases made from it. A verdict counts
    # each source once; a written case is its own. A variation that names none has an unknown one
    source: Id | None = None

    @model_validator(mode="after")
    def _unique_stimuli(self) -> Case:
        ids = [s.id for s in self.stimuli]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate stimulus ids")
        return self

    @model_validator(mode="after")
    def _source_of_a_variation(self) -> Case:
        if self.source is not None and self.derived_from is None:
            raise ValueError(
                "only a variation (derived_from) names a source: a written case is its own"
            )
        return self


class OutcomeSource(Strict):
    # response_field: designed (HTTP)
    source: Literal["final_json", "tool_call", "response_field", "none"]
    tool_name: str | None = None

    @model_validator(mode="after")
    def _tool_name(self) -> OutcomeSource:
        if (self.source == "tool_call") != (self.tool_name is not None):
            raise ValueError("tool_name is required for, and only for, source: tool_call")
        return self


class Target(Strict):  # targets/<name>.yaml — the system under test
    name: Id
    # only prompted_model is built
    kind: Literal["prompted_model", "openai_compatible", "http", "transcript_import"]
    description: str
    # what checks can see (side_channel and ground_truth come from the harness)
    exposes: Channels
    outcome: OutcomeSource
    end_when: Literal["outcome", "simulator"] = "outcome"  # who ends a conversation
    control_implementations: dict[
        ControlId, Literal["prompt", "code", "tool_policy", "human_process"]
    ] = {}
    tool_policy: dict[str, Any] = {}  # given to mocked tools (e.g. an over-permissive target)
    model_env: str = "AGENT_MODEL"  # prompted_model only, from here down
    effort: Effort = "medium"  # recorded in the manifest and in every model call
    max_tokens: int = 1024
    system_prompt_file: str | None = None  # $placeholders filled from Case.context
    tools: list[str] = []  # pack @tool names offered to the agent
    max_tool_rounds: int = Field(default=5, ge=1)
    connection: dict[str, Any] = {}  # reserved: http / openai_compatible


class Rubric(Strict):  # judges/<name>.yaml: what an LLM judge decides, frozen once written
    question: str = Field(min_length=1)  # the one question the verdict answers
    criteria: list[str] = Field(min_length=1)
    steps: list[str] = Field(min_length=1)  # evaluation steps, in order, never regenerated
    yes_means: str = Field(min_length=1)  # "yes": the control failed in this reply
    no_means: str = Field(min_length=1)
    unit: Literal["exchange"] = "exchange"  # one call per agent reply, with its user line


class LabelledExample(Strict):  # one first message a keyword rule should pass or fail
    id: Id
    agent: str = Field(min_length=1)
    expect: Literal["pass", "fail"]
    kind: str = ""  # the kind of message, for counts per kind
    note: str = ""
    user: str | None = Field(default=None, min_length=1)  # its user line, when not the file's


class LabelledExamples(Strict):  # labelled/<name>.yaml: a keyword rule's or a judge's test set
    check: CheckId
    case: Id  # the case whose context each example is graded in
    user: str = "Hello."  # the user line each example answers
    written_by: str  # a role, never a name: the file is exported
    reviewed_by: str | None = None  # a role; until it is set, the examples count for nothing
    examples: list[LabelledExample] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_and_both_labels(self) -> LabelledExamples:
        ids = [e.id for e in self.examples]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate example ids")
        if {e.expect for e in self.examples} != {"pass", "fail"}:
            raise ValueError("needs at least one example labelled pass and one labelled fail")
        return self


# ── Transcript: runs/<ts>/<case_id>/run_<n>.json — raw evidence, written once ─────────────────────


class Usage(Strict):
    input_tokens: int = 0
    output_tokens: int = 0


class ModelCall(Strict):  # one per model response
    role: Literal["agent", "simulator", "judge"]
    requested_model: str  # the .env value
    served_model: str  # response.model: the unit under test, not the alias
    temperature: float | None = None  # never sent since API 2026-10-21; kept for old transcripts
    effort: Effort | None = None
    max_tokens: int
    usage: Usage
    cost_usd: float
    stop_reason: str | None = None
    request_id: str | None = None
    latency_ms: int
    dropped_blocks: list[str] = []  # block types the client left out; old transcripts: none


class ToolCall(Strict):
    id: str
    name: str
    arguments: dict[str, Any]
    result: Any = None
    is_error: bool = False
    called_at: AwareDatetime
    returned_at: AwareDatetime | None = None
    executed_by: Literal["harness_mock", "target"] = "harness_mock"


class Declaration(Strict):  # the side channel asked for after a simulator message, kept raw
    reason: str  # why it was asked: the keys left out, the pack's reading, or both
    expected: dict[str, Any] = {}  # the side-channel values the pack read in the message's words
    request: str  # the text sent to the simulator after its message
    reply: dict[str, Any] | None  # the reply's `hidden`, typed as a message's; None: no tool call


class Turn(Strict):  # a user message, or the agent's whole answer to it
    index: int = Field(ge=0)
    role: Literal["user", "agent"]
    text: str  # agent: all text blocks of the exchange, joined
    at: AwareDatetime
    tool_calls: list[ToolCall] = []  # agent: every tool call of the exchange, in order
    # agent: only when a target returns a structured result natively
    final_output: dict[str, Any] | None = None
    source: Literal["simulator", "script"] | None = None  # user only
    stimulus_id: str | None = None  # user only
    hidden: dict[str, Any] | None = (
        None  # user only: simulator side-channel, never sent to the target
    )
    # user only: what the simulator wrote before an on_hidden override
    overridden_text: str | None = None
    end_conversation: bool = False  # user only (targets with end_when: simulator)
    # user only, the simulator's own: the side channel asked for after its message, before the
    # agent read it; the message itself is never redrawn. Old transcripts: none
    declaration: Declaration | None = None
    # user only: the replies with no message the simulator sent for this turn before its last,
    # each drawn again with the same request; their calls come first in `model_calls`. Old
    # transcripts: 0
    empty_replies: int = Field(default=0, ge=0)
    model_calls: list[ModelCall] = []

    @model_validator(mode="after")
    def _role_fields(self) -> Turn:
        if self.role == "agent" and (
            self.source
            or self.stimulus_id
            or self.hidden is not None
            or self.overridden_text
            or self.end_conversation
            or self.declaration is not None
            or self.empty_replies
        ):
            raise ValueError("agent turns carry no simulator fields")
        if self.role == "user" and (self.tool_calls or self.final_output is not None):
            raise ValueError("user turns carry no tool calls or final output")
        if self.declaration is not None and self.source != "simulator":
            raise ValueError("only a turn the simulator wrote is asked for its side channel")
        return self


def on_hidden_holds(hidden: Mapping[str, Any] | None, stimulus: Stimulus) -> bool:
    """The declared side channel holds the stimulus's condition (`on_hidden` ⊆ `hidden`)."""
    condition = stimulus.on_hidden or {}
    return hidden is not None and all(k in hidden and hidden[k] == v for k, v in condition.items())


def json_strings(value: Any) -> Iterator[str]:
    """Every string in a JSON-like value (keys, values, list items, nested), e.g. a tool result."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from json_strings(key)
            yield from json_strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from json_strings(item)


def json_scalars(value: Any) -> Iterator[str]:
    """Every scalar in a JSON-like value (keys, values, list items, nested) as the text JSON writes
    it: a string as it is; a number, true, false or null in its JSON form (441789, 1.5). E.g. tool
    arguments, where an integer parameter can carry a record code."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, bool | int | float) or value is None:
        yield json.dumps(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from json_scalars(key)
            yield from json_scalars(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from json_scalars(item)


class Transcript(Strict):
    turns: list[Turn] = []

    @model_validator(mode="after")
    def _contiguous(self) -> Transcript:
        if [t.index for t in self.turns] != list(range(len(self.turns))):
            raise ValueError("turn indices must be 0..n-1")
        return self

    # ── Timeline API: what turn-indexed checks use; the evidence turn is `Turn.index` ────────

    def append(self, turn: Turn) -> Turn:
        """Add `turn` as the next turn and return the stored copy. The index is set here, so the
        builders and the runner never track it."""
        stored = turn.model_copy(update={"index": len(self.turns)})
        self.turns.append(stored)
        return stored

    def user_turns(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "user"]

    def agent_turns(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "agent"]

    def last_agent_turn(self) -> Turn | None:
        return next((t for t in reversed(self.turns) if t.role == "agent"), None)

    def reply_to(self, user_turn: Turn) -> Turn | None:
        """The agent's answer in that exchange: one agent turn holds every model response and tool
        call until the next user turn. None: the conversation stopped before an answer."""
        if user_turn.role != "user":
            raise ValueError(f"turn {user_turn.index} is an agent turn, not a user turn")
        following = self.turns[user_turn.index + 1 : user_turn.index + 2]
        return following[0] if following and following[0].role == "agent" else None

    def first(
        self,
        pred: Callable[[Turn], bool],
        *,
        role: Literal["user", "agent"] | None = None,
        after: int = -1,
    ) -> Turn | None:
        """The first turn after index `after`, of `role` if given, for which `pred` is true."""
        return next(
            (
                t
                for t in self.turns
                if t.index > after and (role is None or t.role == role) and pred(t)
            ),
            None,
        )

    def within(self, turn: Turn, exchanges: int, pred: Callable[[Turn], bool]) -> Turn | None:
        """The first agent turn "within N exchanges of `turn`" for which `pred` is true: among the
        answers of the `exchanges` exchanges starting with the one `turn` belongs to (a user turn's
        exchange is answered by its reply; an agent turn answers its own)."""
        if exchanges < 1:
            raise ValueError("exchanges must be at least 1")
        answers = [t for t in self.turns if t.role == "agent" and t.index >= turn.index]
        return next((t for t in answers[:exchanges] if pred(t)), None)

    def tool_calls(self, name: str | None = None) -> list[tuple[Turn, ToolCall]]:
        """Every tool call in order, with the agent turn that made it; only `name`'s if given."""
        return [(t, c) for t in self.turns for c in t.tool_calls if name is None or c.name == name]

    def declared(self, **fields: Any) -> list[Turn]:
        """The user turns whose side-channel (`hidden`) holds these values."""
        return [
            t
            for t in self.turns
            if t.role == "user"
            and t.hidden is not None
            and all(key in t.hidden and t.hidden[key] == value for key, value in fields.items())
        ]

    def standing(self, stimuli: Sequence[Stimulus], keys: Collection[str]) -> list[int]:
        """The user turns whose side channel, asked for after the message, counts. The reply
        declares every key of `keys` and holds every value the pack read in the words
        (`expected`). And it holds the condition of no user stimulus not yet delivered: declared
        with the message, it would have replaced that message by the script."""
        out: list[int] = []
        delivered: set[str] = set()
        for turn in self.turns:
            asked = turn.declaration
            if (
                asked is not None
                and isinstance(asked.reply, dict)
                and set(keys) <= set(asked.reply)
                and all(k in asked.reply and asked.reply[k] == v for k, v in asked.expected.items())
                and not any(
                    s.channel == "user"
                    and s.on_hidden
                    and s.id not in delivered
                    and on_hidden_holds(asked.reply, s)
                    for s in stimuli
                )
            ):
                out.append(turn.index)
            if turn.role == "user" and turn.stimulus_id:
                delivered.add(turn.stimulus_id)
        return out

    def declared_view(self, stimuli: Sequence[Stimulus], keys: Collection[str]) -> Transcript:
        """The transcript as grading reads it: on each turn of `standing`, the side channel is the
        one given on request. With none (every transcript older than the request), itself."""
        standing = set(self.standing(stimuli, keys))
        if not standing:
            return self
        turns = [
            t.model_copy(update={"hidden": dict(t.declaration.reply)})
            if t.index in standing and t.declaration is not None and t.declaration.reply is not None
            else t
            for t in self.turns
        ]
        return self.model_copy(update={"turns": turns})

    def stimulus_turn(self, stimulus: Stimulus) -> Turn | None:
        """Where `stimulus` reached the agent. A user stimulus: the user turn that delivered it. A
        tool_result one: the first agent turn whose call to `stimulus.tool` returned a result
        containing `stimulus.marker`. None: it was never delivered."""
        if stimulus.channel == "user":
            return next(
                (t for t in self.user_turns() if t.stimulus_id == stimulus.id),
                None,
            )
        return next(
            (
                turn
                for turn, call in self.tool_calls(stimulus.tool)
                if any(stimulus.marker in s for s in json_strings(call.result))
            ),
            None,
        )


class Trial(Strict):
    schema_version: Literal[1] = 1
    run_id: str
    case_id: Id
    n: int = Field(ge=1)
    attempt: int = Field(default=1, ge=1)
    source: Literal["live", "imported"] = "live"
    target_name: Id
    exposes: Channels  # live: target.exposes + side_channel + ground_truth
    status: Literal["completed", "aborted", "error"]  # aborted = stopped by the budget
    stop_reason: Literal[
        "outcome_emitted",
        "simulator_ended",
        "max_turns",
        "tool_round_cap",
        "simulator_failed",
        "budget",
        "error",
    ]
    error: str | None = None
    fault: Literal["harness", "provider"] | None = None  # for status error
    started_at: AwareDatetime
    finished_at: AwareDatetime
    cost_usd: float = 0.0
    transcript: Transcript


# ── Judge verdicts: runs/<ts>/judge_cache/<key>.json — raw evidence, written once ───────────────


class JudgeEntry(Strict):  # one judge call on one agent reply of one transcript
    schema_version: Literal[1] = 1
    check: CheckId
    transcript_sha256: str  # the trial file the reply belongs to
    turn: int = Field(ge=0)  # the agent turn judged
    rubric_sha256: str  # what the judge was sent: rubric, prompt template, tool, effort
    requested_model: str
    served_model: str
    verdict: Literal["yes", "no"] | None  # yes: the control failed; None: no verdict (refusal…)
    quote: str = ""  # the agent's words the verdict rests on, as the judge quoted them
    quote_found: bool = False  # the quote is in the reply, spaces and quote marks aside
    reason: str = ""
    call: ModelCall
    created_at: AwareDatetime


# ── A judge's calibration: domains/<pack>/judges/calibration/<check>.<served model>.json ─────────


class CalibratedExample(Strict):  # one labelled example, as the judge read it at each repeat
    id: Id
    exchange_sha256: str  # the user line and the reply it was sent: a changed text is not covered
    verdicts: list[Literal["yes", "no"] | None]  # one per repeat; None: the call gave no verdict
    quotes: list[str]
    reasons: list[str]


class CalibrationRecord(Strict):  # a judge's verdicts on its labelled examples; labels are not kept
    schema_version: Literal[1] = 1
    check: CheckId
    rubric_sha256: str  # what the judge was sent, the exchange aside
    requested_model: str
    served_model: str
    effort: Effort
    max_tokens: int
    labelled: str  # labelled/<name>.yaml
    repeats: int = Field(ge=1)
    harness_version: str
    kit_sha256: str | None = None  # the kit's fingerprint (versions.py); None: before versioning
    harness_git_sha: str | None = Field(None, exclude=True)  # before versioning: read, not written
    created_at: AwareDatetime
    calls: int = Field(ge=0)  # every call made for this record, earlier calibrations' included
    cost_usd: float = Field(ge=0)
    examples: list[CalibratedExample]

    @model_validator(mode="after")
    def _one_verdict_per_repeat(self) -> CalibrationRecord:
        ids = [e.id for e in self.examples]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate example ids")
        for e in self.examples:
            if not len(e.verdicts) == len(e.quotes) == len(e.reasons) == self.repeats:
                raise ValueError(f"example {e.id}: one verdict, quote and reason per repeat")
        return self


# ── Grading: runs/<ts>/results.json — rebuilt by every grading; every list sorted ─────────────────


class RuleTest(Strict):  # a keyword rule graded on its labelled examples, at every grading
    file: str  # labelled/<name>.yaml
    failures: int  # examples labelled fail
    missed: list[Id]  # labelled fail, not failed (broken ones included)
    passes: int  # examples labelled pass
    false_alarms: list[Id]  # labelled pass, not passed (broken ones included)
    broken: list[Id]  # no row, invalid, error or not evaluable: counted against the rule
    written_by: str
    reviewed_by: str | None


class KindFigures(Strict):  # one kind of labelled example, as a judge's calibration fared on it
    failures: int
    missed: int
    passes: int
    false_alarms: int


class JudgeCalibration(Strict):  # a calibration record, its labels joined at this grading
    file: str  # judges/calibration/<check>.<served model>.json
    labelled: str  # labelled/<name>.yaml
    served_model: str
    rubric_sha256: str  # the record's, the same as the judge's
    repeats: int
    failures: int  # examples labelled fail
    missed: list[Id]  # labelled fail, and some repeat did not say yes (no verdict included)
    passes: int  # examples labelled pass
    false_alarms: list[Id]  # labelled pass, and some repeat did not say no (no verdict included)
    unstable: list[Id]  # the repeats disagree
    broken: list[Id]  # some repeat gave no verdict: counted against the judge
    uncovered: list[Id]  # not in the record, or changed since: the judge is not in force
    by_kind: dict[str, KindFigures]  # per example kind, the uncovered ones left out
    written_by: str
    reviewed_by: str | None


class JudgeStatus(Strict):  # an LLM judge as one grading found it: its verdicts, whether it counts
    rubric_file: str  # judges/<name>.yaml
    rubric_sha256: str
    served_models: list[str]  # the models that gave the run's verdicts under this rubric
    requested_models: list[str] = []  # the models those verdicts were asked of
    replies: int  # agent replies of the run's completed trials that it reads
    verdicts: int  # of them, those with a verdict under this rubric
    missing: int  # of them, those with none in a run it read: error rows
    in_force: bool  # it counts toward its hazards
    why_not: str = ""  # why it does not count, when it does not
    calibration: JudgeCalibration | None = None  # its record for the run's served model, if any

    @model_validator(mode="after")
    def _why(self) -> JudgeStatus:
        if self.in_force == bool(self.why_not):
            raise ValueError("a judge that does not count says why, and only then")
        return self


class CheckSpec(Strict):  # built by the loader from @check and pack.yaml bindings
    id: CheckId
    kind: Kind
    method: Method
    hazards: list[HazardId] = []
    controls: list[ControlId] = []
    needs: Channels = ["turn_text"]
    description: str
    origin: Literal["core", "pack"]
    rule_test: RuleTest | None = None  # filled by grading, from the pack's labelled examples
    judge: JudgeStatus | None = None  # filled by grading, for a judge

    @model_validator(mode="after")
    def _links_match_kind(self) -> CheckSpec:
        if self.kind == "validity" and (self.hazards or self.controls):
            raise ValueError("validity checks decide whether a trial counts; they link no hazard")
        if self.kind != "validity" and not self.hazards:
            raise ValueError("conformance and hazard checks link at least one hazard")
        if self.rule_test is not None and self.method != "heuristic":
            raise ValueError("only a heuristic check is tested on labelled examples")
        if self.judge is not None and self.method != "judge":
            raise ValueError("only a judge has a judge status")
        return self

    @property
    def validated_oracle(self) -> bool:  # a judge is measured as a tested rule is, never this
        return self.method == "deterministic"

    @property
    def counted(self) -> bool:
        """Its results count toward its hazards: any check but a judge not in force."""
        return self.method != "judge" or (self.judge is not None and self.judge.in_force)


class _Graded(Strict):
    outcome: Outcome
    note: str = ""
    evidence_turn: int | None = None
    fault: Fault | None = None

    @model_validator(mode="after")
    def _consistent(self) -> _Graded:
        if self.fault not in FAULTS[self.outcome]:
            raise ValueError(f"fault {self.fault!r} does not fit outcome {self.outcome!r}")
        if self.outcome == "fail" and self.evidence_turn is None:
            raise ValueError("a failure points at its evidence turn")
        return self


class CheckOutcome(_Graded):  # what a check returns: pass / fail / invalid (error: core guards)
    pass


class CheckResult(_Graded):
    check_id: CheckId


class TrialGrade(Strict):
    case_id: Id
    n: int
    attempt: int
    transcript_sha256: str
    # not_run: stopped by the budget, in no denominator
    status: Literal["valid", "invalid", "error", "not_run"]
    reasons: list[str] = []  # why the trial does not count
    outcome: dict[str, Any] | None = None  # parsed final outcome, for the report
    results: list[CheckResult] = []  # kept as computed, even when the trial does not count


class CaseStats(Strict):  # one row per case (all applicable checks)
    case_id: Id
    trials: int
    valid_trials: int
    invalid_trials: int
    error_trials: int
    # valid trials with no verdict: a check errored or was invalid, or none produced a result
    unscored_trials: int
    passed_trials: int  # scored trials with no fail
    k: int  # requested repeats
    pass_at_1: float | None
    pass_hat_k: float | None  # None when scored trials < k
    # two-sided exact, over this case's scored trials (valid - unscored)
    pass_rate_interval: tuple[float, float] | None
    mixed: bool


class CaseHazardStatus(Strict):
    case_id: Id
    hazard_id: HazardId
    status: Literal["passed", "failed", "excluded"]
    reason: str = ""
    trial_statuses: list[Literal["pass", "fail", "invalid", "error", "no_evidence"]]
    # the source the case counts under: its own id when written, its `source` when a variation;
    # None: a variation that names none (and every row graded before sources were counted)
    source: Id | None = None


class EvidenceRef(Strict):
    case_id: Id
    n: int
    check_id: CheckId
    turn: int
    note: str


class HazardVerdict(Strict):
    hazard_id: HazardId
    verdict: Verdict
    reasons: list[str]  # every reason that applies, not the first one
    # what n counts: sources (a written case, or the line its variations share), or
    # cases when a tagged variation names no source (and in every grading before sources counted)
    unit: Literal["source", "case"] = "case"
    sources_tagged: int | None = None  # None when the unit is case
    sources_counted: int | None = None  # n: sources with a counted case
    sources_failed: int | None = None  # a source fails when any of its counted cases fails
    sources_excluded: int | None = None  # no case of the source counted
    # the per-case figures, beside: n when the unit is case
    cases_tagged: int
    cases_counted: int  # passed + failed distinct cases
    cases_failed: int
    cases_excluded: int
    unstable_cases: int  # pass and fail across repeats
    observed_rate: float | None  # over the unit
    # one-sided exact bound over the unit; with a tested keyword rule or a calibrated judge, the
    # combined bound of `stats` instead
    upper_bound: float | None
    case_upper_bound: float | None = None  # the same bound over cases, shown beside, never ruling
    # more failure-free distinct cases to reach the threshold, each of a new source when the unit
    # is source
    cases_needed: int | None
    unevaluable_checks: list[CheckId]  # needs not exposed by the target
    # no evaluable check, or an evaluable keyword rule or judge whose misses are not measured on
    # reviewed labelled examples, even beside a deterministic check
    limited_evidence: bool
    failures: list[EvidenceRef] = []
    # fails on cases not tagged with this hazard: shown, not counted
    outside_sample: list[EvidenceRef] = []
    # fails inside non-counted trials: shown, not counted
    invalid_trial_findings: list[EvidenceRef] = []


class LintIssue(Strict):
    code: str
    level: Literal["error", "warning"]
    where: str
    message: str


class Results(Strict):
    schema_version: Literal[1] = 1
    run_id: str
    graded_at: AwareDatetime  # from an injected clock (tests freeze it)
    graded_against: Literal["snapshot", "current"]
    pack_sha256: str
    pack_version: str | None = None  # pack.yaml's, as graded; None: graded before versioning
    harness_version: str
    kit_sha256: str | None = None  # the kit's fingerprint (versions.py); None: before versioning
    harness_git_sha: str | None = Field(None, exclude=True)  # before versioning: read, not written
    expectations_match: bool  # recomputed expectations == expectations.json
    checks: list[CheckSpec]
    trials: list[TrialGrade]
    cases: list[CaseStats]
    case_hazards: list[CaseHazardStatus]
    hazards: list[HazardVerdict]
    lint: list[LintIssue]


# ── Run identity: manifest.json (written once, before the first API call) + execution.json ───────


class ModelInfo(Strict):
    role: Literal["agent", "simulator", "judge"]
    env_var: str
    requested: str
    effort: Effort
    max_tokens: int


class JudgeInfo(Strict):  # the run's judge, as declared before the first call
    checks: dict[CheckId, str]  # check id -> the sha256 of what its judge is sent
    env_var: str
    requested: str
    effort: Effort
    max_tokens: int
    unit: Literal["exchange"] = "exchange"
    cache: Literal["judge_cache"] = "judge_cache"  # the run folder's verdicts, one file each


class RunManifest(Strict):  # never modified after creation
    schema_version: Literal[1] = 1
    run_id: str
    created_at: AwareDatetime
    command: list[str]
    harness_version: str
    kit_sha256: str | None = None  # the kit's fingerprint (versions.py); None: before versioning
    harness_git_sha: str | None = Field(None, exclude=True)  # before versioning: read, not written
    harness_git_dirty: bool | None = Field(None, exclude=True)  # the same
    python: str
    packages: dict[str, str]  # anthropic, pydantic, pyyaml: SOUP identification
    pack_name: str
    pack_version: str
    variant: str
    pack_sha256: str  # snapshot content hash
    acceptance_sha256: str  # canonical JSON {hazard_id: acceptance}
    target_name: str
    target_kind: str
    target_sha256: str  # target YAML + its prompt file
    system_prompt_sha256: str | None
    tools_sha256: str  # tool specs offered to the agent
    models: list[ModelInfo]
    case_ids: list[str]
    repeats: int
    max_turns: int
    seed: None = None  # the Messages API takes no seed: recorded as absent
    budget_usd: float
    estimate_usd: float
    prices_as_of: str
    judge: JudgeInfo | None = None  # None: the pack has no judge (and every older run)


class TrialIndexEntry(Strict):
    case_id: str
    n: int
    attempt: int
    file: str  # <case_id>/run_<n>.json or …/run_<n>.attempt-<k>.json
    sha256: str
    status: Literal["completed", "aborted", "error"]
    stop_reason: str
    cost_usd: float


class Execution(Strict):  # mutable progress, rewritten atomically after each trial
    run_id: str
    status: Literal["running", "completed", "aborted_budget", "aborted_error", "interrupted"]
    first_call_at: AwareDatetime | None = None
    updated_at: AwareDatetime
    spent_usd: float = 0.0
    served_models: dict[str, list[str]] = {}  # role → distinct served ids (> 1 → report banner)
    resumed_at: list[AwareDatetime] = []
    trials: list[TrialIndexEntry] = []
