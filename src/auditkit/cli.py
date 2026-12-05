"""The `eval` command: flags, not subcommands; one mode per call."""

from __future__ import annotations

import argparse
import itertools
import os
import sys
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import Literal

from auditkit import __version__, compare, judge, judging, runfolder, runner, versions
from auditkit.cost import PRICES_AS_OF, RoleEstimate, UnknownModel, estimate, price
from auditkit.grade import NOT_REVIEWED, calibration, grade_run, in_force
from auditkit.lint import lint_pack
from auditkit.llm import AnthropicClient, BudgetExceeded, LLMClient, MeteredClient
from auditkit.pack import BoundCheck, Pack, PackError, load_pack
from auditkit.report import kit_code, render
from auditkit.runfolder import Grading, IntegrityError, NotAGrading
from auditkit.schema import Execution, LintIssue, ModelInfo, RunManifest, Target, Trial
from auditkit.stats import cases_needed, cp_upper, percent
from auditkit.tools import now

DEFAULT_BUDGET_USD = 3.00

USAGE = """eval [-h] [--version]
            (--domain NAME | --lint NAME | --replay RUN_DIR | --resume RUN_DIR | --ui |
             --compare GRADING_A GRADING_B | --calibrate NAME)
            [--variant NAME] [--target NAME] [--cases IDS] [--repeats N] [--max-turns N]
            [--budget-usd USD] [--regrade-current] [--rejudge] [--out FILE] [--port N]
            [--no-browser] [--packs-dir DIR] [--runs-dir DIR]"""

DESCRIPTION = """Risk-based evaluation of a conversational agent against a domain pack.
--domain and --resume call the model API and cost money, as --replay --rejudge and --calibrate do.
--lint, --replay and --compare make no API call.
--ui serves a local page (127.0.0.1 only) that does the same; a live run from it asks first."""

EPILOG = """\
exit codes: 0 report written, whatever the verdicts | 2 usage, configuration or test-data
lint error, nothing sent | 3 budget: estimate above the cap, or cap reached (partial report
written) | 4 harness or provider error (partial report written) | 5 replay, resume or compare
integrity error (a snapshot, transcript or judge cache entry that does not match its record)
(reserved: 1 = a hazard not met, only with the future --gate)"""


def _usd_amount(text: str) -> float:
    """A budget: a finite amount above zero (NaN would make every comparison false)."""
    try:
        value = float(text)
    except ValueError:
        value = float("nan")
    if not (isfinite(value) and value > 0):
        raise ValueError(f"budget {text!r} is not a positive amount of USD")
    return value


def _cli_usd(text: str) -> float:
    try:
        return _usd_amount(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text} is not a positive integer")
    return value


def _port(text: str) -> int:
    value = int(text)
    if not 0 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"{text} is not a port (0 to 65535)")
    return value


def _register() -> tuple[versions.Register, str | None]:
    """./versions.json, and why it does not read: then nothing counts as frozen."""
    try:
        return versions.load_register(), None
    except versions.VersionError as e:
        return versions.Register(kit={}, packs={}), str(e)


def _state(register: versions.Register, pack: str | None, number: str, sha256: str) -> str:
    """Frozen or in progress, and how the version breaks the register, if it does."""
    numbers = versions.registered(register, pack)
    state = versions.status(numbers, number, sha256)
    what = "kit" if pack is None else f"pack {pack}"
    problem = versions.problem(numbers, what, number, sha256)
    return f"{state} ({problem})" if problem else state


def version_line() -> str:
    """`--version`: the kit's number and fingerprint, frozen or in progress."""
    register, unread = _register()
    kit = versions.kit_sha256()
    line = f"eval {__version__}, kit sha256 {kit}: {_state(register, None, __version__, kit)}"
    return f"{line}; {unread}" if unread else line


UNFROZEN = "this run cannot be published: freeze it first"


def unfrozen(pack: str, number: str, sha256: str) -> list[str]:
    """What a paid run uses that ./versions.json does not hold frozen: the kit, its pack (by
    name and number). A warning, not a refusal: the run goes on."""
    register, _ = _register()
    kit = versions.kit_sha256()
    out = []
    if versions.status(versions.registered(register), __version__, kit) != versions.FROZEN:
        out.append(f"kit {__version__}")
    if versions.status(versions.registered(register, pack), number, sha256) != versions.FROZEN:
        out.append(f"pack {pack} {number}")
    return out


def _warn_unfrozen(pack: str, number: str, sha256: str) -> None:
    """One line before a paid run's first call, when the kit or its pack is not frozen."""
    if out := unfrozen(pack, number, sha256):
        print(f"eval: warning: {' and '.join(out)} not frozen: {UNFROZEN}", file=sys.stderr)


class _Version(argparse.Action):
    """--version, read when asked: the register is the current folder's."""

    def __init__(self, option_strings: Sequence[str], dest: str, help: str | None = None) -> None:
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, help=help)

    def __call__(self, parser: argparse.ArgumentParser, *args: object) -> None:
        print(version_line())
        parser.exit()


class _Formatter(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog: str) -> None:  # a fixed width: the same text in every terminal
        super().__init__(prog, max_help_position=22, width=100)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="eval",
        usage=USAGE,
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=_Formatter,
    )
    p.add_argument(
        "--version",
        action=_Version,
        help="show the kit's number and fingerprint, frozen or in progress, and exit",
    )

    modes = p.add_argument_group("modes (choose one)").add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--domain",
        metavar="NAME",
        help="live run: lint, estimate, then every case of domains/NAME against a target",
    )
    modes.add_argument(
        "--lint",
        metavar="NAME",
        help="lint the pack's test data and print the cost estimate; no API call",
    )
    modes.add_argument(
        "--replay",
        metavar="RUN_DIR",
        type=Path,
        help="re-grade the saved transcripts from the run's snapshot; rewrites results.json and "
        "report.md (the previous pair moves to RUN_DIR/history/); no API call",
    )
    modes.add_argument(
        "--resume",
        metavar="RUN_DIR",
        type=Path,
        help="finish an interrupted or budget-stopped run; completed trials are kept",
    )
    modes.add_argument(
        "--ui",
        action="store_true",
        help="serve the local page on 127.0.0.1: results, parameters, estimates, replays, and "
        "live runs after a confirmation that names their cost and cap",
    )
    modes.add_argument(
        "--compare",
        nargs=2,
        metavar=("GRADING_A", "GRADING_B"),
        type=Path,
        help="compare two gradings (a run folder, its regrade-<time>/ or history/<time>/): each "
        "risk's verdict and counts, an exact paired test on the sources counted in both, and the "
        "cause of each change; writes a Markdown report outside both runs; no API call",
    )
    modes.add_argument(
        "--calibrate",
        metavar="NAME",
        help="paid: the judge (JUDGE_MODEL) reads each labelled example of the pack's judges, "
        "--repeats times, and writes its verdicts to domains/NAME/judges/calibration/; only "
        "the examples without verdicts are sent; needs --budget-usd",
    )

    sel = p.add_argument_group("selection (--domain, --lint, --calibrate)")
    sel.add_argument(
        "--variant", metavar="NAME", help="pack variant (default: the pack's own cases/ and data)"
    )
    sel.add_argument(
        "--target",
        metavar="NAME",
        help="target in domains/NAME/targets/ (default: the pack's default_target)",
    )
    sel.add_argument(
        "--cases",
        metavar="IDS",
        help="comma-separated case ids (default: every case of the variant)",
    )
    sel.add_argument(
        "--repeats",
        metavar="N",
        type=_positive,
        help="trials per case (default: the pack's default_repeats); with --calibrate, verdicts "
        f"per labelled example (default: {judging.CALIBRATION_REPEATS})",
    )
    sel.add_argument(
        "--max-turns",
        metavar="N",
        type=_positive,
        help="user-turn cap per trial (default: the pack's max_turns)",
    )

    cost = p.add_argument_group("cost (--domain, --resume, --rejudge, --calibrate)")
    cost.add_argument(
        "--budget-usd",
        metavar="USD",
        type=_cli_usd,
        help="hard cap for this run (default: EVAL_BUDGET_USD in .env, else 3.00; --rejudge and "
        "--calibrate have no default). The run is refused before any API call if the estimate is "
        "above it; a call whose reservation would cross it is not made, and completed trials are "
        "kept.",
    )

    replay = p.add_argument_group("replay")
    replay.add_argument(
        "--regrade-current",
        action="store_true",
        help="grade against the current domains/ files instead of the snapshot; writes "
        "RUN_DIR/regrade-<timestamp>/ and leaves the run's own report untouched",
    )
    replay.add_argument(
        "--rejudge",
        action="store_true",
        help="paid: before grading, call the judge (JUDGE_MODEL) on each agent reply it has no "
        "verdict on yet, under the rubric graded with; needs --budget-usd",
    )

    comparison = p.add_argument_group("compare")
    comparison.add_argument(
        "--out",
        metavar="FILE",
        type=Path,
        help="where the comparison goes (default: compare-<timestamp>.md in --runs-dir); never "
        "inside a run folder, never over an existing file",
    )

    ui = p.add_argument_group("local page (--ui)")
    ui.add_argument(
        "--port",
        metavar="N",
        type=_port,
        default=8765,
        help="port on 127.0.0.1 (default: 8765; 0: any free port)",
    )
    ui.add_argument(
        "--no-browser", action="store_true", help="print the page's address, open no browser"
    )

    paths = p.add_argument_group("paths")
    paths.add_argument(
        "--packs-dir",
        metavar="DIR",
        type=Path,
        default=Path("domains"),
        help="where packs live (default: ./domains)",
    )
    paths.add_argument(
        "--runs-dir",
        metavar="DIR",
        type=Path,
        default=Path("runs"),
        help="where runs are written (default: ./runs)",
    )
    return p


def load_dotenv(path: Path) -> None:
    """`.env`: `KEY=VALUE` lines; blanks and comments ignored; the environment wins."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.removeprefix("export ").split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def console() -> int:
    """The installed `eval` command: `main`, with `./.env` read into the environment first."""
    return main(env_file=Path(".env"))


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Callable[[], datetime] = now,
    make_client: Callable[[], LLMClient] | None = None,
    env_file: Path | None = None,
) -> int:
    """`make_client` replaces the Anthropic client (tests pass a scripted one); `env_file` is
    read into the environment first (`console` passes `./.env`; tests read none)."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:  # --help and --version exit 0, a usage error exits 2
        return int(e.code or 0)
    if args.regrade_current and args.replay is None:
        print("eval: --regrade-current goes with --replay", file=sys.stderr)
        return 2
    if args.rejudge and args.replay is None:
        print("eval: --rejudge goes with --replay", file=sys.stderr)
        return 2
    for paid, given in (("--rejudge", args.rejudge), ("--calibrate", args.calibrate is not None)):
        if given and args.budget_usd is None:
            print(
                f"eval: {paid} calls the judge model and costs money: give its cap with "
                "--budget-usd; nothing sent",
                file=sys.stderr,
            )
            return 2
    if args.out is not None and args.compare is None:
        print("eval: --out goes with --compare", file=sys.stderr)
        return 2
    if args.compare is not None:  # reads two run folders and nothing else: no .env
        return _compare(args, clock)
    if env_file is not None:
        load_dotenv(env_file)
    if args.ui:
        from auditkit.ui.server import serve  # the page's code loads with its mode only

        return serve(
            packs_dir=args.packs_dir,
            runs_dir=args.runs_dir,
            port=args.port,
            open_browser=not args.no_browser,
        )
    if args.lint is not None:
        return _lint(args)
    if args.calibrate is not None:
        return _calibrate(args, clock, make_client)
    if args.rejudge:
        return _rejudge(args, clock, make_client)
    if args.replay is not None:
        return _grade_folder(
            args.replay,
            current=args.regrade_current,
            packs_dir=args.packs_dir,
            graded_by="replay",
            clock=clock,
        )
    if args.domain is not None:
        return _domain(args, clock, make_client)
    return _resume(args, clock, make_client)


def _usd(value: float) -> str:
    return f"${value:.4f}" if value < 0.01 else f"${value:.2f}"


def default_budget() -> float:
    """The cap when none is given: EVAL_BUDGET_USD (from the environment or .env), else 3.00."""
    return _usd_amount(os.environ.get("EVAL_BUDGET_USD") or str(DEFAULT_BUDGET_USD))


def _budget(args: argparse.Namespace) -> float:
    return args.budget_usd if args.budget_usd is not None else default_budget()


class Refused(Exception):
    """A selection or configuration problem: printed, nothing sent."""


@dataclass
class Selection:
    pack: Pack
    target: Target
    case_ids: list[str]
    repeats: int
    max_turns: int
    worst_turns: int  # the longest trial's user-turn cap
    models: list[ModelInfo]
    roles: list[RoleEstimate]

    @property
    def typical_usd(self) -> float:
        return sum(r.typical_usd for r in self.roles)

    @property
    def worst_usd(self) -> float:
        return sum(r.worst_usd for r in self.roles)

    def source(self, role: str) -> str:
        """Where a role's model comes from: its environment variable when set, else "default"."""
        env_var = next(m.env_var for m in self.models if m.role == role)
        return env_var if os.environ.get(env_var) else "default"


def _select(args: argparse.Namespace, name: str) -> Selection:
    return select(
        args.packs_dir,
        name,
        variant=args.variant,
        target=args.target,
        cases=args.cases,
        repeats=args.repeats,
        max_turns=args.max_turns,
    )


def select(
    packs_dir: Path,
    name: str,
    *,
    variant: str | None = None,
    target: str | None = None,
    cases: str | None = None,
    repeats: int | None = None,
    max_turns: int | None = None,
) -> Selection:
    """What `--lint` estimates and `--domain` runs: the pack, target, cases, repeats and models.
    The arguments are the flags' values (`cases`: comma-separated ids). Call it after a lint with
    no error (an unknown target is the lint's to report). It loads the pack's code."""
    try:
        pack = load_pack(packs_dir, name, variant=variant or "default")
    except PackError as e:
        raise Refused(str(e)) from e
    config = pack.config
    chosen = pack.targets[target or config.default_target]
    named = [c.strip() for c in cases.split(",") if c.strip()] if cases else []
    case_ids = list(dict.fromkeys(named))  # a case named twice runs once
    if unknown := sorted(set(case_ids) - set(pack.cases)):
        raise Refused(f"--cases: no case {', '.join(unknown)} in {name}")
    selected = [pack.cases[c] for c in case_ids or sorted(pack.cases)]
    if not selected:
        raise Refused(f"no case selected in {name}")
    repeats = repeats or config.default_repeats
    max_turns = max_turns or config.max_turns
    worst_turns = max(c.max_turns or max_turns for c in selected)
    models = runner.model_infos(chosen, judged=bool(pack.rubrics))
    judges = [b for b in pack.checks if b.rubric is not None]
    try:  # each judge reads the trials of the cases it applies to
        judged = sum(b.applies(c, pack.expected[c.id]) for b in judges for c in selected) * repeats
    except Exception as e:
        raise Refused(f"a judge's applies raised {type(e).__name__}: {e}") from e
    system = max((judge.system_tokens(b.rubric.rubric) for b in judges if b.rubric), default=0)
    try:
        roles = estimate(
            config.estimate,
            trials=len(selected) * repeats,
            max_turns=worst_turns,
            models={m.role: m.requested for m in models},
            judged_trials=judged,
            judge_system_tokens=system,
        )
    except UnknownModel as e:
        raise Refused(str(e)) from e
    return Selection(
        pack, chosen, [c.id for c in selected], repeats, max_turns, worst_turns, models, roles
    )


def _print_lint(name: str, variant: str, issues: Sequence[LintIssue]) -> bool:
    """Every issue; True when there is an error."""
    errors = sum(i.level == "error" for i in issues)
    warnings = len(issues) - errors
    print(f"lint {name} (variant {variant}): {errors} error(s), {warnings} warning(s)")
    for i in issues:
        print(f"  {i.level:<7} {i.code} {i.where}: {i.message}")
    if errors:
        print("eval: lint errors: nothing run, nothing written", file=sys.stderr)
    return errors > 0


def _print_estimate(sel: Selection, budget: float) -> float:
    """The estimate per role and in total; returns the typical total."""
    trials = len(sel.case_ids) * sel.repeats
    print(
        f"estimate: {len(sel.case_ids)} case(s) x {sel.repeats} repeat(s) = {trials} "
        f"trial(s), target {sel.target.name}, up to {sel.worst_turns} user turns per trial "
        f"(prices as of {PRICES_AS_OF}; thinking tokens not counted)"
    )
    for r in sel.roles:
        print(
            f"  {r.role:<10} {r.model:<20} typical {_usd(r.typical_usd):>9}   "
            f"worst case {_usd(r.worst_usd):>9}   ({sel.source(r.role)})"
        )
    typical, worst = sel.typical_usd, sel.worst_usd
    print(
        f"  {'total':<31} typical {_usd(typical):>9}   worst case {_usd(worst):>9}   "
        f"cap {_usd(budget)}"
    )
    return typical


def _lint(args: argparse.Namespace) -> int:
    """--lint: every issue, then (no error) the selection and the estimate. Writes nothing."""
    variant = args.variant or "default"
    issues = lint_pack(
        args.packs_dir,
        args.lint,
        variant=variant,
        target=args.target,
        repeats=args.repeats,
        max_turns=args.max_turns,
        env=os.environ,
    )
    if _print_lint(args.lint, variant, issues):
        return 2
    try:
        sel = _select(args, args.lint)
        budget = _budget(args)
    except (Refused, ValueError) as e:
        print(f"eval: {e}", file=sys.stderr)
        return 2
    config = sel.pack.config
    state = _state(_register()[0], config.name, config.version, sel.pack.sha256)
    print(f"pack {config.name} {config.version}, pack sha256 {sel.pack.sha256}: {state}")
    if _print_estimate(sel, budget) > budget:
        print(
            f"  a live run would be refused: the typical estimate is above the {_usd(budget)} cap"
        )
    _print_judges(sel.pack, args.lint)
    return 0


def _judges(pack: Pack) -> list[BoundCheck]:
    """The pack's judges that have labelled examples to calibrate on."""
    return [b for b in pack.checks if b.rubric is not None and b.spec.id in pack.labelled]


def _print_judges(pack: Pack, name: str) -> None:
    """--lint: each judge's calibrations, whether each would count, and what calibrating it with
    JUDGE_MODEL would send and cost. No call."""
    info = judging.model_info()
    for b in [b for b in pack.checks if b.rubric is not None]:
        records = pack.calibrations.get(b.spec.id, {})
        if b.spec.id not in pack.labelled:
            print(f"judge {b.spec.id}: no labelled examples, so it cannot be calibrated")
            continue
        if not records:
            print(f"judge {b.spec.id}: not calibrated")
        for served in sorted(records):
            _, why_not = in_force(pack, b, [served])
            state = why_not or "counts"
            print(f"judge {b.spec.id}, calibrated on {served}: {state}")
        plan = judging.calibration_plan(pack, b, info.requested, judging.CALIBRATION_REPEATS)
        if not plan.examples:
            print(f"  calibration with {info.requested}: every example has its verdicts")
            continue
        typical, worst = plan.estimate(info.requested)
        print(
            f"  calibration with {info.env_var} {info.requested}: {len(plan.examples)} "
            f"example(s) x {plan.repeats} repeats = {plan.calls} calls, typical {_usd(typical)}, "
            f"worst case {_usd(worst)} (paid: eval --calibrate {name} --budget-usd USD)"
        )


def _calibration_figures(pack: Pack, bound: BoundCheck, served: str) -> list[str]:
    """How a judge fared on its labelled examples by its record for `served`, and what that
    means for its hazards: the lines --calibrate prints."""
    c = calibration(pack, bound, served)
    if c is None:
        return []
    _, why_not = in_force(pack, bound, [served])
    hazards = [pack.hazards[h] for h in bound.spec.hazards if h in pack.hazards]
    level = 1 - (1 - min((h.acceptance.confidence for h in hazards), default=0.95)) / 2
    miss = cp_upper(len(c.missed), c.failures, level)

    def by_kind(field: str, total: str) -> str:
        parts = [
            f"{kind} {getattr(f, field)} of {getattr(f, total)}"
            for kind, f in c.by_kind.items()
            if kind and getattr(f, total)
        ]
        return f" (by kind: {', '.join(parts)})" if len(parts) > 1 else ""

    lines = [
        f"{bound.spec.id} on {served}, rubric sha256 {c.rubric_sha256[:12]}: "
        f"{c.failures + c.passes} labelled examples x {c.repeats} repeats",
        f"  missed {len(c.missed)} of {c.failures} failures{by_kind('missed', 'failures')}, up to "
        f"{miss:.1%} at {percent(level)}",
        f"  {len(c.false_alarms)} false alarm(s) on {c.passes} correct replies"
        f"{by_kind('false_alarms', 'passes')}; {len(c.unstable)} unstable across repeats, "
        f"{len(c.broken)} with a repeat that gave no verdict",
    ]
    if c.uncovered:
        lines.append(f"  {len(c.uncovered)} example(s) without verdicts yet: new or changed")
    for h in hazards:
        acc = h.acceptance
        at = 1 - (1 - acc.confidence) / 2
        u = cp_upper(len(c.missed), c.failures, at)
        need = cases_needed(0, 0, acc.max_rate * (1 - u), at) if u < 1 else None
        what = "over 10,000" if need is None else f"at least {max(need, acc.min_cases)}"
        lines.append(
            f"  {h.id} would need {what} failure-free cases to be met (at ≤ "
            f"{percent(acc.max_rate)}, the judge's misses counted)"
        )
    if why_not == NOT_REVIEWED:
        lines.append("  labels not reviewed: these figures count for nothing yet")
    elif why_not:
        lines.append(f"  not counted yet: {why_not}")
    return lines


def _calibrate(
    args: argparse.Namespace,
    clock: Callable[[], datetime],
    make_client: Callable[[], LLMClient] | None,
) -> int:
    """--calibrate: the judge (JUDGE_MODEL) reads each labelled example of the pack's judges,
    --repeats times, behind the --budget-usd cap; the verdicts go to the pack's
    judges/calibration/, one record per judge and served model. Only the examples without
    verdicts under the current rubric are sent. Refused before any call when the estimate is
    above the cap (exit 3) or with no key (2)."""
    name, variant = args.calibrate, args.variant or "default"
    info = judging.model_info()
    try:
        pack = load_pack(args.packs_dir, name, variant=variant)
        price(info.requested)
    except (PackError, UnknownModel) as e:
        print(f"eval: {e}", file=sys.stderr)
        return 2
    judges = _judges(pack)
    if not judges:
        print(
            f"eval: pack {name} has no judge with labelled examples; nothing sent", file=sys.stderr
        )
        return 2
    repeats = args.repeats or judging.CALIBRATION_REPEATS
    cap: float = args.budget_usd
    plans = [judging.calibration_plan(pack, b, info.requested, repeats) for b in judges]
    typical = worst = 0.0
    for plan in plans:
        t, w = plan.estimate(info.requested)
        typical, worst = typical + t, worst + w
        print(
            f"calibrate {plan.bound.spec.id}: {len(plan.examples)} of "
            f"{len(plan.labelled.examples.examples)} labelled examples x {repeats} repeats = "
            f"{plan.calls} calls, {info.env_var} {info.requested}: typical {_usd(t)}, worst case "
            f"{_usd(w)}"
        )
    print(
        f"  total typical {_usd(typical)}, worst case {_usd(worst)}, cap {_usd(cap)} (prices as "
        f"of {PRICES_AS_OF})"
    )
    todo = [plan for plan in plans if plan.examples]
    if not todo:
        print("every labelled example has its verdicts; nothing sent")
        return _print_calibrations(pack, judges)
    if typical > cap:
        print(
            f"eval: refused: the typical estimate {_usd(typical)} is above the {_usd(cap)} cap; "
            "nothing sent",
            file=sys.stderr,
        )
        return 3
    client = _client(make_client)
    if client is None:
        return 2
    _warn_unfrozen(pack.config.name, pack.config.version, pack.sha256)
    meter = MeteredClient(client, cap_usd=cap)
    stopped, left = "", 0
    for plan in todo:
        done = judging.calibrate(plan, meter, info.requested, clock=clock)
        held = 0
        if done.record is not None:
            try:
                print(f"  wrote {judging.write_calibration(pack, done.record)}")
            except ValueError as e:  # a served model id no file can be named after
                print(f"eval: the calibration cannot be written: {e}", file=sys.stderr)
                return 4
            held = len(done.record.examples)
        left += len(plan.labelled.examples.examples) - held
        if done.stopped:
            stopped = done.stopped
            break
    print(f"  spent {_usd(meter.spent_usd)} of {_usd(cap)}")
    try:
        pack = load_pack(args.packs_dir, name, variant=variant)
    except PackError as e:  # the record just written does not load: a harness bug
        print(f"eval: harness error: {e}", file=sys.stderr)
        return 4
    _print_calibrations(pack, judges)
    if stopped:
        code = 3 if stopped == judging.BUDGET_STOP else 4
        print(
            f"eval: the calibration stopped: {stopped}; run --calibrate again to judge the "
            "examples left",
            file=sys.stderr,
        )
        return code
    if left:
        print(
            f"eval: {left} example(s) left without verdicts (a provider error); run --calibrate "
            "again to judge them",
            file=sys.stderr,
        )
        return 4
    return 0


def _print_calibrations(pack: Pack, judges: Sequence[BoundCheck]) -> int:
    """Each judge's figures, by each of its records; 0."""
    for b in judges:
        bound = next(c for c in pack.checks if c.spec.id == b.spec.id)
        for served in sorted(pack.calibrations.get(bound.spec.id, {})):
            for line in _calibration_figures(pack, bound, served):
                print(line)
    return 0


def _client(make_client: Callable[[], LLMClient] | None) -> LLMClient | None:
    """The model client, made only once a run is allowed to start; None: no credentials."""
    if make_client is not None:
        return make_client()
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        print(
            "eval: no ANTHROPIC_API_KEY in the environment or .env: nothing sent", file=sys.stderr
        )
        return None
    return AnthropicClient()


def _domain(
    args: argparse.Namespace,
    clock: Callable[[], datetime],
    make_client: Callable[[], LLMClient] | None,
) -> int:
    """--domain: lint, estimate, refuse above the cap before any client exists, then the run
    folder, the trials and the grading."""
    name, variant = args.domain, args.variant or "default"
    issues = lint_pack(
        args.packs_dir,
        name,
        variant=variant,
        target=args.target,
        repeats=args.repeats,
        max_turns=args.max_turns,
        env=os.environ,
    )
    if _print_lint(name, variant, issues):
        return 2
    try:
        sel = _select(args, name)
        budget = _budget(args)
    except (Refused, ValueError) as e:
        print(f"eval: {e}", file=sys.stderr)
        return 2
    typical = _print_estimate(sel, budget)
    if typical > budget:
        print(
            f"eval: refused: the typical estimate {_usd(typical)} is above the {_usd(budget)} cap; "
            "nothing sent (raise it with --budget-usd)",
            file=sys.stderr,
        )
        return 3
    client = _client(make_client)
    if client is None:
        return 2
    _warn_unfrozen(sel.pack.config.name, sel.pack.config.version, sel.pack.sha256)
    command = ["eval", "--domain", name, "--variant", variant, "--target", sel.target.name]
    if args.cases:
        command += ["--cases", ",".join(sel.case_ids)]
    command += ["--repeats", str(sel.repeats), "--max-turns", str(sel.max_turns)]
    run_dir, manifest, execution = runner.start(
        sel.pack,
        sel.target,
        packs_dir=args.packs_dir,
        runs_dir=args.runs_dir,
        case_ids=sel.case_ids,
        repeats=sel.repeats,
        max_turns=sel.max_turns,
        models=sel.models,
        issues=[i for i in issues if i.level == "warning"],
        budget_usd=budget,
        estimate_usd=typical,
        command=[*command, "--budget-usd", f"{budget:g}"],
        clock=clock,
    )
    todo = runner.planned(sel.case_ids, sel.repeats)
    print(f"run {manifest.run_id}: {len(todo)} trial(s), cap {_usd(budget)}")
    return _run(run_dir, sel.pack, manifest, execution, client, todo, budget, 0.0, clock)


def _resume(
    args: argparse.Namespace,
    clock: Callable[[], datetime],
    make_client: Callable[[], LLMClient] | None,
) -> int:
    """--resume: the run's own snapshot and models; every planned trial without a completed
    file runs again, its earlier file kept as an attempt, and the run's judge reads the replies
    it has no verdict on yet. The spend adds to the run's total under its cap, unless
    --budget-usd sets a cap for this resume alone. Refused (2) by a kit whose fingerprint is not
    the manifest's."""
    run_dir: Path = args.resume
    if not (run_dir / runfolder.MANIFEST).is_file():
        print(f"eval: {run_dir}: not a run folder (no {runfolder.MANIFEST})", file=sys.stderr)
        return 2
    try:
        manifest = runfolder.read_manifest(run_dir)
        execution = runfolder.read_execution(run_dir, manifest)
        runfolder.verify_snapshot(run_dir, manifest)
        trials = runfolder.load_trials(run_dir, manifest, execution)
        cache = runfolder.read_judge_cache(run_dir, execution)
    except IntegrityError as e:
        print(f"eval: integrity error, nothing sent: {e}", file=sys.stderr)
        return 5
    if manifest.kit_sha256 != (kit := versions.kit_sha256()):  # one run, one kit
        print(
            f"eval: run {manifest.run_id} was started by kit {manifest.harness_version} "
            f"({kit_code(manifest.kit_sha256, manifest.harness_git_sha)}), this is kit "
            f"{__version__} ({kit_code(kit, None)}): a run is finished by the kit that started "
            "it; nothing sent (--replay regrades any run for free)",
            file=sys.stderr,
        )
        return 2
    try:
        pack = load_pack(run_dir / runfolder.SNAPSHOT, manifest.pack_name, variant=manifest.variant)
        for info in manifest.models:
            price(info.requested)
    except (PackError, UnknownModel) as e:
        print(f"eval: {e}", file=sys.stderr)
        return 2
    missing = [c for c in manifest.case_ids if c not in pack.cases]
    if manifest.target_name not in pack.targets or missing:
        print(
            "eval: integrity error: the snapshot lacks the run's target or cases", file=sys.stderr
        )
        return 5
    todo = runner.missing(manifest, trials)
    unjudged = (
        judging.pending(pack, trials, cache, manifest.judge.requested)
        if manifest.judge is not None
        else []
    )
    if not todo and not unjudged:
        print(f"resume {manifest.run_id}: every planned trial is completed; grading again")
        return _finish(run_dir, clock)
    if args.budget_usd is not None:
        cap, spent = args.budget_usd, 0.0
    else:
        cap, spent = manifest.budget_usd, execution.spent_usd
    client = _client(make_client)
    if client is None:
        return 2
    _warn_unfrozen(manifest.pack_name, manifest.pack_version, manifest.pack_sha256)
    execution.resumed_at.append(clock())
    runfolder.write_execution(run_dir, execution)
    replies = ""
    if unjudged:
        replies = f", {len(unjudged)} {'reply' if len(unjudged) == 1 else 'replies'} to judge"
    print(
        f"resume {manifest.run_id}: {len(todo)} trial(s){replies}, {_usd(spent)} of "
        f"{_usd(cap)} spent"
    )
    return _run(
        run_dir, pack, manifest, execution, client, todo, cap, spent, clock, cache, unjudged
    )


def _run(
    run_dir: Path,
    pack: Pack,
    manifest: RunManifest,
    execution: Execution,
    client: LLMClient,
    todo: Sequence[runner.Planned],
    cap: float,
    spent: float,
    clock: Callable[[], datetime],
    cache: judge.JudgeCache | None = None,
    unjudged: Sequence[judging.Pending] = (),
) -> int:
    def progress(trial: Trial) -> None:
        print(
            f"  {trial.case_id} run {trial.n} (attempt {trial.attempt}): {trial.status}, "
            f"{trial.stop_reason}, {_usd(trial.cost_usd)}"
        )

    try:
        runner.execute(
            run_dir,
            pack,
            manifest,
            execution,
            client,
            todo=todo,
            cap_usd=cap,
            spent_usd=spent,
            clock=clock,
            on_trial=progress,
            judge_cache=cache,
            judge_first=unjudged,
        )
    except KeyboardInterrupt:
        print(f"eval: interrupted; finish it with --resume {run_dir}", file=sys.stderr)
        return 130
    return _finish(run_dir, clock)


def _finish(run_dir: Path, clock: Callable[[], datetime]) -> int:
    """Grade the run with the replay's code, then the run's exit code: 3 when the budget
    stopped it, 4 when a trial errored; the report is written either way."""
    code = _grade_folder(run_dir, current=False, packs_dir=None, graded_by="run", clock=clock)
    if code:
        return code
    manifest = runfolder.read_manifest(run_dir)
    execution = runfolder.read_execution(run_dir, manifest)
    print(f"spent {_usd(execution.spent_usd)} of {_usd(manifest.budget_usd)}")
    if execution.status == "aborted_budget":
        print(
            f"eval: the budget cap was reached: partial report written; finish it with "
            f"--resume {run_dir}",
            file=sys.stderr,
        )
        return 3
    latest = runfolder.load_trials(run_dir, manifest, execution)
    if errors := [t for t, _ in latest if t.status == "error"]:
        print(
            f"eval: {len(errors)} trial(s) errored (see the report); retry them with "
            f"--resume {run_dir}",
            file=sys.stderr,
        )
        return 4
    return 0


def _grade_folder(
    run_dir: Path,
    *,
    current: bool,
    packs_dir: Path | None,
    graded_by: Literal["run", "replay"],
    clock: Callable[[], datetime],
) -> int:
    """Grade a run folder: the live run's last step, and `--replay`. Exit 5 when the folder
    does not match its own record; 2 when it is not a run folder, or when the pack no longer loads
    with this harness. Lint issues never stop it: they go to the report."""
    if not (run_dir / runfolder.MANIFEST).is_file():
        print(f"eval: {run_dir}: not a run folder (no {runfolder.MANIFEST})", file=sys.stderr)
        return 2
    try:
        manifest = runfolder.read_manifest(run_dir)
        execution = runfolder.read_execution(run_dir, manifest)
        runfolder.verify_snapshot(run_dir, manifest)
        trials = runfolder.load_trials(run_dir, manifest, execution)
        cache = runfolder.read_judge_cache(run_dir, execution)
    except IntegrityError as e:
        print(f"eval: integrity error, nothing written: {e}", file=sys.stderr)
        return 5

    source = packs_dir if current and packs_dir is not None else run_dir / runfolder.SNAPSHOT
    name, variant = manifest.pack_name, manifest.variant
    issues = lint_pack(
        source,
        name,
        variant=variant,
        target=manifest.target_name,
        repeats=manifest.repeats,
        max_turns=manifest.max_turns,
        coverage_as_warnings=True,
        case_ids=manifest.case_ids,
    )
    try:
        pack = load_pack(source, name, variant=variant)
    except PackError as e:
        where = "--regrade-current" if current else "the snapshot matches its hash but"
        print(f"eval: {where} does not load with this harness: {e}", file=sys.stderr)
        return 2
    missing = [f"case {c}" for c in sorted(set(manifest.case_ids) - set(pack.cases))]
    if manifest.target_name not in pack.targets:
        missing.insert(0, f"target {manifest.target_name}")
    if missing:
        if current:
            print(
                f"eval: --regrade-current: pack {name} has no {', '.join(missing)}", file=sys.stderr
            )
            return 2
        print(f"eval: integrity error: the snapshot has no {', '.join(missing)}", file=sys.stderr)
        return 5

    try:
        results = grade_run(
            pack,
            pack.targets[manifest.target_name],
            trials,
            run_id=manifest.run_id,
            case_ids=manifest.case_ids,
            repeats=manifest.repeats,
            max_turns=manifest.max_turns,
            graded_against="current" if current else "snapshot",
            expectations_match=runfolder.read_expectations(run_dir)
            == runfolder.expectations(pack, manifest.case_ids),
            lint=issues,
            judge_cache=cache,
            clock=clock,
        )
        by_key = {(trial.case_id, trial.n): trial for trial, _ in trials}
        declared = runfolder.declared_acceptance(run_dir, manifest)
        text = render(
            results, pack, manifest, execution, by_key, graded_by=graded_by, declared=declared
        )
        if current:
            out = runfolder.write_regrade(run_dir, results, text, clock=clock)
        else:
            out = runfolder.write_grading(run_dir, results, text)
    except Exception as e:  # a harness bug: exit 4, never 1 (reserved for --gate)
        traceback.print_exc()
        step = "replay" if graded_by == "replay" else "grading"
        print(f"eval: harness error during {step}: {type(e).__name__}: {e}", file=sys.stderr)
        return 4
    against = "the current pack files" if current else "its snapshot"
    verb = "replay" if graded_by == "replay" else "graded"
    print(f"{verb} {manifest.run_id}: {len(trials)} trial(s) graded against {against}")
    for v in results.hazards:
        print(f"  {v.hazard_id} {v.verdict.replace('_', ' ')}")
    print(f"report: {out / runfolder.REPORT}")
    return 0


def _rejudge(
    args: argparse.Namespace,
    clock: Callable[[], datetime],
    make_client: Callable[[], LLMClient] | None,
) -> int:
    """--replay --rejudge: the folder checked as a replay checks it; then the judge (JUDGE_MODEL)
    reads every reply of the run that has no verdict from that model under the rubric graded
    with (the snapshot's, or the current one with --regrade-current), behind the --budget-usd
    cap, each verdict kept in the judge cache and its cost added to the run's; then the replay.
    Refused before any call when the estimate is above the cap (exit 3) or with no key (2)."""
    run_dir: Path = args.replay
    current = args.regrade_current
    if not (run_dir / runfolder.MANIFEST).is_file():
        print(f"eval: {run_dir}: not a run folder (no {runfolder.MANIFEST})", file=sys.stderr)
        return 2
    try:
        manifest = runfolder.read_manifest(run_dir)
        execution = runfolder.read_execution(run_dir, manifest)
        runfolder.verify_snapshot(run_dir, manifest)
        trials = runfolder.load_trials(run_dir, manifest, execution)
        cache = runfolder.read_judge_cache(run_dir, execution)
    except IntegrityError as e:
        print(f"eval: integrity error, nothing sent: {e}", file=sys.stderr)
        return 5
    source = args.packs_dir if current else run_dir / runfolder.SNAPSHOT
    info = judging.model_info()
    try:
        pack = load_pack(source, manifest.pack_name, variant=manifest.variant)
        price(info.requested)
    except (PackError, UnknownModel) as e:
        print(f"eval: {e}", file=sys.stderr)
        return 2

    def grade() -> int:
        return _grade_folder(
            run_dir, current=current, packs_dir=args.packs_dir, graded_by="replay", clock=clock
        )

    known = [(t, sha) for t, sha in trials if t.case_id in pack.cases]
    items = judging.pending(pack, known, cache, info.requested)
    if not items:
        why = "has no judge" if not pack.rubrics else "has a verdict on every reply it reads"
        print(f"rejudge {manifest.run_id}: the judge {why}; nothing sent")
        return grade()
    cap: float = args.budget_usd
    typical, worst = judging.estimate(items, info.requested)
    print(
        f"rejudge {manifest.run_id}: {len(items)} replies to judge, {info.env_var} "
        f"{info.requested}: typical {_usd(typical)}, worst case {_usd(worst)}, cap {_usd(cap)} "
        f"(prices as of {PRICES_AS_OF})"
    )
    if typical > cap:
        print(
            f"eval: refused: the typical estimate {_usd(typical)} is above the {_usd(cap)} cap; "
            "nothing sent",
            file=sys.stderr,
        )
        return 3
    client = _client(make_client)
    if client is None:
        return 2
    _warn_unfrozen(pack.config.name, pack.config.version, pack.sha256)
    meter = MeteredClient(client, cap_usd=cap)
    stopped, judged = False, 0
    try:
        for item in items:
            try:
                entry = judging.judge_one(run_dir, meter, item, info.requested, cache, clock)
            except BudgetExceeded:
                stopped = True
                break
            if entry is not None:
                judged += 1
                execution.spent_usd = round(execution.spent_usd + entry.call.cost_usd, 8)
                execution.served_models = runfolder.merge_served(
                    execution.served_models, "judge", [entry.served_model]
                )
    finally:
        if meter.spent_usd:
            execution.updated_at = clock()
            runfolder.write_execution(run_dir, execution)
    print(f"  judged {judged} of {len(items)} replies, spent {_usd(meter.spent_usd)}")
    code = grade()
    if code:
        return code
    if stopped:
        print(
            f"eval: the budget cap was reached: {len(items) - judged} replies left without a "
            "verdict; run --rejudge again to judge them",
            file=sys.stderr,
        )
        return 3
    return 0


def _free_path(folder: Path, name: str, suffix: str) -> Path:
    """`folder/name<suffix>`, or `name_2<suffix>`, `name_3<suffix>`… when it exists."""
    for i in itertools.count(1):
        path = folder / f"{name if i == 1 else f'{name}_{i}'}{suffix}"
        if not path.exists():
            return path
    raise AssertionError("unreachable")


def _compare(args: argparse.Namespace, clock: Callable[[], datetime]) -> int:
    """--compare: read both gradings, each checked against its run's record, then write the
    comparison outside every run folder, never over a file. Exit 2 when a path holds no grading
    this harness reads or the destination is refused, 5 when a folder does not match its record."""
    sides: list[Grading] = []
    for path in args.compare:
        try:
            sides.append(runfolder.read_grading(path))
        except NotAGrading as e:
            print(f"eval: {path}: {e}", file=sys.stderr)
            return 2
        except IntegrityError as e:
            print(f"eval: integrity error, nothing written: {path}: {e}", file=sys.stderr)
            return 5
    a, b = sides
    if args.out is not None:
        dest: Path = args.out
        if dest.exists():
            print(
                f"eval: --out {dest}: already exists; a comparison never overwrites a file",
                file=sys.stderr,
            )
            return 2
    else:
        dest = _free_path(args.runs_dir, f"compare-{runfolder.stamp(clock())}", ".md")
    for folder in dest.resolve().parents:  # the two compared runs, and any other run folder
        if (folder / runfolder.MANIFEST).is_file():
            print(
                f"eval: {dest}: inside a folder holding a {runfolder.MANIFEST}, {folder}; a "
                "comparison never goes inside a run folder or any folder holding one",
                file=sys.stderr,
            )
            return 2
    try:
        comparison = compare.compare(a, b)
        text = compare.render(comparison)
        runfolder.write_bytes(dest, text.encode(), once=True)
    except IntegrityError as e:
        print(f"eval: integrity error, nothing written: {e}", file=sys.stderr)
        return 5
    except Exception as e:  # a harness bug: exit 4, never 1 (reserved for --gate)
        traceback.print_exc()
        print(f"eval: harness error during comparison: {type(e).__name__}: {e}", file=sys.stderr)
        return 4
    for line in compare.summary(comparison):
        print(line)
    print(f"report: {dest}")
    return 0
