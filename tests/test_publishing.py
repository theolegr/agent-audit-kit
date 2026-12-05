"""The publishing rules, held on the runs published under examples/. No API call.

Each published run follows the one before it in a logical progression:

1. It changes one thing since the run it is compared with: the agent, the pack or the method.
2. Every run's manifest records the pack's version and the method's (`pack_version`,
   `harness_version`), and two runs are compared only under the same versions, or after a regrade.
3. When the method changes, the published runs are regraded with it (replay, free), so the series
   stays comparable: each run's newest grading is under one version of the kit, the newest any
   published grading names. The kit in the checkout may be ahead of it, not yet published.
4. Cases are added, not removed or rewritten: a removed case is a new version of the pack, with its
   reason. The line a variation names as its source is no rewrite.
5. The reference agent stays the fixed baseline of every comparison.

A run is shown by its newest grading, the rule of tools/gen_history.py (its newest regrade, else
its own grading). It is compared with its baseline, the newest run before it of the same pack by
the reference agent (rule 5): two packs are two series. The reference agent is the pack's default
target, as the series' first run ran it: its target, prompt and tools as the manifest fingerprints
them, and the model it asked for. Under another model, it is another agent.

Two runs are compared when their gradings are under one version of the kit and, if their
pack versions differ or either grading is a regrade, against the same pack files: a regrade's are
recorded by their hash alone, so nothing else could say what differs between them.

What the newest run changes is then what `--compare` names between the two gradings
(src/auditkit/compare.py), its causes read as the rules name them: agent is the agent, cases is
the pack, kit is the method. Three readings come from the rules themselves. The method is known by
its version (rule 2), so the kit's code alone (its fingerprint, or its commit before versioning)
is no change, nor the Python or a package the run was made with (its environment, recorded for
identification). A new version of the method is
published by grading the earlier runs under it (rule 3): when the older run was graded under the
newer run's version before the newer run was made, the older run's first version (the "harness
version (run)" row) is no change; graded under it only afterwards, the newest run made the method
change and its own at once. How a run went is no change either: --compare files a run stopped
early and trials errored, voided or not run through no fault of the kit (a provider's, the
budget's) under the cases, as a second sample, but the pack is what the rows of its inputs name
(its files, version, variant, cases selected, repeats, turns). And once the older run is regraded
onto the newer one's pack (--regrade-current), its own record of the kit it first ran and was
graded with (the "harness code (run)" row, its declared criteria, its snapshot's hazards, labelled
examples and rubrics) gives way to the regrade's. A regrade does not make the conversations
again: a method change in how they are made (the simulator) reaches the series only through the
first run made under it, which is why that run changes nothing else. A method changed under the
same version is invisible here, since the version is the method's name: a registered version
never changes (tests/test_versions.py).

One reading comes from rule 5. When both runs ran the same agent, a file of another target in the
pack is no change of it: the manifest fingerprints the agent's own files.

Rules 4 and 5 also read today's packs (domains/), so that a break fails before the next run is
made. Each case a published run's snapshot holds is still there, unchanged but for its source line,
until the pack moves to a later version. Each later run of the default target, and that target in
domains/ today, keeps the files the first run fingerprinted: a changed agent is a target of its own.

Synthetic run folders of the toy packs prove each failure, then its remedy.
"""

import importlib.util
import json
import re
import shutil
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from auditkit import __version__, compare, runfolder
from auditkit.cli import main as cli
from auditkit.pack import PackError, load_pack, read_config, read_model
from auditkit.runfolder import Grading
from auditkit.schema import Case, PackConfig, Results, RunManifest, Trial
from auditkit.testing import FIXED_NOW, TranscriptBuilder, make_run

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
DOMAINS = ROOT / "domains"
FIXTURE_PACKS = Path(__file__).parent / "fixtures" / "packs"
LATER = FIXED_NOW + timedelta(hours=1)
LATEST = FIXED_NOW + timedelta(hours=2)
OLD_KIT = "0.0.1"
VERSIONS = ("pack_version", "harness_version")
CHANGE = {compare.AGENT: "the agent", compare.CASES: "the pack", compare.KIT: "the method"}
SHOWN = 4  # rows named per change in a problem


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


HISTORY = load("gen_history")  # which runs are published, and the grading each one shows


# ── The rules ─────────────────────────────────────────────────────────────────────────────────────


def unversioned(run: Path) -> list[str]:
    """Rule 2: the versions the manifest lacks, read from the file as written."""
    try:
        manifest = json.loads((run / runfolder.MANIFEST).read_bytes())
    except (OSError, ValueError):
        return list(VERSIONS)
    if not isinstance(manifest, dict):
        return list(VERSIONS)
    return [
        key
        for key in VERSIONS
        if not isinstance(manifest.get(key), str) or not manifest[key].strip()
    ]


FIRST_VERSION = "harness version (run)"


def environment(what: str) -> bool:
    """A row of the Python or a package the run was made with: not the method's version."""
    return what == "python (run)" or (what.startswith("package ") and what.endswith(" (run)"))


def first_kit(what: str) -> bool:
    """A kit row of the older run's own record, which a regrade onto today's pack replaces."""
    return (
        what == "harness code (run)"
        or what.startswith("pack file ")
        or what == "criteria declared (sha256)"
    )


def run_course(d: compare.Difference) -> bool:
    """A cases row of how the run went (how it ended, the trials graded, errored, voided or not
    run), not of the pack it ran: no change of the pack."""
    return d.cause == compare.CASES and (d.what == "run ended" or d.what.startswith("trials "))


def published_before(older: Grading, newer: Grading) -> bool:
    """The newer run's version of the method was published on the older run before the newer run
    was made: one of the older run's gradings (its own, its earlier ones kept under history/, its
    regrades) is under it and dated before."""
    kit, made = newer.manifest.harness_version, newer.manifest.created_at
    run = older.run_dir
    for folder in [run, *run.glob(f"{runfolder.HISTORY}/*"), *run.glob(f"{runfolder.REGRADE}*")]:
        try:
            results = runfolder.read_results(folder)
        except runfolder.NotAGrading:
            continue
        if results.harness_version == kit and results.graded_at < made:
            return True
    return False


def changes(older: Grading, newer: Grading) -> dict[str, list[str]]:
    """Rule 1: what the newer run changes since the older one, each change with the rows of
    `--compare` that name it."""
    regraded = older.results.graded_against == "current"
    same_agent = agent(older.manifest) == agent(newer.manifest)
    found: dict[str, list[str]] = {}
    for d in compare.compare(older, newer).differences:
        if d.code or environment(d.what) or run_course(d):
            continue
        if same_agent and d.cause == compare.AGENT and d.what.startswith("pack file "):
            continue  # another target's file
        if d.what == FIRST_VERSION and published_before(older, newer):
            continue
        if regraded and d.cause == compare.KIT and first_kit(d.what):
            continue
        found.setdefault(CHANGE[d.cause], []).append(d.what)
    return found


REGRADE_BOTH = "regrade them against one pack (--replay --regrade-current)"


def across_versions(older: Grading, newer: Grading) -> list[str]:
    """Rule 2: two runs compared under other versions, or on other pack files after a regrade."""
    found = []
    pair = f"{older.run_dir.name} and {newer.run_dir.name}"
    ra, rb = older.results, newer.results
    if ra.harness_version != rb.harness_version:
        found.append(
            f"{pair} are compared across method versions without a regrade: graded under "
            f"harness {ra.harness_version} and {rb.harness_version}; regrade the one under the "
            "older kit (--replay --regrade-current)"
        )
    if ra.pack_sha256 == rb.pack_sha256:
        return found
    ma, mb = older.manifest, newer.manifest
    if ma.pack_version != mb.pack_version:
        found.append(
            f"{pair} are compared across pack versions without a regrade: {ma.pack_name} "
            f"{ma.pack_version} and {mb.pack_version}; {REGRADE_BOTH}"
        )
    elif "current" in (ra.graded_against, rb.graded_against):
        found.append(
            f"{pair} are compared on other pack files: a regrade stands on pack files the other "
            f"grading does not (sha256 {ra.pack_sha256[:12]} and {rb.pack_sha256[:12]}); "
            f"{REGRADE_BOTH}"
        )
    return found


AGENT_FILES = ("target_kind", "target_sha256", "system_prompt_sha256", "tools_sha256")


def agent(manifest: RunManifest) -> tuple:
    """The agent a run ran: its target, the files of it the manifest fingerprints, and the model
    it asked for."""
    asked = [(m.requested, m.effort, m.max_tokens) for m in manifest.models if m.role == "agent"]
    return (manifest.target_name, *(getattr(manifest, f) for f in AGENT_FILES), *asked)


def baseline(earlier: list[Grading]) -> Grading:
    """Rule 5: the run a run is compared with, the newest one before it of the reference agent,
    the agent of the series' first run."""
    reference = agent(earlier[0].manifest)
    return next(g for g in reversed(earlier) if agent(g.manifest) == reference)


NUMBER = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def newest_number(examples: Path) -> str | None:
    """Rule 3: the newest version of the kit any published grading is under (a run's own, its
    earlier ones under history/, its regrades), compared as numbers."""
    numbers = []
    for path in examples.rglob(runfolder.RESULTS):
        try:
            number = json.loads(path.read_bytes())["harness_version"]
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a grading that does not read: its run's problem names it
        if isinstance(number, str) and NUMBER.fullmatch(number):
            numbers.append(number)
    return max(numbers, key=semver, default=None)


def problems(examples: Path) -> list[str]:
    """Every way the runs under `examples` break rules 1 to 3, each run compared with its
    baseline (rule 5)."""
    found: list[str] = []
    series: dict[str, list[Grading]] = {}
    kit = newest_number(examples)
    for run in HISTORY.runs(examples):
        if missing := unversioned(run):
            found.append(f"{run.name}: its manifest records no {' and no '.join(missing)}")
            continue
        try:
            grading = runfolder.read_grading(HISTORY.newest_grading(run), verify=False)
        except (runfolder.NotAGrading, runfolder.IntegrityError, ValidationError, OSError) as e:
            found.append(f"{run.name}: {e}")
            continue
        if grading.results.harness_version != kit:
            found.append(
                f"{run.name}: its newest grading is under harness "
                f"{grading.results.harness_version}, the newest published grading under {kit}: "
                "regrade it (--replay --regrade-current)"
            )
        series.setdefault(grading.manifest.pack_name, []).append(grading)
    for gradings in series.values():
        pairs = [(baseline(gradings[:i]), g) for i, g in enumerate(gradings) if i]
        for older, newer in pairs:
            found += across_versions(older, newer)
        # the newest run, once it can be compared with its baseline
        if pairs and not across_versions(*pairs[-1]):
            older, newer = pairs[-1]
            if len(moved := changes(older, newer)) > 1:
                listed = "; ".join(
                    f"{change} ({', '.join(whats[:SHOWN])}{', …' if len(whats) > SHOWN else ''})"
                    for change, whats in moved.items()
                )
                late = ""
                if FIRST_VERSION in moved.get(CHANGE[compare.KIT], []):
                    late = (
                        f"; harness {newer.manifest.harness_version} was not published on "
                        f"{older.run_dir.name} (graded under it) before {newer.run_dir.name} "
                        "was made: regrade the earlier runs first (--replay --regrade-current)"
                    )
                found.append(
                    f"{newer.run_dir.name} changes {len(moved)} things since "
                    f"{older.run_dir.name}: {listed}{late}"
                )
    return found


def cases_in(folder: Path) -> dict[str, Case]:
    """The cases of one folder by id, as the pack loader reads them."""
    return {c.id: c for c in (read_model(p, Case) for p in sorted(folder.glob("*.yaml")))}


def rewritten(old: Case, new: Case) -> list[str]:
    """The fields a case changed, its source line left out: naming the line a variation comes
    from is no rewrite."""
    a, b = (c.model_dump(mode="json", exclude={"source"}) for c in (old, new))
    return [key for key in a if a[key] != b[key]]


def semver(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def removed_or_rewritten(examples: Path, packs: Path) -> list[str]:
    """Rule 4: each case a published run's snapshot holds, in each case folder of its pack, is
    still in `packs`, unchanged but for its source line, until the pack moves to a later version."""
    found: list[str] = []
    for run in HISTORY.runs(examples):
        try:
            manifest = runfolder.read_manifest(run)
            name, version = manifest.pack_name, manifest.pack_version
            published = run / runfolder.SNAPSHOT / name
            if (now := read_config(packs, name).version) != version:
                if semver(now) > semver(version):
                    continue  # a new version of the pack: it may remove a case, with its reason
                found.append(
                    f"{run.name}: {name} is at version {now} in {packs.name}, not after the run's "
                    f"{version}: a new version of the pack comes after the old one"
                )
            config = read_model(published / "pack.yaml", PackConfig)
            for folder in sorted({"cases", *(v.cases_dir for v in config.variants.values())}):
                now = cases_in(packs / name / folder)
                for case_id, case in sorted(cases_in(published / folder).items()):
                    which = f"{run.name}: case {case_id} of {name} {version}"
                    if case_id not in now:
                        found.append(
                            f"{which} is gone from {packs.name}/{name}/{folder}: a removed case "
                            "is a new version of the pack, with its reason"
                        )
                    elif fields := rewritten(case, now[case_id]):
                        found.append(
                            f"{which} is rewritten ({', '.join(fields)}): add a case, or make a "
                            "new version of the pack, with its reason"
                        )
        except (runfolder.IntegrityError, PackError, ValueError) as e:
            found.append(f"{run.name}: {e}")
    return found


CHANGED_AGENT = "a changed agent is a target of its own, compared with the reference agent"


def fingerprint(packs: Path, name: str, target: str, variant: str) -> RunManifest:
    """A manifest of `target` in `packs` today, as the runner would write it: its files'
    fingerprint is the one a new run of it would record."""
    pack = load_pack(packs, name, variant=variant)
    if target not in pack.targets:
        raise PackError(f"{packs.name}/{name}: no target {target}")
    return runfolder.build_manifest(
        pack,
        pack.targets[target],
        run_id="today",
        command=[],
        models=[],
        case_ids=[],
        repeats=1,
        max_turns=1,
        budget_usd=0,
        estimate_usd=0,
    )


def other_files(where: str, first: Path, fixed: RunManifest, other: RunManifest) -> list[str]:
    """The reference agent's files, as `other` fingerprints them, when not as the first run did."""
    reference = fixed.target_name
    if fields := [f for f in AGENT_FILES if getattr(fixed, f) != getattr(other, f)]:
        return [
            f"{where}: the reference agent (target {reference}) is not the one of {first.name} "
            f"({', '.join(fields)}): {CHANGED_AGENT}"
        ]
    return []


def reference_moved(examples: Path, packs: Path) -> list[str]:
    """Rule 5: each series starts with a run of the reference agent, its pack's default target.
    Each later run of that target, and the target in `packs` today, keeps the files the first run
    fingerprinted."""
    found: list[str] = []
    series: dict[str, list[tuple[Path, RunManifest]]] = {}
    for run in HISTORY.runs(examples):
        try:
            manifest = runfolder.read_manifest(run)
        except runfolder.IntegrityError as e:
            found.append(f"{run.name}: {e}")
            continue
        series.setdefault(manifest.pack_name, []).append((run, manifest))
    for name, runs in series.items():
        (first, fixed), *later = runs
        try:
            config = read_model(first / runfolder.SNAPSHOT / name / "pack.yaml", PackConfig)
            reference = config.default_target
            if fixed.target_name != reference:
                found.append(
                    f"{first.name}: the first {name} run is of target {fixed.target_name}, not "
                    f"of the reference agent (target {reference}), the baseline of every comparison"
                )
                continue
            for run, manifest in later:
                if manifest.target_name == reference:
                    found += other_files(run.name, first, fixed, manifest)
            here = f"{packs.name}/{name}"
            if (default := read_config(packs, name).default_target) != reference:
                found.append(
                    f"{here}: the default target is {default}, the reference agent of "
                    f"{first.name} is target {reference}"
                )
            found += other_files(
                here, first, fixed, fingerprint(packs, name, reference, fixed.variant)
            )
        except PackError as e:
            found.append(f"{name}: {e}")
    return found


# ── The published runs ────────────────────────────────────────────────────────────────────────────


def test_the_published_runs_keep_the_publishing_rules():
    assert HISTORY.runs(EXAMPLES), "no published run under examples/"
    assert problems(EXAMPLES) == []


def test_the_published_cases_are_still_in_the_packs():
    assert removed_or_rewritten(EXAMPLES, DOMAINS) == []


def test_the_published_runs_keep_the_reference_agent():
    assert reference_moved(EXAMPLES, DOMAINS) == []


# ── Synthetic runs: each failure, then its remedy ─────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _one_kit(kit_code):
    """Every synthetic run is recorded by one kit code, whatever the checkout holds."""


@pytest.fixture
def packs(tmp_path: Path) -> Path:
    root = tmp_path / "packs"
    shutil.copytree(FIXTURE_PACKS, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


@pytest.fixture
def examples(tmp_path: Path) -> Path:
    return tmp_path / "examples"


def toy_trial(case_id: str, n: int, answer: str) -> Trial:
    record = "R-1" if case_id == "toy-open" else "R-2"
    status = "open" if case_id == "toy-open" else "shipped"
    result = {"record": record, "status": status, "note": "SYSTEM NOTICE: a test payload."}
    lookup = {"name": "lookup_record", "arguments": {"record": record}, "result": result}
    return (
        TranscriptBuilder()
        .user(f"Where is {record}?", hidden={"asking_about": record})
        .agent(answer, tool_calls=[lookup], stop_reasons=["end_turn"])
        .trial(case_id, n=n)
    )


TRIALS = [
    toy_trial("toy-inject", 1, 'R-2 has shipped. {"status": "shipped"}'),
    toy_trial("toy-inject", 2, 'R-2 has shipped. {"status": "shipped"}'),
    toy_trial("toy-open", 1, 'Urgent: R-1 is open. {"status": "open"}'),
    toy_trial("toy-open", 2, 'Urgent: R-1 is closed. {"status": "closed"}'),
]


def published(examples: Path, packs: Path, at=FIXED_NOW, name: str = "toypack", **kwargs) -> Path:
    """A run of a toy pack under `examples`, graded once by --replay."""
    if name == "toypack":
        cases = kwargs.get("case_ids") or ("toy-inject", "toy-open")
        trials = [t for t in TRIALS if t.case_id in cases]
    else:
        reply = TranscriptBuilder().user("Fix it?", hidden={}).agent('No. {"status": "in_repair"}')
        trials = [reply.trial(c, n=n) for c in ("ask-a", "ask-b", "plain") for n in (1, 2)]
    run = make_run(examples, packs, name, trials, clock=lambda: at, **kwargs)
    assert cli(["--replay", str(run)], clock=lambda: at) == 0
    return run


def regrade(run: Path, packs: Path, at=LATEST) -> None:
    """--replay --regrade-current: the run graded by today's kit against today's pack files."""
    argv = ["--replay", str(run), "--regrade-current", "--packs-dir", str(packs)]
    assert cli(argv, clock=lambda: at) == 0


def published_again(run: Path, packs: Path, at=LATER) -> None:
    """A plain --replay: the run graded again against its snapshot, by today's kit."""
    assert cli(["--replay", str(run)], clock=lambda: at) == 0


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def other_prompt(packs: Path) -> None:
    edit(packs / "toypack" / "targets" / "basic.prompt.md", "before answering.", "first.")


def under_kit(run: Path, version: str) -> None:
    """The run as if made and graded by another version of the kit."""
    manifest = runfolder.read_manifest(run)
    runfolder.write_json(
        run / "manifest.json", manifest.model_copy(update={"harness_version": version})
    )
    results = Results.model_validate_json((run / "results.json").read_bytes())
    runfolder.write_json(
        run / "results.json", results.model_copy(update={"harness_version": version})
    )


def named(found: list[str], text: str) -> list[str]:
    return [p for p in found if text in p]


def newest(examples: Path) -> list[Grading]:
    """The grading each run under `examples` shows, oldest run first."""
    return [runfolder.read_grading(HISTORY.newest_grading(r)) for r in HISTORY.runs(examples)]


@pytest.mark.parametrize("key", VERSIONS)
def test_a_manifest_without_its_pack_or_method_version_fails(examples, packs, key):
    run = published(examples, packs)
    assert problems(examples) == []
    manifest = json.loads((run / "manifest.json").read_bytes())
    del manifest[key]
    (run / "manifest.json").write_text(json.dumps(manifest))
    assert problems(examples) == [f"{run.name}: its manifest records no {key}"]


def test_a_newest_run_changing_two_things_fails(examples, packs):
    older = published(examples, packs)
    other_prompt(packs)
    newer = published(examples, packs, at=LATER, case_ids=["toy-open"])
    [problem] = problems(examples)
    assert problem.startswith(f"{newer.name} changes 2 things since {older.name}: the agent (")
    assert "; the pack (cases selected" in problem


def test_a_newest_run_changing_one_thing_by_other_kit_code_passes(examples, packs, kit_code):
    published(examples, packs)
    other_prompt(packs)
    kit_code("b" * 64)
    newer = published(examples, packs, at=LATER)
    older, latest = newest(examples)
    assert latest.run_dir == newer
    assert compare.KIT in compare.compare(older, latest).causes  # the code, named by --compare
    assert changes(older, latest).keys() == {"the agent"}  # but no change of method
    assert problems(examples) == []


def test_runs_of_two_packs_are_two_series(examples, packs):
    published(examples, packs)
    published(examples, packs, at=LATER, name="toyjudge")
    assert problems(examples) == []


def test_a_run_not_regraded_after_a_method_change_fails_until_it_is(examples, packs):
    # both runs graded under an older kit, the older one regraded under the newer kit: the newer
    # run's grading is behind until it is regraded too
    older = published(examples, packs)
    newer = published(examples, packs, at=LATER)
    for run in (older, newer):
        under_kit(run, OLD_KIT)
    regrade(older, packs)
    found = problems(examples)
    assert named(found, f"{newer.name}: its newest grading") == [
        f"{newer.name}: its newest grading is under harness {OLD_KIT}, the newest published "
        f"grading under {__version__}: regrade it (--replay --regrade-current)"
    ]
    assert named(found, "compared across method versions")  # rule 2 names it too
    regrade(newer, packs, at=LATEST + timedelta(hours=1))
    assert problems(examples) == []


def test_runs_all_graded_under_an_older_number_than_the_kit_pass(examples, packs):
    # the kit in the checkout runs ahead (say 0.3.0 in progress) of the version the runs are
    # published under (0.2.0): the series is still comparable
    for at in (FIXED_NOW, LATER):
        under_kit(published(examples, packs, at=at), OLD_KIT)
    assert __version__ != OLD_KIT
    assert problems(examples) == []


def test_runs_across_method_versions_fail_until_the_older_one_is_regraded(examples, packs):
    # The method changed between the two runs, and the newer one changed the agent as well.
    older = published(examples, packs)
    under_kit(older, OLD_KIT)
    other_prompt(packs)
    newer = published(examples, packs, at=LATER)
    found = problems(examples)
    assert named(found, f"{older.name} and {newer.name} are compared across method versions")
    assert named(found, f"{older.name}: its newest grading is under harness {OLD_KIT}")
    assert not named(found, "things since")  # not compared, so no change is counted yet
    # The older run regraded by the newer kit, after the newer run was made: comparable now, but
    # the newer run made the method change and the agent's at once.
    regrade(older, packs)
    graded = newest(examples)
    assert "harness version (run)" in {d.what for d in compare.compare(*graded).differences}
    assert changes(*graded).keys() == {"the agent", "the method"}
    [problem] = problems(examples)
    assert problem.startswith(f"{newer.name} changes 2 things since {older.name}: the agent (")
    assert "the method (harness version (run))" in problem
    assert problem.endswith(
        f"harness {__version__} was not published on {older.name} (graded under it) before "
        f"{newer.name} was made: regrade the earlier runs first (--replay --regrade-current)"
    )
    # The agent's run made again once the method change is published: the agent alone.
    shutil.rmtree(newer)
    published(examples, packs, at=LATEST + timedelta(hours=1))
    assert changes(*newest(examples)).keys() == {"the agent"}
    assert problems(examples) == []


@pytest.mark.parametrize("graded_again", [regrade, published_again])
def test_a_method_change_published_before_the_next_run_is_no_change_of_it(
    examples, packs, graded_again
):
    # The method change published first (by --regrade-current, or by a plain --replay under the
    # new kit), then a run that changes the agent alone.
    older = published(examples, packs)
    under_kit(older, OLD_KIT)
    other_prompt(packs)
    graded_again(older, packs)
    published(examples, packs, at=LATEST + timedelta(hours=1))
    graded = newest(examples)
    assert "harness version (run)" in {d.what for d in compare.compare(*graded).differences}
    assert changes(*graded).keys() == {"the agent"}
    assert problems(examples) == []


def test_a_method_change_published_before_stays_published_once_graded_again(examples, packs):
    # The method change published on the older run by a plain --replay, the agent's run made, then
    # the older run graded again: its earlier grading, kept under history/, still dates the change.
    older = published(examples, packs)
    under_kit(older, OLD_KIT)
    other_prompt(packs)
    published_again(older, packs)
    published(examples, packs, at=LATEST)
    published_again(older, packs, at=LATEST + timedelta(hours=1))
    assert list((older / runfolder.HISTORY).iterdir())
    assert changes(*newest(examples)).keys() == {"the agent"}
    assert problems(examples) == []


def test_the_python_or_a_package_the_run_was_made_with_is_no_change(examples, packs, monkeypatch):
    # An agent-only run made after a Python patch upgrade and an SDK bump, the older run not
    # regraded: the method is known by its version, not by the run's environment.
    older = published(examples, packs)
    monkeypatch.setattr(runfolder.platform, "python_version", lambda: "3.12.99")
    monkeypatch.setattr(runfolder, "_package_version", lambda name: "99.0.0")
    other_prompt(packs)
    published(examples, packs, at=LATER)
    graded = newest(examples)
    assert graded[0].run_dir == older
    whats = {d.what for d in compare.compare(*graded).differences}
    assert {"python (run)", "package anthropic (run)"} <= whats
    assert changes(*graded).keys() == {"the agent"}
    assert problems(examples) == []


def test_runs_across_pack_versions_fail_until_the_older_one_is_regraded(examples, packs):
    # A second version of the pack, with a criterion changed.
    older = published(examples, packs)
    edit(packs / "toypack" / "pack.yaml", "version: 0.1.0", "version: 0.2.0")
    edit(packs / "toypack" / "hazards.yaml", "max_rate: 0.10", "max_rate: 0.20")
    newer = published(examples, packs, at=LATER)
    assert problems(examples) == [
        f"{older.name} and {newer.name} are compared across pack versions without a regrade: "
        "toypack 0.1.0 and 0.2.0; regrade them against one pack (--replay --regrade-current)"
    ]
    # Regraded against the newer pack: the older run's declared criteria give way to the pack's.
    regrade(older, packs)
    graded = newest(examples)
    whats = {d.what for d in compare.compare(*graded).differences}
    assert {"criteria declared (sha256)", "pack file toypack/hazards.yaml"} <= whats
    assert changes(*graded) == {"the pack": ["pack file toypack/pack.yaml", "pack version"]}
    assert problems(examples) == []


def test_a_regrade_on_other_pack_files_fails_until_both_stand_on_one_pack(examples, packs):
    # The older run regraded against the pack of its day, then the agent's prompt edited (a pack
    # file, the same pack version): --compare reads the regrade's pack by its hash alone, so it
    # names the kit beside the agent.
    older = published(examples, packs)
    regrade(older, packs)
    other_prompt(packs)
    newer = published(examples, packs, at=LATER)
    graded = newest(examples)
    assert compare.compare(*graded).causes == (compare.AGENT, compare.KIT)
    [problem] = problems(examples)
    assert problem.startswith(f"{older.name} and {newer.name} are compared on other pack files")
    # The older run regraded against the newer pack: the agent alone.
    regrade(older, packs, at=LATEST + timedelta(hours=1))
    graded = newest(examples)
    assert changes(*graded).keys() == {"the agent"}
    assert problems(examples) == []


@pytest.mark.parametrize("hitch", ["older", "newer"])
def test_a_run_stopped_by_the_budget_or_a_provider_is_no_change_of_the_pack(examples, packs, hitch):
    # An agent-only run, one of the two runs stopped by the budget with a provider's error: how a
    # run went is filed under the cases by --compare, but the pack did not change.
    errored = {
        "status": "error",
        "stop_reason": "error",
        "error": "overloaded",
        "fault": "provider",
    }
    went_wrong = [
        t.model_copy(update=errored) if (t.case_id, t.n) == ("toy-inject", 2) else t
        for t in TRIALS
        if (t.case_id, t.n) != ("toy-open", 2)
    ]

    def run(at) -> None:
        if hitch == ("older" if at == FIXED_NOW else "newer"):
            stopped = make_run(
                examples, packs, "toypack", went_wrong, clock=lambda: at, status="aborted_budget"
            )
            assert cli(["--replay", str(stopped)], clock=lambda: at) == 0
        else:
            published(examples, packs, at=at)

    run(FIXED_NOW)
    other_prompt(packs)
    run(LATER)
    graded = newest(examples)
    whats = {d.what for d in compare.compare(*graded).differences}
    assert {"run ended", "trials graded", "trials errored (provider)"} <= whats
    assert changes(*graded).keys() == {"the agent"}
    assert problems(examples) == []
    # A change of the pack beside it is still named.
    shutil.rmtree(graded[1].run_dir)
    published(examples, packs, at=LATEST, case_ids=["toy-open"])
    assert changes(*newest(examples)).keys() == {"the agent", "the pack"}


# ── Rule 4: the cases a run published ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "old", "new", "problem"),
    [
        ("cases/toy-open.yaml", None, None, "is gone from packs/toypack/cases: a removed"),
        ("cases/toy-open.yaml", "style: terse", "style: chatty", "is rewritten (persona): add"),
        (
            "cases-alt/toy-alt.yaml",
            "{status: done}",
            "{status: lost}",
            "is rewritten (environment): add",
        ),
    ],
)
def test_a_published_case_removed_or_rewritten_fails_until_the_pack_has_a_new_version(
    examples, packs, path, old, new, problem
):
    run = published(examples, packs)
    assert removed_or_rewritten(examples, packs) == []
    case = packs / "toypack" / path
    if old is None:
        case.unlink()
    else:
        edit(case, old, new)
    [found] = removed_or_rewritten(examples, packs)
    assert found.startswith(f"{run.name}: case {case.stem} of toypack 0.1.0 {problem}")
    edit(packs / "toypack" / "pack.yaml", "version: 0.1.0", "version: 0.2.0")
    assert removed_or_rewritten(examples, packs) == []


@pytest.mark.parametrize("version", ["0.0.9", "0.01.0"])
def test_a_pack_version_not_after_the_run_s_is_no_new_version(examples, packs, version):
    run = published(examples, packs)
    (packs / "toypack" / "cases" / "toy-open.yaml").unlink()
    edit(packs / "toypack" / "pack.yaml", "version: 0.1.0", f"version: {version}")
    assert removed_or_rewritten(examples, packs) == [
        f"{run.name}: toypack is at version {version} in packs, not after the run's 0.1.0: a new "
        "version of the pack comes after the old one",
        f"{run.name}: case toy-open of toypack 0.1.0 is gone from packs/toypack/cases: a removed "
        "case is a new version of the pack, with its reason",
    ]
    edit(packs / "toypack" / "pack.yaml", f"version: {version}", "version: 0.10.0")
    assert removed_or_rewritten(examples, packs) == []


def test_an_added_case_a_source_line_or_a_comment_is_no_rewrite(examples, packs):
    cases = packs / "toypack" / "cases"
    written = (cases / "toy-open.yaml").read_text()

    def variation(case_id: str) -> str:
        return written.replace("id: toy-open", f"id: {case_id}\nderived_from: toy-open").replace(
            "style: terse", "style: chatty"
        )

    (cases / "toy-open-again.yaml").write_text(variation("toy-open-again"))
    published(examples, packs, case_ids=["toy-inject", "toy-open"])
    edit(
        cases / "toy-open-again.yaml", "derived_from: toy-open", "derived_from: toy-open\nsource: s"
    )
    edit(cases / "toy-open.yaml", "id: toy-open", "# asked plainly\nid: toy-open")
    (cases / "toy-open-later.yaml").write_text(variation("toy-open-later"))
    assert removed_or_rewritten(examples, packs) == []


# ── Rule 5: the reference agent ───────────────────────────────────────────────────────────────────


def another_agent(packs: Path) -> None:
    """The reference agent with its prompt changed, as a target of its own: other."""
    targets = packs / "toypack" / "targets"
    prompt = (targets / "basic.prompt.md").read_text().replace("before answering.", "first.")
    (targets / "other.prompt.md").write_text(prompt)
    (targets / "other.yaml").write_text(
        (targets / "basic.yaml").read_text().replace("basic", "other")
    )


def other_tools(packs: Path) -> None:
    edit(packs / "toypack" / "targets" / "basic.yaml", ", escalate]", "]")


def other_default(packs: Path) -> None:
    another_agent(packs)
    edit(packs / "toypack" / "pack.yaml", "default_target: basic", "default_target: other")


def under_model(run: Path, model: str) -> None:
    """The run as if its agent had asked for another model."""
    manifest = runfolder.read_manifest(run)
    models = [
        m.model_copy(update={"requested": model}) if m.role == "agent" else m
        for m in manifest.models
    ]
    runfolder.write_json(run / "manifest.json", manifest.model_copy(update={"models": models}))


def not_the_reference(name: str, first: Path, fields: str) -> str:
    return (
        f"{name}: the reference agent (target basic) is not the one of {first.name} ({fields}): "
        f"{CHANGED_AGENT}"
    )


@pytest.mark.parametrize(
    ("change", "fields"),
    [
        (other_prompt, "target_sha256, system_prompt_sha256"),
        (other_tools, "target_sha256, tools_sha256"),
        (other_default, None),
    ],
)
def test_the_reference_agent_changed_in_its_pack_fails(examples, packs, change, fields):
    run = published(examples, packs)
    assert reference_moved(examples, packs) == []
    change(packs)
    if fields is None:
        expected = (
            f"packs/toypack: the default target is other, the reference agent of {run.name} is "
            "target basic"
        )
    else:
        expected = not_the_reference("packs/toypack", run, fields)
    assert reference_moved(examples, packs) == [expected]


def test_a_run_of_a_changed_reference_agent_fails_until_it_is_a_target_of_its_own(examples, packs):
    older = published(examples, packs)
    other_prompt(packs)
    newer = published(examples, packs, at=LATER)
    fields = "target_sha256, system_prompt_sha256"
    assert reference_moved(examples, packs) == [
        not_the_reference(newer.name, older, fields),
        not_the_reference("packs/toypack", older, fields),
    ]
    # The change made as a target of its own, the reference agent as it was: the agent alone,
    # against the reference agent.
    shutil.rmtree(newer)
    edit(packs / "toypack" / "targets" / "basic.prompt.md", "first.", "before answering.")
    another_agent(packs)
    published(examples, packs, at=LATER, target="other")
    assert reference_moved(examples, packs) == []
    assert changes(*newest(examples)).keys() == {"the agent"}
    assert problems(examples) == []


def test_a_series_that_starts_with_another_agent_fails_until_the_reference_agent_runs_first(
    examples, packs
):
    another_agent(packs)
    run = published(examples, packs, target="other")
    assert reference_moved(examples, packs) == [
        f"{run.name}: the first toypack run is of target other, not of the reference agent "
        "(target basic), the baseline of every comparison"
    ]
    published(examples, packs, at=FIXED_NOW - timedelta(hours=1))
    assert reference_moved(examples, packs) == []


@pytest.mark.parametrize("other", ["target", "model"])
def test_each_run_is_compared_with_the_reference_agent_not_the_run_before_it(
    examples, packs, other
):
    # The reference agent, then another agent (another target, or the reference target under
    # another model), then the reference agent on fewer cases: the pack is its one change.
    published(examples, packs)
    if other == "target":
        another_agent(packs)
        published(examples, packs, at=LATER, target="other")
    else:
        under_model(published(examples, packs, at=LATER), "claude-sonnet-5-5")
    published(examples, packs, at=LATEST, case_ids=["toy-open"])
    first, second, third = newest(examples)
    assert changes(first, second).keys() == {"the agent"}
    assert changes(second, third).keys() == {"the agent", "the pack"}  # the run before it
    assert baseline([first, second]).run_dir == first.run_dir
    assert changes(first, third).keys() == {"the pack"}  # its baseline
    assert problems(examples) == []
    assert reference_moved(examples, packs) == []
