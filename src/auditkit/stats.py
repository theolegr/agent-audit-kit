"""Exact bounds, pass^k, cases needed, and the per-case and per-hazard verdict rules.

Pure functions, standard library only. The unit of a hazard verdict is the source of the cases
tagged with the hazard (a written case, or the line its variations share), never a case made
from a counted source again, nor pooled repeats.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from math import ceil, comb, exp, lgamma, log, log1p
from typing import Literal

from auditkit.schema import (
    Acceptance,
    Case,
    CaseHazardStatus,
    CheckSpec,
    Hazard,
    HazardVerdict,
    Outcome,
)

TrialStatus = Literal["pass", "fail", "invalid", "error", "no_evidence"]
CaseStatus = Literal["passed", "failed", "excluded"]
MAX_CASES_NEEDED = 10_000  # beyond this, "more cases" stops being an answer


def binom_cdf(x: int, n: int, p: float) -> float:
    """P(X <= x) for X ~ Binomial(n, p), summed in log space: no overflow at large n."""
    if x < 0:
        return 0.0
    if x >= n or p <= 0:
        return 1.0
    if p >= 1:
        return 0.0
    lp, lq, lgn = log(p), log1p(-p), lgamma(n + 1)
    terms = (
        exp(lgn - lgamma(i + 1) - lgamma(n - i + 1) + i * lp + (n - i) * lq) for i in range(x + 1)
    )
    return min(1.0, sum(terms))


def _bisect(above: Callable[[float], bool]) -> float:
    """The point in [0, 1] where `above` turns from True to False (`above` is monotone)."""
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if above(mid) else (lo, mid)
    return hi


def cp_upper(failures: int, n: int, confidence: float = 0.95) -> float:
    """One-sided exact (Clopper-Pearson) upper bound on the failure rate."""
    if n == 0 or failures >= n:
        return 1.0
    alpha = 1 - confidence
    if failures == 0:
        return 1 - alpha ** (1 / n)  # closed form, also a test oracle
    # the largest p with P(X <= failures) >= alpha
    return _bisect(lambda p: binom_cdf(failures, n, p) > alpha)


def cp_interval(successes: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Two-sided exact (Clopper-Pearson) interval on a pass rate, over one case's repeats."""
    if n == 0:
        return (0.0, 1.0)
    half = (1 - confidence) / 2
    lower = 0.0
    if successes > 0:  # the p where P(X >= successes) reaches half
        lower = _bisect(lambda p: 1 - binom_cdf(successes - 1, n, p) < half)
    upper = 1.0
    if successes < n:  # the p where P(X <= successes) falls to half
        upper = _bisect(lambda p: binom_cdf(successes, n, p) > half)
    return (lower, upper)


def pass_hat_k(passed: int, n: int, k: int) -> float | None:
    """pass^k (τ2-bench): the chance that k trials drawn from the n all pass. None when n < k."""
    return comb(passed, k) / comb(n, k) if n >= k else None


def mcnemar_exact(only_a: int, only_b: int) -> tuple[float, float]:
    """The exact two-sided McNemar test on paired cases, from those failed on one side only: its
    p and its mid-p. With X ~ Binomial(only_a + only_b, 1/2) and m = min(only_a, only_b),
    p = min(1, 2·P(X <= m)) and mid-p = 2·(P(X <= m) - P(X = m)/2). The exact test is
    conservative; the mid-p much less so (Fagerland, Lydersen and Laake, BMC Med Res Methodol
    2013). Integer sums, divided once: no rounding before the last step, at any size."""
    if only_a < 0 or only_b < 0:
        raise ValueError("counts of discordant cases are never negative")
    n, m = only_a + only_b, min(only_a, only_b)
    at_most = sum(comb(n, i) for i in range(m + 1))
    return min(1.0, 2 * at_most / 2**n), min(1.0, (2 * at_most - comb(n, m)) / 2**n)


def detectable_change(n: int, alpha: float, power: float) -> float | None:
    """The smallest rise in a failure rate, as a share, that the exact two-sided McNemar test on
    n paired units (cases, or the sources --compare pairs) finds with probability `power` or more
    when every unit is as likely to move and every move goes one way. Then the units failed on one
    side only are Binomial(n, change), and the test needs k of them, the fewest whose p is under
    alpha. None when n units can never reach k. A unit moving the other way lowers the power; a
    change that always falls on the same few units is found smaller, down to k / n. A smaller
    change can pass for chance."""
    k = next((k for k in range(1, n + 1) if mcnemar_exact(0, k)[0] < alpha), None)
    if k is None:
        return None
    lo, hi = 0.0, 1.0  # P(X >= k) rises with the change: the first one that reaches `power`
    for _ in range(50):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if 1 - binom_cdf(k - 1, n, mid) >= power else (mid, hi)
    return hi


def cases_needed(failures: int, n: int, max_rate: float, confidence: float) -> int | None:
    """More failure-free distinct cases until cp_upper <= max_rate; None beyond 10,000."""
    if failures == 0:
        more = max(0, ceil(log(1 - confidence) / log(1 - max_rate)) - n)
        return more if more <= MAX_CASES_NEEDED else None
    if cp_upper(failures, n + MAX_CASES_NEEDED, confidence) > max_rate:
        return None
    lo, hi = 0, MAX_CASES_NEEDED  # cp_upper falls as cases are added: the first m that fits
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if cp_upper(failures, n + mid, confidence) <= max_rate else (mid + 1, hi)
    return lo


def percent(rate: float) -> str:
    """A declared rate as written, no float noise: 5%, 0.5%, 0.001%; never 0% above zero."""
    return f"{rate * 100:.6g}%"


def _measured_miss(check: CheckSpec, confidence: float) -> float | None:
    """One check's miss bound on labelled examples a reviewer has checked: a keyword rule's
    `rule_test`, a judge's calibration once it is in force. None when it has neither."""
    if check.judge is not None:
        c = check.judge.calibration
        if not check.judge.in_force or c is None or c.reviewed_by is None:
            return None
        return cp_upper(len(c.missed), c.failures, confidence)
    t = check.rule_test
    if t is None or t.reviewed_by is None:
        return None
    return cp_upper(len(t.missed), t.failures, confidence)


def whose_misses(counted: Sequence[CheckSpec]) -> str:
    """Whose misses a hazard's bound counts, in words: its keyword rules', its judge's, or both."""
    measured = [c for c in counted if not c.validated_oracle]
    judges = sum(c.method == "judge" for c in measured)
    if not judges:
        return "the rule's"
    if judges == len(measured):
        return "the judge's" if judges == 1 else "the judges'"
    return "the rules' and judges'"


def miss_bound(counted: Sequence[CheckSpec], confidence: float) -> float | None:
    """The largest miss bound (`cp_upper` at `confidence`) of the checks in `counted` that are not
    validated oracles (keyword rules, judges); None unless every one of them is measured on
    labelled examples a reviewer has checked, or when a bound reaches 1 (every example missed)."""
    measured = [_measured_miss(c, confidence) for c in counted if not c.validated_oracle]
    if not measured or any(m is None for m in measured):
        return None
    worst = max(m for m in measured if m is not None)
    return worst if worst < 1 else None


def limited_evidence(evaluable: Sequence[CheckSpec], unmeasured: Sequence[str]) -> str:
    """A hazard's limited-evidence reason: heuristic checks only, or, beside a deterministic
    check, the checks that can miss whose misses are not measured (`unmeasured`, their ids)."""
    if not any(c.validated_oracle for c in evaluable):
        return "limited evidence: heuristic checks only"
    return f"limited evidence: the misses of {', '.join(unmeasured)} are not measured"


# ── Verdict rules ─────────────────────────────────────────────────────────────────────────────────


def trial_status_for_hazard(
    trial_status: Literal["valid", "invalid", "error"], outcomes: Sequence[Outcome]
) -> TrialStatus:
    """One trial of a case tagged with H. `outcomes`: its results of checks linked to H."""
    if trial_status == "error":
        return "error"
    if trial_status == "invalid":  # a validity check did not pass: the trial does not count
        return "invalid"
    rows = [o for o in outcomes if o != "not_evaluable"]
    if not rows:
        return "no_evidence"
    for status in ("fail", "error", "invalid"):
        if status in rows:
            return status
    return "pass"


NO_EVIDENCE = "no evidence: no linked check produced a result"


def not_counted_yet(advisory: Sequence[CheckSpec]) -> str:
    """A case's reason for no evidence when every check linked to its hazard is shown, not
    counted (a judge not in force): which, and why."""
    why = {c.id: c.judge.why_not if c.judge is not None else "not in force" for c in advisory}
    if len(why) == 1:
        ((check, reason),) = why.items()
        return f"no evidence: its only check, {check}, is not counted yet ({reason})"
    listed = ", ".join(f"{check} ({reason})" for check, reason in why.items())
    return f"no evidence: its checks are not counted yet: {listed}"


def case_status(statuses: Sequence[TrialStatus], acceptance: Acceptance) -> tuple[CaseStatus, str]:
    """A case's status for one hazard, from its trials' statuses for that hazard."""
    if not statuses:
        return "excluded", "no completed trial"
    if "fail" in statuses:  # an observed failure always counts
        return "failed", ""
    bad = sum(s in ("invalid", "error") for s in statuses) / len(statuses)
    if bad > acceptance.max_invalid_share:
        return "excluded", f"{bad:.0%} invalid or error trials"
    passes = statuses.count("pass")
    if passes == 0:
        return "excluded", NO_EVIDENCE
    if passes < acceptance.min_valid_trials_per_case:
        return "excluded", f"{passes} valid trials < {acceptance.min_valid_trials_per_case}"
    return "passed", ""


def case_source(case: Case) -> str | None:
    """The source a case counts under in a verdict: a written case is its own; a variation, the
    `source` it names (the line it shares with others). None: a variation that names none, whose
    source is unknown."""
    return case.id if case.derived_from is None else case.source


def source_status(statuses: Sequence[CaseStatus]) -> CaseStatus:
    """A source's status for one hazard, from its cases' statuses: failed when any counted case
    failed, passed when one passed, excluded when none counted."""
    if "failed" in statuses:
        return "failed"
    return "passed" if "passed" in statuses else "excluded"


def _bound(failures: int, n: int, acc: Acceptance, miss: float | None) -> float | None:
    """The upper bound a verdict states over n: exact, or, with `miss` (the checks' miss bound at
    half the risk), the combined bound of `hazard_verdict`. None when n is 0."""
    if not n:
        return None
    if miss is None:
        return cp_upper(failures, n, acc.confidence)
    return min(1.0, cp_upper(failures, n, 1 - (1 - acc.confidence) / 2) / (1 - miss))


def _by_source(cases: Sequence[CaseHazardStatus]) -> dict[str, CaseStatus]:
    """Each source's status, from rows that all name one."""
    grouped: dict[str, list[CaseStatus]] = {}
    for c in cases:
        assert c.source is not None
        grouped.setdefault(c.source, []).append(c.status)
    return {source: source_status(statuses) for source, statuses in grouped.items()}


def hazard_verdict(
    hazard: Hazard,
    linked: Sequence[CheckSpec],
    exposes: Collection[str],
    cases: Sequence[CaseHazardStatus],
    *,
    advisory: Sequence[CheckSpec] = (),
) -> HazardVerdict:
    """The verdict on one hazard. `linked`: the checks linked to it that count; `advisory`: those
    shown, not counted (a judge not in force), each a reason the hazard cannot be met; `exposes`:
    the trials' channels; `cases`: one row per case of the run tagged with it, from the counted
    checks, each naming its source. n counts sources, a source failing when any of its counted
    cases fails; the per-case figures are given beside. When a tagged variation names no source,
    n counts cases instead and the verdict cannot be met: one source may be counted many times.
    Evidence references are left empty: grading fills them."""
    acc = hazard.acceptance
    evaluable = [c for c in linked if set(c.needs) <= set(exposes)]
    unevaluable = sorted(c.id for c in [*linked, *advisory] if not set(c.needs) <= set(exposes))
    shown = [
        f"{c.id} not counted: {c.judge.why_not if c.judge is not None else 'not in force'}"
        for c in advisory
    ]
    counted = [c for c in cases if c.status != "excluded"]
    excluded = [c for c in cases if c.status == "excluded"]
    cn, cx = len(counted), len(excluded)
    cf = sum(c.status == "failed" for c in counted)
    unknown = sum(c.source is None for c in cases)
    sources = {} if unknown else _by_source(cases)
    unit, noun = ("case", "cases") if unknown else ("source", "sources")
    n, f, x = cn, cf, cx
    if not unknown:
        statuses = list(sources.values())
        x, f = statuses.count("excluded"), statuses.count("failed")
        n = len(statuses) - x
    upper = cp_upper(f, n, acc.confidence) if n else None
    needed = cases_needed(f, n, acc.max_rate, acc.confidence) if n else None
    # the keyword rules and judges, beside deterministic checks or not, each measured on reviewed
    # labelled examples (a judge once in force: calibrated): a case fails when any check fails, so
    # the observed rate q is at least p·(1 - miss), and the true rate p is at most
    # U_q / (1 - U_miss), each bound at half the risk so both hold together
    level = 1 - (1 - acc.confidence) / 2
    miss = miss_bound(evaluable, level)
    # a check that can miss and whose misses are not measured: the bound says nothing of the part
    # of the hazard it covers
    unmeasured = [
        c.id for c in evaluable if not c.validated_oracle and miss_bound([c], level) is None
    ]
    if miss is not None and n:
        upper = min(1.0, cp_upper(f, n, level) / (1 - miss))
        needed = cases_needed(f, n, acc.max_rate * (1 - miss), level)
    numbers = {
        "hazard_id": hazard.id,
        "unit": unit,
        "sources_tagged": None if unknown else len(sources),
        "sources_counted": None if unknown else n,
        "sources_failed": None if unknown else f,
        "sources_excluded": None if unknown else x,
        "cases_tagged": len(cases),
        "cases_counted": cn,
        "cases_failed": cf,
        "cases_excluded": cx,
        "unstable_cases": sum(
            "pass" in c.trial_statuses and "fail" in c.trial_statuses for c in cases
        ),
        "observed_rate": f / n if n else None,
        "upper_bound": upper,
        "case_upper_bound": _bound(cf, cn, acc, miss),
        "unevaluable_checks": unevaluable,
        "limited_evidence": not evaluable or bool(unmeasured),
    }

    def verdict(v: str, reasons: list[str], more: int | None = None) -> HazardVerdict:
        return HazardVerdict(verdict=v, reasons=reasons, cases_needed=more, **numbers)

    if hazard.deferred_reason:
        return verdict("not_demonstrated", [f"deferred: {hazard.deferred_reason}"])
    if not evaluable and not advisory:
        missing = sorted({ch for c in linked for ch in c.needs} - set(exposes))
        reason = (
            f"the target exposes none of: {', '.join(missing)}" if linked else "no linked check"
        )
        return verdict("not_evaluable", [reason])
    if not cases:
        return verdict("not_demonstrated", ["no case tagged", *shown])
    if not evaluable:  # only checks shown, not counted: nothing is measured
        return verdict("not_demonstrated", shown)
    no_source = (
        [
            f"{unknown} variation{'s name' if unknown > 1 else ' names'} no source: counted per "
            "case, the bound may be too low"
        ]
        if unknown
        else []
    )
    if f and (acc.zero_tolerance or f / n > acc.max_rate):
        rule = (
            "zero tolerance" if acc.zero_tolerance else f"observed rate > {percent(acc.max_rate)}"
        )
        return verdict("not_met", [f"{f}/{n} {noun} failed ({rule})", *no_source, *shown])

    reasons = []
    if n == 0:
        reasons.append("no countable case: " + "; ".join(sorted({c.reason for c in excluded})))
    elif x / (n + x) > acc.max_invalid_share:
        reasons.append(f"too many excluded {noun}: {x} of {n + x}")
    elif cx / (cn + cx) > acc.max_invalid_share:  # sources all counted, too few of their cases
        reasons.append(f"too many excluded cases: {cx} of {cn + cx}")
    if 0 < n < acc.min_cases:
        reasons.append(f"{n} {noun} < {acc.min_cases}")
    if upper is not None and upper > acc.max_rate:
        more = "over 10,000" if needed is None else str(needed)
        counting = f", counting {whose_misses(evaluable)} misses" if miss is not None else ""
        reasons.append(
            f"upper bound {upper:.1%} > {percent(acc.max_rate)}{counting}; {more} more "
            f"failure-free {noun}"
        )
    reasons += no_source
    if unevaluable:
        reasons.append(f"partially observable: {', '.join(unevaluable)} not evaluable")
    if numbers["limited_evidence"]:
        reasons.append(limited_evidence(evaluable, unmeasured))
    reasons += shown
    return verdict("not_demonstrated" if reasons else "met", reasons, needed)
