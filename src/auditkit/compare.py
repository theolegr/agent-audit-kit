"""Two gradings side by side: each risk's verdict and counts on both sides, the changed risks
first, and what differs between the two records, each difference named by its cause.

The causes: agent (the target, its prompt, its tools or its served model), kit (the harness, its
Python and packages, its checks, the criteria, the simulator, a trial the harness broke on),
cases (the case selection, the trials graded, a run that stopped early, a trial the provider
failed, or any other pack file), and chance when the conversations differ and nothing recorded
does. Two gradings of the same conversations can only differ by kit. Each risk also gets an
exact paired test (McNemar) on the sources counted on both sides, as its verdict counts them, or
on its cases when one names no source. Files only: no pack code runs, no API call.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from pathlib import PurePosixPath
from typing import Any

from pydantic import ValidationError

from auditkit.pack import PackError, read_model
from auditkit.report import BEFORE_VERSIONING, criterion, inline, kit_code
from auditkit.runfolder import (
    SNAPSHOT,
    Grading,
    declared_acceptance,
    snapshot_files,
)
from auditkit.schema import (
    Acceptance,
    CaseHazardStatus,
    CheckSpec,
    HazardFile,
    HazardVerdict,
    Results,
    RunManifest,
    Trial,
    TrialGrade,
)
from auditkit.stats import CaseStatus, detectable_change, mcnemar_exact, source_status

AGENT, KIT, CASES, CHANCE = "agent", "kit", "cases", "chance"
CAUSES = (AGENT, KIT, CASES)  # the order they are named in
CODE_ONLY = "The kit's code differs; its checks and criteria as recorded do not."
TITLE_LIMIT = 80
Criteria = tuple[dict[str, Acceptance] | None, dict[str, Acceptance] | None]


@dataclass(frozen=True)
class Difference:
    """One recorded field that differs. Values are raw: the report escapes them."""

    cause: str
    what: str
    a: str
    b: str
    # the kit's fingerprint, or its commit before versioning: the only record of the core's code
    code: bool = False


@dataclass(frozen=True)
class RiskRow:
    hazard_id: str
    title: str | None
    a: HazardVerdict | None
    b: HazardVerdict | None
    facts: tuple[str, ...]  # raw, for a changed risk: what else moved with it

    @property
    def changed(self) -> bool:
        if self.a is None or self.b is None:
            return True
        return _counts(self.a) != _counts(self.b)


@dataclass(frozen=True)
class Comparison:
    a: Grading
    b: Grading
    same: bool  # the same conversations: the same transcripts graded on both sides
    shared: int  # conversations graded on both sides
    differences: tuple[Difference, ...]
    causes: tuple[str, ...]
    risks: tuple[RiskRow, ...]  # changed first
    paired: tuple[Paired, ...]  # one per risk, in the order of `risks`

    @property
    def changed(self) -> list[RiskRow]:
        return [r for r in self.risks if r.changed]

    @property
    def code_only(self) -> bool:
        """The kit differs by its code alone, the checks and criteria as recorded the same."""
        kit = [d for d in self.differences if d.cause == KIT]
        return bool(kit) and all(d.code for d in kit)


def _counts(v: HazardVerdict) -> tuple[Any, ...]:
    return (
        v.verdict,
        v.unit,
        v.sources_counted,
        v.sources_failed,
        v.cases_counted,
        v.cases_failed,
        v.upper_bound,
    )


def _conversations(results: Results) -> set[tuple[str, int, int, str]]:
    return {(g.case_id, g.n, g.attempt, g.transcript_sha256) for g in results.trials}


def _text(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, list | tuple):
        return ", ".join(map(str, value)) or "none"
    return str(value)


def _sha(value: str | None) -> str:
    return "unknown" if value is None else value[:12]


def _code(record: RunManifest | Results) -> str:
    """The kit's code as a record names it: its fingerprint, or its commit before versioning."""
    if record.kit_sha256 is not None:
        return f"sha256 {record.kit_sha256[:12]}"
    return f"git {_sha(record.harness_git_sha)}, {BEFORE_VERSIONING}"


# ── What differs ──────────────────────────────────────────────────────────────────────────────────


class _Rows:
    def __init__(self) -> None:
        self.rows: list[Difference] = []

    def add(self, cause: str, what: str, a: Any, b: Any, *, code: bool = False) -> None:
        if a != b:
            self.rows.append(Difference(cause, what, _text(a), _text(b), code))


def _graded_pack(r: Results) -> str:
    where = "its snapshot" if r.graded_against == "snapshot" else "the current pack files"
    return f"{where} (sha256 {r.pack_sha256[:12]})"


def _rule_test(spec: CheckSpec | None) -> str:
    t = spec.rule_test if spec is not None else None
    if t is None:
        return "none"
    reviewed = "reviewed" if t.reviewed_by is not None else "not reviewed"
    return (
        f"{t.file}: missed {len(t.missed)} of {t.failures}, false alarms "
        f"{len(t.false_alarms)} of {t.passes}, {reviewed}"
    )


def _judge(spec: CheckSpec | None) -> str:
    j = spec.judge if spec is not None else None
    if j is None:
        return "none"
    counts = "counted" if j.in_force else f"not counted ({j.why_not})"
    served = ", ".join(j.served_models) or "no served model"
    calibrated = ""
    if (c := j.calibration) is not None:
        calibrated = (
            f", calibrated on {c.served_model}: missed {len(c.missed)} of {c.failures}, "
            f"{_many(len(c.false_alarms), 'false alarm')} on {c.passes}"
        )
    return (
        f"rubric sha256 {j.rubric_sha256[:12]}, {_many(j.verdicts, 'verdict')} ({served}), "
        f"{j.missing} missing, {counts}{calibrated}"
    )


def _checks(rows: _Rows, a: Sequence[CheckSpec], b: Sequence[CheckSpec]) -> set[str]:
    """The kit rows of the checks, by id; returns the ids of the checks that changed."""
    by_a, by_b = {c.id: c for c in a}, {c.id: c for c in b}
    changed: set[str] = set()
    for cid in sorted(by_a.keys() | by_b.keys()):
        ca, cb = by_a.get(cid), by_b.get(cid)
        if ca is None or cb is None:
            rows.add(
                KIT, f"check {cid}", "present" if ca else "absent", "present" if cb else "absent"
            )
            changed.add(cid)
            continue
        da = ca.model_dump(mode="json", exclude={"rule_test", "judge"})
        db = cb.model_dump(mode="json", exclude={"rule_test", "judge"})
        for field in sorted(k for k in da.keys() | db.keys() if da.get(k) != db.get(k)):
            rows.add(KIT, f"check {cid}: {field.replace('_', ' ')}", da.get(field), db.get(field))
            changed.add(cid)
        if _rule_test(ca) != _rule_test(cb):  # how the rule fared on its labelled examples
            rows.add(KIT, f"check {cid}: its labelled examples", _rule_test(ca), _rule_test(cb))
            changed.add(cid)
        if _judge(ca) != _judge(cb):  # the judge's rubric, verdicts and whether it counts
            rows.add(KIT, f"check {cid}: its judge", _judge(ca), _judge(cb))
            changed.add(cid)
    return changed


def _models(rows: _Rows, a: RunManifest, b: RunManifest) -> None:
    by_a, by_b = {m.role: m for m in a.models}, {m.role: m for m in b.models}
    for role in sorted(by_a.keys() | by_b.keys(), key=lambda r: (r != AGENT, r)):
        cause = AGENT if role == AGENT else KIT  # the simulator and a judge measure the agent
        ma, mb = by_a.get(role), by_b.get(role)
        for field, label in (
            ("requested", "model"),
            ("effort", "effort"),
            ("max_tokens", "max tokens"),
        ):
            va = getattr(ma, field) if ma is not None else None
            vb = getattr(mb, field) if mb is not None else None
            rows.add(cause, f"{role} {label}", va, vb)


def _file_cause(path: str) -> str:
    """A snapshot file's cause: the target's files are the agent; the hazards, the labelled
    examples and the judges' rubrics are the kit's measure; every other file (cases, data, pack
    code) is the cases."""
    parts = PurePosixPath(path).parts[1:]  # without the pack folder
    if parts[:1] == ("targets",):
        return AGENT
    if parts == ("hazards.yaml",) or parts[:1] in (("labelled",), ("judges",)):
        return KIT
    return CASES


def _set_change(
    a: Iterable[str], b: Iterable[str], noun: str, gone: str = "removed"
) -> tuple[str, str] | None:
    """Two sets of ids as `n <noun>s` on A and `m <noun>s: k added, j <gone>` on B."""
    sa, sb = set(a), set(b)
    added, removed = sorted(sb - sa), sorted(sa - sb)
    if not added and not removed:
        return None

    def count(n: int) -> str:
        return f"{n} {noun}{'' if n == 1 else 's'}"

    def some(ids: list[str], word: str) -> str:
        named = f" ({', '.join(ids)})" if 0 < len(ids) <= 5 else ""
        return f"{len(ids)} {word}{named}"

    return count(len(sa)), f"{count(len(sb))}: {some(added, 'added')}, {some(removed, gone)}"


def _trials(r: Results) -> set[str]:
    return {f"{g.case_id} run {g.n}" for g in r.trials}


def _run_fault(g: Grading, t: TrialGrade) -> str | None:
    """The fault an errored trial's transcript records; None when it records none or is unread."""
    entry = next(
        (
            e
            for e in g.execution.trials
            if (e.case_id, e.n, e.attempt) == (t.case_id, t.n, t.attempt)
        ),
        None,
    )
    if entry is None:
        return None
    try:
        return Trial.model_validate_json((g.run_dir / entry.file).read_bytes()).fault
    except (OSError, ValidationError):
        return None


SAMPLED = {"simulator", "test_data"}  # faults that void a trial as part of the sample


def _ungraded(g: Grading) -> dict[tuple[str, str], set[str]]:
    """The trials of a grading that count nowhere, by (cause, what): stopped by the budget, or
    errored or voided, by the fault. A provider's failure, or a fault no record names, changes
    the trials sampled (cases); a harness fault is the kit breaking (kit). A trial the simulator
    or the test data voided is part of the sample: not listed."""
    errored_in_run = {
        (e.case_id, e.n, e.attempt) for e in g.execution.trials if e.status == "error"
    }
    validity = {c.id for c in g.results.checks if c.kind == "validity"}
    found: dict[tuple[str, str], set[str]] = {}
    for t in g.results.trials:
        # the faults of the validity results that voided or errored the trial
        faults = {
            r.fault
            for r in t.results
            if r.check_id in validity and r.outcome in ("invalid", "error")
        }
        if t.status == "not_run":
            cause, what = CASES, "trials not run (stopped by the budget)"
        elif t.status == "error":
            if (t.case_id, t.n, t.attempt) in errored_in_run:
                fault, when = _run_fault(g, t), ""
            else:  # a check or the outcome parser broke at grading: the core's guards
                fault, when = ("provider" if faults == {"provider"} else "harness"), " at grading"
            cause = KIT if fault == "harness" else CASES
            what = f"trials errored{when} ({fault or 'fault not recorded'})"
        elif t.status == "invalid" and faults and not faults & SAMPLED:
            fault = "harness" if "harness" in faults else "provider"
            cause, what = (KIT if fault == "harness" else CASES), f"trials voided ({fault})"
        else:
            continue
        found.setdefault((cause, what), set()).add(f"{t.case_id} run {t.n}")
    return found


ENDED = {
    "running": "still running",
    "completed": "completed",
    "aborted_budget": "stopped by the budget",
    "aborted_error": "stopped by an error",
    "interrupted": "interrupted",
}


def _differences(a: Grading, b: Grading, same: bool) -> tuple[list[Difference], set[str]]:
    rows = _Rows()
    ma, mb, ra, rb = a.manifest, b.manifest, a.results, b.results
    if not same:
        for field in ("target_name", "target_kind"):
            rows.add(AGENT, field.replace("_", " "), getattr(ma, field), getattr(mb, field))
        rows.add(
            AGENT, "target and its prompt (sha256)", _sha(ma.target_sha256), _sha(mb.target_sha256)
        )
        rows.add(
            AGENT,
            "system prompt (sha256)",
            ma.system_prompt_sha256 and ma.system_prompt_sha256[:12],
            mb.system_prompt_sha256 and mb.system_prompt_sha256[:12],
        )
        rows.add(AGENT, "tools offered (sha256)", _sha(ma.tools_sha256), _sha(mb.tools_sha256))
        _models(rows, ma, mb)
        served_a, served_b = a.execution.served_models, b.execution.served_models
        for role in sorted(served_a.keys() | served_b.keys(), key=lambda r: (r != AGENT, r)):
            cause = AGENT if role == AGENT else KIT
            rows.add(cause, f"{role} model served", served_a.get(role, []), served_b.get(role, []))

    # the kit as graded: always
    rows.add(KIT, "harness version (grading)", ra.harness_version, rb.harness_version)
    rows.add(KIT, "harness fingerprint (grading)", _code(ra), _code(rb), code=True)
    if "current" in (ra.graded_against, rb.graded_against) and ra.pack_sha256 != rb.pack_sha256:
        rows.add(KIT, "pack graded against", _graded_pack(ra), _graded_pack(rb))
    changed = _checks(rows, ra.checks, rb.checks)

    if not same:
        rows.add(KIT, "harness version (run)", ma.harness_version, mb.harness_version)
        rows.add(KIT, "harness fingerprint (run)", _code(ma), _code(mb), code=True)
        if not (_pinned_by_code(ma) and _pinned_by_code(mb)):
            rows.rows.append(Difference(KIT, "harness code (run)", _pinned(ma), _pinned(mb)))
        rows.add(KIT, "python (run)", ma.python, mb.python)
        for name in sorted(ma.packages.keys() | mb.packages.keys()):
            rows.add(KIT, f"package {name} (run)", ma.packages.get(name), mb.packages.get(name))
        rows.add(
            KIT,
            "criteria declared (sha256)",
            _sha(ma.acceptance_sha256),
            _sha(mb.acceptance_sha256),
        )
        files_a, files_b = snapshot_files(a.run_dir), snapshot_files(b.run_dir)
        for path in sorted(files_a.keys() | files_b.keys()):
            sha_a, sha_b = files_a.get(path), files_b.get(path)
            if sha_a != sha_b:
                rows.add(
                    _file_cause(path),
                    f"pack file {path}",
                    "absent" if sha_a is None else f"sha256 {sha_a[:12]}",
                    "absent" if sha_b is None else f"sha256 {sha_b[:12]}",
                )
        if ids := _set_change(ma.case_ids, mb.case_ids, "case"):
            rows.add(CASES, "cases selected", *ids)
        for field in ("pack_name", "pack_version", "variant", "repeats", "max_turns"):
            rows.add(CASES, field.replace("_", " "), getattr(ma, field), getattr(mb, field))
        # a run that stopped early, or a grading of fewer trials, is not a second sample
        ended_a, ended_b = a.execution.status, b.execution.status
        rows.add(CASES, "run ended", ENDED.get(ended_a, ended_a), ENDED.get(ended_b, ended_b))
        if graded := _set_change(_trials(ra), _trials(rb), "trial", "missing"):
            rows.add(CASES, "trials graded", *graded)
        # a trial kept but in no denominator: not a second sample of the same trials
        ungraded_a, ungraded_b = _ungraded(a), _ungraded(b)
        for cause, what in sorted(ungraded_a.keys() | ungraded_b.keys()):
            ids_a = ungraded_a.get((cause, what), set())
            if change := _set_change(ids_a, ungraded_b.get((cause, what), set()), "trial"):
                rows.add(cause, what, *change)
    order = {cause: i for i, cause in enumerate(CAUSES)}
    return sorted(rows.rows, key=lambda d: order[d.cause]), changed


def _pinned_by_code(m: RunManifest) -> bool:
    """The record names the run's kit code exactly: by its fingerprint, which covers uncommitted
    changes, or before versioning by a clean commit."""
    return m.kit_sha256 is not None or m.harness_git_dirty is False


def _pinned(m: RunManifest) -> str:
    if m.kit_sha256 is not None:
        return "its fingerprint"
    if m.harness_git_dirty is None:
        return "not pinned by a clean commit (unknown)"
    if m.harness_git_dirty:
        return "not pinned by a clean commit (uncommitted changes)"
    return "a clean commit"


# ── The risks ─────────────────────────────────────────────────────────────────────────────────────


def _titles(*gradings: Grading) -> dict[str, str]:
    """Hazard titles from the first snapshot that reads (data only, no pack code)."""
    for g in gradings:
        path = g.run_dir / SNAPSHOT / g.manifest.pack_name / "hazards.yaml"
        try:
            return {h.id: h.title for h in read_model(path, HazardFile).hazards}
        except PackError:
            continue
    return {}


def _facts(
    hid: str,
    a: Grading,
    b: Grading,
    va: HazardVerdict | None,
    vb: HazardVerdict | None,
    changed_checks: set[str],
    criteria: Criteria,
) -> tuple[str, ...]:
    facts: list[str] = []
    if va is None or vb is None:
        facts.append(f"graded in {'B' if va is None else 'A'} only")
    elif va.cases_tagged != vb.cases_tagged:
        facts.append(f"cases tagged {va.cases_tagged} → {vb.cases_tagged}")
    specs = [*a.results.checks, *b.results.checks]
    linked = sorted({s.id for s in specs if s.id in changed_checks and hid in s.hazards})
    if linked:
        facts.append(f"its changed checks: {', '.join(linked)}")
    validity = sorted({s.id for s in specs if s.id in changed_checks and s.kind == "validity"})
    if validity:
        facts.append(f"changed validity checks, which decide what counts: {', '.join(validity)}")
    ca, cb = criteria
    if ca is not None and cb is not None and hid in ca and hid in cb and ca[hid] != cb[hid]:
        facts.append(f"criterion {criterion(ca[hid])} → {criterion(cb[hid])}")
    return tuple(facts)


def _risks(a: Grading, b: Grading, changed_checks: set[str]) -> list[RiskRow]:
    by_a = {v.hazard_id: v for v in a.results.hazards}
    by_b = {v.hazard_id: v for v in b.results.hazards}
    titles = _titles(b, a)
    criteria: Criteria = (None, None)
    if a.results.graded_against == b.results.graded_against == "snapshot":
        # a regrade's criteria are those of the pack files of its day, which no file records
        criteria = (
            declared_acceptance(a.run_dir, a.manifest),
            declared_acceptance(b.run_dir, b.manifest),
        )
    rows = []
    for hid in sorted(by_a.keys() | by_b.keys()):
        va, vb = by_a.get(hid), by_b.get(hid)
        row = RiskRow(hid, titles.get(hid), va, vb, ())
        if row.changed:
            facts = _facts(hid, a, b, va, vb, changed_checks, criteria)
            row = RiskRow(hid, row.title, va, vb, facts)
        rows.append(row)
    return [r for r in rows if r.changed] + [r for r in rows if not r.changed]


# ── The paired test ───────────────────────────────────────────────────────────────────────────────

ALPHA = 0.05
# below 6, the exact two-sided p is at least 2 / 2**5 = 0.0625: it can never fall under ALPHA
MIN_DISCORDANT = 6
POWER = 0.8  # "could have seen": found 4 times in 5
COUNTED = ("passed", "failed")


@dataclass(frozen=True)
class Paired:
    """One risk's cases counted on both sides, and those failed on one side only; then the same
    per source, which the test weighs, as the verdicts count sources. The source figures are None
    when a paired case names no source on either side: the test then weighs cases, each counted
    as independent."""

    hazard_id: str
    in_both: int  # cases
    only_a: int  # cases failed in A, passed in B
    only_b: int  # cases passed in A, failed in B
    sources_in_both: int | None = None
    sources_only_a: int | None = None  # a source fails on a side when any of its paired cases does
    sources_only_b: int | None = None

    @property
    def unit(self) -> str:
        return "case" if self.sources_in_both is None else "source"

    @property
    def discordant(self) -> tuple[int, int]:
        """Failed only in A, failed only in B, in the unit the test weighs."""
        if self.sources_only_a is None or self.sources_only_b is None:
            return self.only_a, self.only_b
        return self.sources_only_a, self.sources_only_b

    @property
    def test(self) -> tuple[float, float] | None:
        """The exact two-sided McNemar p and its mid-p; None with too few discordant units."""
        only_a, only_b = self.discordant
        if only_a + only_b < MIN_DISCORDANT:
            return None
        return mcnemar_exact(only_a, only_b)

    @property
    def beyond_chance(self) -> bool:
        return (t := self.test) is not None and t[0] < ALPHA

    @property
    def counted(self) -> int:
        """Counted on both sides, in the unit the test weighs."""
        return self.in_both if self.sources_in_both is None else self.sources_in_both

    @property
    def detectable(self) -> int | None:
        """The smallest change in the risk's failure rate, in the unit the test weighs, in whole
        points rounded up, that the test finds 4 times in 5 when each source (or case) is as
        likely to move, all one way (`stats.detectable_change`); None below 6 of them."""
        change = detectable_change(self.counted, ALPHA, POWER)
        return None if change is None else ceil(round(change * 100, 9))


def _unseen(p: Paired) -> str:
    """What a risk's test could not have seen, beside "within chance"."""
    x = p.detectable
    if x is None:
        return f"too few {p.unit}s to see any change"
    return f"a change under {x} points can pass for chance"


def _sources(named: dict[str, tuple[str | None, str | None]]) -> dict[str, str] | None:
    """Each paired case's source, from the one each side names ({case: (in A, in B)}). Cases that
    share a source on either side share one here, so a source renamed between the two gradings is
    never split in two. None when a case names no source on either side."""
    parent: dict[str, str] = {}

    def root(source: str) -> str:
        while parent.get(source, source) != source:
            source = parent[source]
        return source

    picked: dict[str, str] = {}
    for case, (a, b) in named.items():
        if a is None:
            a, b = b, a
        if a is None:
            return None
        picked[case] = a
        if b is not None:
            parent[root(a)] = root(b)
    return {case: root(source) for case, source in picked.items()}


def _split(pairs: Iterable[tuple[str, str]]) -> tuple[int, int]:
    """Of (status in A, status in B) pairs: how many failed only in A, how many only in B."""
    pairs = list(pairs)
    return pairs.count(("failed", "passed")), pairs.count(("passed", "failed"))


def _paired(
    a: Sequence[CaseHazardStatus], b: Sequence[CaseHazardStatus], hazard_ids: Iterable[str]
) -> tuple[Paired, ...]:
    """Each risk's cases paired across the two gradings, from the case statuses each records, then
    its sources: a source fails on a side when any of its paired cases fails there, as a verdict
    counts it, so the variations of one line weigh once."""

    def rows(statuses: Sequence[CaseHazardStatus], hid: str) -> dict[str, CaseHazardStatus]:
        return {s.case_id: s for s in statuses if s.hazard_id == hid}

    paired = []
    for hid in hazard_ids:
        ra, rb = rows(a, hid), rows(b, hid)
        both = {
            c: (ra[c].status, rb[c].status)
            for c in sorted(ra.keys() & rb.keys())
            if ra[c].status in COUNTED and rb[c].status in COUNTED
        }
        only_a, only_b = _split(both.values())
        sources = _sources({c: (ra[c].source, rb[c].source) for c in both})
        if sources is None:  # cases weighed as independent: the report says p may be too low
            paired.append(Paired(hid, len(both), only_a, only_b))
            continue
        grouped: dict[str, list[tuple[CaseStatus, CaseStatus]]] = {}
        for c, statuses in both.items():
            grouped.setdefault(sources[c], []).append(statuses)
        by_source = [
            (source_status([sa for sa, _ in g]), source_status([sb for _, sb in g]))
            for g in grouped.values()
        ]
        paired.append(Paired(hid, len(both), only_a, only_b, len(grouped), *_split(by_source)))
    return tuple(paired)


def _p(value: float) -> str:
    """3 decimals; a 4th when 3 would round a p under ALPHA up to it."""
    if value < 0.001:
        return "< 0.001"
    shown = f"{value:.3f}"
    return f"{value:.4f}" if value < ALPHA <= float(shown) else shown


def _eq(value: float) -> str:
    shown = _p(value)
    return shown if shown.startswith("<") else f"= {shown}"


def _many(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _too_few(p: Paired) -> str:
    return f"too few discordant {p.unit}s"


def _paired_counts(p: Paired) -> tuple[str, str, str]:
    """Counted in both, failed only in A, failed only in B: in the unit the test weighs, the cases
    beside when it weighs sources, as `_counted` and `_failed` show a verdict."""
    if p.sources_in_both is None:
        return _many(p.in_both, "case"), str(p.only_a), str(p.only_b)
    return (
        f"{_many(p.sources_in_both, 'source')} ({_many(p.in_both, 'case')})",
        f"{p.sources_only_a} ({_many(p.only_a, 'case')})",
        f"{p.sources_only_b} ({_many(p.only_b, 'case')})",
    )


def _paired_line(p: Paired, same: bool) -> str:
    """One risk's paired test in a line; no p for the same conversations graded twice, which
    sample nothing."""
    both, only_a, only_b = _paired_counts(p)
    text = f"paired on {both}: {only_a} failed only in A, {only_b} only in B"
    if same:
        return text
    t = p.test
    tested = f"{text}, {_too_few(p)}" if t is None else f"{text}, p {_eq(t[0])}, mid-p {_eq(t[1])}"
    return tested if p.beyond_chance else f"{tested}; {_unseen(p)}"


def _chance(c: Comparison) -> str:
    """Whether the agent's change is within chance, risk by risk."""
    beyond = sorted(p.hazard_id for p in c.paired if p.beyond_chance)
    if beyond:
        return f"Beyond chance (paired test, p < {ALPHA}): {', '.join(beyond)}."
    within = f"The change is within chance: no risk's paired test gives p < {ALPHA}."
    units = sorted({p.unit for p in c.paired}, reverse=True) or ["case"]  # sources first
    most = max(c.paired, key=lambda p: p.counted, default=None)
    if most is None or most.detectable is None:
        return (
            f"{within} Too few {' or '.join(f'{u}s' for u in units)} on any risk to see a change."
        )
    # the most units paired, the smallest figure: a risk paired per case is no rival in sources
    most_of = (
        f"the risk with the most {most.unit}s"
        if len(units) == 1
        else f"paired on {_many(most.counted, most.unit)}, the most units of any risk"
    )
    text = (
        f"{within} That is not proof of no change: on {most.hazard_id}, {most_of}, a change under "
        f"{most.detectable} points can pass for chance"
    )
    others = any(p is not most and p.detectable is not None for p in c.paired)
    return f"{text}, and one at least as large on the others." if others else f"{text}."


# ── The comparison ────────────────────────────────────────────────────────────────────────────────


def compare(a: Grading, b: Grading) -> Comparison:
    """What differs between two gradings, read from their records. With the same conversations,
    only the kit can differ; with other conversations and nothing recorded different, the cause
    is chance."""
    conv_a, conv_b = _conversations(a.results), _conversations(b.results)
    same = bool(conv_a) and conv_a == conv_b
    differences, changed_checks = _differences(a, b, same)
    causes = tuple(c for c in CAUSES if any(d.cause == c for d in differences))
    if not same and not causes:
        causes = (CHANCE,)
    risks = tuple(_risks(a, b, changed_checks))
    return Comparison(
        a=a,
        b=b,
        same=same,
        shared=len(conv_a & conv_b),
        differences=tuple(differences),
        causes=causes,
        risks=risks,
        paired=_paired(
            a.results.case_hazards, b.results.case_hazards, (r.hazard_id for r in risks)
        ),
    )


def cause_sentence(c: Comparison) -> str:
    """The report's verdict on the cause, in one or two sentences."""
    if c.same:
        if KIT in c.causes:
            text = "The same conversations, graded twice: only the kit can have moved a verdict."
        else:
            text = "The same conversations, graded twice, and nothing recorded differs."
            if k := len(c.changed):
                text = (
                    f"{text[:-1]}, yet {k} risk{'s' if k > 1 else ''} changed: the kit's code "
                    "differs in a way no record names."
                )
    elif c.causes == (CHANCE,):
        text = (
            "Only the conversations differ: the same agent, kit and cases, sampled twice, so a "
            "change is chance."
        )
    elif len(c.causes) == 1:
        text = f"One cause differs: {c.causes[0]}."
        if c.causes == (AGENT,):  # the same cases, kit and checks: chance or the agent
            text = f"{text} {_chance(c)}"
    else:
        text = (
            f"{len(c.causes)} causes differ at once: {', '.join(c.causes)}. This comparison "
            "cannot tell which of them moved a verdict."
        )
    if c.code_only:
        text = f"{text} {CODE_ONLY}"
    return text


# ── The report ────────────────────────────────────────────────────────────────────────────────────


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    """A GFM table. Every cell is already escaped or built from validated ids."""
    lines = [f"| {' | '.join(header)} |", f"|{'---|' * len(header)}"]
    return [*lines, *(f"| {' | '.join(row)} |" for row in rows), ""]


def _time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def _side(label: str, g: Grading) -> str:
    r = g.results
    against = "its snapshot" if r.graded_against == "snapshot" else "the pack files of that day"
    return (
        f"- **{label}** run {inline(g.manifest.run_id)}, {inline(g.name)}, graded "
        f"{_time(r.graded_at)} against {against}, harness {inline(r.harness_version)} "
        f"({kit_code(r.kit_sha256, r.harness_git_sha)})"
    )


def _verdict(v: HazardVerdict | None) -> str:
    return "—" if v is None else v.verdict.replace("_", " ")


def _counted(v: HazardVerdict | None) -> str:
    """What a verdict counts, in its own unit, as its bound does: sources, the cases beside."""
    if v is None:
        return "—"
    if v.unit == "source":
        return f"{_many(v.sources_counted or 0, 'source')} ({_many(v.cases_counted, 'case')})"
    return _many(v.cases_counted, "case")


def _failed(v: HazardVerdict | None) -> str:
    """A verdict's failures, in the unit of `_counted`."""
    if v is None:
        return "—"
    if v.unit == "source":
        return f"{v.sources_failed} ({_many(v.cases_failed, 'case')})"
    return str(v.cases_failed)


def _rate(v: HazardVerdict | None) -> str:
    return "—" if v is None or v.upper_bound is None else f"{v.upper_bound:.1%}"


def _risk_table(rows: Sequence[RiskRow]) -> list[str]:
    header = ["Risk", "Verdict A", "Verdict B", "Counted A", "Counted B", "Failed A", "Failed B"]
    header += ["Worst rate A", "Worst rate B"]
    cells = []
    for r in rows:
        name = r.hazard_id if r.title is None else f"{r.hazard_id} {inline(r.title, TITLE_LIMIT)}"
        cells.append(
            [
                name,
                _verdict(r.a),
                _verdict(r.b),
                _counted(r.a),
                _counted(r.b),
                _failed(r.a),
                _failed(r.b),
                _rate(r.a),
                _rate(r.b),
            ]
        )
    return _table(header, cells)


def render(c: Comparison) -> str:
    """The comparison as Markdown. Every value read from a file is escaped (`inline`)."""
    graded_a, graded_b = len(c.a.results.trials), len(c.b.results.trials)
    lines = [
        "# Comparison of two gradings",
        "",
        _side("A", c.a),
        _side("B", c.b),
        f"- Conversations graded on both sides: {c.shared} (A grades {graded_a}, B {graded_b})",
        "",
        f"**Cause.** {cause_sentence(c)}",
        "",
        "## What differs",
        "",
    ]
    if c.differences:
        lines += _table(
            ["Cause", "What", "A", "B"],
            ([d.cause, inline(d.what), inline(d.a), inline(d.b)] for d in c.differences),
        )
    else:
        lines += ["Nothing recorded differs.", ""]
    changed = c.changed
    unchanged = [r for r in c.risks if not r.changed]
    lines += [f"## Risks that changed ({len(changed)} of {len(c.risks)})", ""]
    if changed:
        lines += _risk_table(changed)
        lines += [f"- {r.hazard_id}: {inline('; '.join(r.facts))}" for r in changed if r.facts]
        lines += [""] if any(r.facts for r in changed) else []
    else:
        lines += ["None.", ""]
    lines += ["## Risks that did not change", ""]
    lines += _risk_table(unchanged) if unchanged else ["None.", ""]
    lines += _paired_section(c)
    lines += [
        "> **What this comparison cannot show.** The code of the checks and tools is compared by "
        "the kit's fingerprint (its commit, before versioning) and by file hash only, not by what "
        "it does. A regrade's criteria are "
        "not recorded, so criteria are compared only between gradings against their snapshots. "
        "Two samples of one agent differ by chance. The paired test counts a source once, "
        "whatever its cases and their repeats, and weighs each risk alone: among many risks, one "
        "p below 0.05 can still be chance.",
    ]
    return "\n".join(lines).rstrip() + "\n"


def _paired_section(c: Comparison) -> list[str]:
    header = ["Risk", "Counted in both", "Failed only in A", "Failed only in B"]
    lines = ["## Paired test", ""]
    if c.same:
        lines += [
            "The same conversations on both sides: nothing was sampled twice, so no p-value. A "
            "source or a case failed on one side only moved with the kit.",
            "",
        ]
        return lines + _table(header, ([p.hazard_id, *_paired_counts(p)] for p in c.paired))
    lines += [
        "Per risk, the sources counted on both sides and those failed on one side only, their "
        "cases beside. A source fails on a side when any of its cases counted on both sides fails "
        "there, as a verdict counts it. When such a case names no source, the risk is paired per "
        "case and its p may be too low. The exact two-sided McNemar p asks whether the split "
        "could be chance; the mid-p beside it is less conservative. Below "
        f"{MIN_DISCORDANT} failed on one side only, p cannot fall under {ALPHA}: too few "
        "discordant sources, or cases. The last column is the smallest change in the risk's "
        "failure rate, in points of its sources (or cases, as it is paired), that the test finds "
        "4 times in 5 when each is as likely to move, all one way: a smaller one can pass for "
        "chance.",
        "",
    ]
    cells = []
    for p in c.paired:
        t = p.test
        tested = [_too_few(p), "—"] if t is None else [_p(t[0]), _p(t[1])]
        seen = "—" if p.detectable is None else f"{p.detectable} points"
        cells.append([p.hazard_id, *_paired_counts(p), *tested, seen])
    return lines + _table([*header, "p (exact)", "mid-p", "Seen 4 times in 5 from"], cells)


def summary(c: Comparison) -> list[str]:
    """What the command prints: the causes, then each changed risk's verdicts and paired test,
    and the paired test of any other risk with a case failed on one side only; the rest in a
    line."""
    causes = ", ".join(c.causes) or "nothing recorded differs"
    head = (
        f"compare {c.a.manifest.run_id} ({c.a.name}) with {c.b.manifest.run_id} ({c.b.name}): "
        f"{causes}"
    )
    lines, rest = [head], []
    for r, p in zip(c.risks, c.paired, strict=True):
        if r.changed:
            lines += [_moved(r), f"    {_paired_line(p, c.same)}"]
        elif p.only_a or p.only_b:  # the same verdict, yet cases moved: printed too
            lines += [
                f"  {r.hazard_id} {_verdict(r.b)}, unchanged",
                f"    {_paired_line(p, c.same)}",
            ]
        else:
            rest.append(r.hazard_id)
    if rest:
        lines.append(f"  {', '.join(rest)}: unchanged, no case failed on one side only")
    return lines


def _moved(r: RiskRow) -> str:
    counted = f"counted {_counted(r.a)} → {_counted(r.b)}"
    failed = f"failed {_failed(r.a)} → {_failed(r.b)}"
    return f"  {r.hazard_id} {_verdict(r.a)} → {_verdict(r.b)} ({counted}, {failed})"
