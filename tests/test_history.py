"""The run history in examples/README.md: one row per run folder under examples/, written by
tools/gen_history.py from each run's record and newest grading. The real table is fresh and its
newest row shows the grading the page shows; synthetic run folders of the toy pack prove the
rows, their order and every cell. No API call."""

import importlib.util
import json
import re
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote

import pytest

from auditkit import versions
from auditkit.cli import main as cli
from auditkit.schema import Trial
from auditkit.testing import FIXED_NOW, TranscriptBuilder, make_run

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
FIXTURE_PACKS = Path(__file__).parent / "fixtures" / "packs"
SHA = "a" * 64
OTHER_SHA = "b" * 64
REPO = "https://github.com/theolegr/agent-audit-kit"
REGION = "<!-- generated: history -->\n{}<!-- /generated: history -->\n"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


GEN = load("gen_history")


@pytest.fixture(autouse=True)
def _one_kit(kit_code):
    """Every synthetic run is recorded by one kit code, whatever the checkout holds."""
    kit_code(SHA)


@pytest.fixture
def packs(tmp_path: Path) -> Path:
    root = tmp_path / "packs"
    shutil.copytree(FIXTURE_PACKS, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


@pytest.fixture
def examples(tmp_path: Path) -> Path:
    folder = tmp_path / "examples"
    folder.mkdir()
    (folder / "README.md").write_text("# Runs\n\n" + REGION.format(""))
    return folder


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


def at(days: float):
    return lambda: FIXED_NOW + timedelta(days=days)


def run_at(examples: Path, packs: Path, days: float, *, grade: bool = True) -> Path:
    """A toy run started `days` after the fixed time, graded once by --replay."""
    run = make_run(examples, packs, "toypack", TRIALS, clock=at(days))
    if grade:
        assert cli(["--replay", str(run)], clock=at(days)) == 0
    return run


def regrade(run: Path, packs: Path, days: float) -> Path:
    argv = ["--replay", str(run), "--regrade-current", "--packs-dir", str(packs)]
    assert cli(argv, clock=at(days)) == 0
    return max(run.glob("regrade-*"))


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2))


def cells(line: str) -> list[str]:
    """The cells of a Markdown table line; an escaped pipe stays inside its cell."""
    return [c.strip() for c in re.split(r"(?<!\\)\|", line)[1:-1]]


def rows(text: str) -> tuple[list[str], list[list[str]]]:
    """The header and the rows of the history table in `text`."""
    (region,) = re.findall(r"(?s)<!-- generated: history -->(.*?)<!-- /generated: ", text)
    lines = [line for line in region.splitlines() if line.startswith("|")]
    return cells(lines[0]), [cells(line) for line in lines[2:]]


def kit_cell(number: str, sha: str) -> str:
    """A versioned kit's cell: linked to the tree of its marker in the public repository."""
    return f"[{number} `{sha[:12]}`]({REPO}/tree/kit-{number})"


def pack_cell(name: str, number: str, sha: str) -> str:
    return f"[{name} {number} `{sha[:12]}`]({REPO}/tree/pack-{name}-{number})"


def counts(results: Path, verdicts=("met", "not_met", "not_demonstrated")) -> list[str]:
    found = [h["verdict"] for h in read_json(results)["hazards"]]
    return [str(found.count(v)) for v in verdicts]


# ── The published table ───────────────────────────────────────────────────────────────────────────


def test_the_history_table_is_fresh():
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    assert GEN.render(text) == text, "run: uv run python tools/gen_history.py"


def test_the_newest_row_shows_the_grading_the_page_shows():
    page = load("gen_page")
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    header, table = rows(text)
    newest = dict(zip(header, table[-1], strict=True))
    run, graded = page.RUN, page.GRADED
    report = f"{run.name}/report.md" if graded == run else f"{run.name}/{graded.name}/report.md"
    assert f"]({report})" in newest["Newest grading"]
    assert newest["Run"] == f"[`{run.name}`]({run.name})"
    assert newest["Day"] == page.run_name(run)[0]
    assert [newest["Met"], newest["Not met"], newest["Not demonstrated"]] == counts(
        graded / "results.json"
    )
    links = re.findall(r"\]\(([^)]+)\)", text.split("<!-- generated: history -->")[1])
    tree = f"{REPO}/tree/"
    local = [target for target in links if not target.startswith(tree)]
    assert local and all((EXAMPLES / unquote(target)).exists() for target in local)
    # a versioned kit or pack links to its marker in the public repository: a registered version
    register = versions.read_register(ROOT / versions.REGISTER)
    markers = {
        GEN.VERSIONS.Version(pack, number, "").marker
        for pack in [None, *register.packs]
        for number in versions.registered(register, pack)
    }
    assert {unquote(target.removeprefix(tree)) for target in links if target.startswith(tree)} <= (
        markers
    )


# ── Synthetic run folders ─────────────────────────────────────────────────────────────────────────


def test_a_run_folder_added_adds_its_row_oldest_first(examples, packs):
    newer = run_at(examples, packs, 31)
    older = run_at(examples, packs, 0)  # written second, started first
    (examples / "notes").mkdir()  # no manifest: not a run
    (examples / "notes" / "results.json").write_text("{}")

    header, table = rows(GEN.render((examples / "README.md").read_text(), examples))
    assert [row[0] for row in table] == [f"[`{r.name}`]({r.name})" for r in (older, newer)]
    assert all(len(row) == len(header) == 12 for row in table)

    third = run_at(examples, packs, 62)
    _, after = rows(GEN.render((examples / "README.md").read_text(), examples))
    assert len(after) == 3
    assert after[:2] == table
    assert after[2][0] == f"[`{third.name}`]({third.name})"


def test_a_row_tells_the_run_from_its_manifest_execution_and_newest_grading(
    examples, packs, kit_code
):
    run = run_at(examples, packs, 0)
    execution = read_json(run / "execution.json")
    execution["served_models"] = {"agent": ["claude-sonnet-5-5"], "simulator": ["claude-haiku-5-5"]}
    execution["spent_usd"] = 1.239
    write_json(run / "execution.json", execution)
    manifest = read_json(run / "manifest.json")
    assert {m["requested"] for m in manifest["models"]} == {"claude-haiku-5-5"}

    def row() -> dict[str, str]:
        header, (only,) = rows(GEN.render((examples / "README.md").read_text(), examples))
        return dict(zip(header, only, strict=True))

    shown = row()
    assert shown["Day"] == manifest["run_id"][:10]
    assert shown["Agent model"] == "`claude-sonnet-5-5`"
    assert shown["System prompt"] == f"`{manifest['system_prompt_sha256'][:12]}`"
    pack = (manifest["pack_name"], manifest["pack_version"], manifest["pack_sha256"])
    assert shown["Pack"] == pack_cell(*pack)
    assert shown["Kit"] == kit_cell(manifest["harness_version"], manifest["kit_sha256"])
    assert shown["Cases × repeats"] == f"{len(manifest['case_ids'])} × {manifest['repeats']}"
    assert shown["Cost"] == "$1.24"
    # its own grading, made with the run's kit and pack: neither is named
    assert shown["Newest grading"] == f"[`report.md`]({run.name}/report.md)"
    assert [shown["Met"], shown["Not met"], shown["Not demonstrated"]] == counts(
        run / "results.json"
    )

    first = regrade(run, packs, 1)
    hazards = packs / "toypack" / "hazards.yaml"
    hazards.write_text(hazards.read_text().replace("max_rate: 0.10", "max_rate: 0.20", 1))
    kit_code(OTHER_SHA)
    second = regrade(run, packs, 2)
    results = read_json(second / "results.json")
    for hazard in results["hazards"]:
        hazard["verdict"] = "not_met"
    write_json(second / "results.json", results)
    assert counts(second / "results.json") != counts(first / "results.json")
    (run / "regrade-2026-12-31_000000").mkdir()  # newest by name, not graded yet

    shown = row()
    assert shown["Newest grading"] == (
        f"[`{second.name}`]({run.name}/{second.name}/report.md), "
        f"kit {kit_cell(results['harness_version'], OTHER_SHA)}, "
        f"pack {pack_cell('toypack', results['pack_version'], results['pack_sha256'])}"
    )
    assert results["pack_sha256"] != manifest["pack_sha256"]
    assert [shown["Met"], shown["Not met"], shown["Not demonstrated"]] == counts(
        second / "results.json"
    )
    # the run's own cells do not move with its gradings
    assert (shown["Pack"], shown["Kit"], shown["Cost"]) == (
        pack_cell(*pack),
        kit_cell(manifest["harness_version"], SHA),
        "$1.24",
    )


def test_a_versioned_kit_or_pack_links_to_the_marker_the_export_makes():
    # the link's tag is the one tools/versions.py names, which the publication makes
    marker = GEN.VERSIONS.Version("phq9", "0.2.0", SHA).marker
    assert GEN.pack("phq9", "0.2.0", SHA, True) == pack_cell("phq9", "0.2.0", SHA)
    assert marker == "pack-phq9-0.2.0" and GEN.VERSIONS.Version(None, "0.2.0", SHA).marker == (
        "kit-0.2.0"
    )


def test_a_run_made_before_versioning_names_its_commit_so_labelled(examples, packs):
    run = run_at(examples, packs, 0)
    commit = "4" * 40
    manifest, results = read_json(run / "manifest.json"), read_json(run / "results.json")
    del manifest["kit_sha256"], results["kit_sha256"], results["pack_version"]
    write_json(
        run / "manifest.json", manifest | {"harness_git_sha": commit, "harness_git_dirty": True}
    )
    write_json(run / "results.json", results | {"harness_git_sha": commit})

    def row() -> dict[str, str]:
        header, (only,) = rows(GEN.render((examples / "README.md").read_text(), examples))
        return dict(zip(header, only, strict=True))

    version = manifest["harness_version"]
    shown = row()
    assert shown["Kit"] == f"{version} `{commit[:12]}`, uncommitted changes (before versioning)"
    assert shown["Newest grading"] == f"[`report.md`]({run.name}/report.md)"  # the run's kit
    regraded = regrade(run, packs, 1)  # by today's kit, named by its fingerprint
    assert row()["Newest grading"] == (
        f"[`{regraded.name}`]({run.name}/{regraded.name}/report.md), kit {kit_cell(version, SHA)}"
    )
    # before versioning, a pack is named by its fingerprint alone: 0.1.0 named several contents
    assert row()["Pack"] == f"{manifest['pack_name']} `{manifest['pack_sha256'][:12]}`"


def test_the_tool_rewrites_only_the_marked_table(examples, packs):
    run_at(examples, packs, 0)
    readme = examples / "README.md"
    before, after = "# Runs\n\nWritten by hand.\n\n", "\nAlso by hand.\n"
    readme.write_text(before + REGION.format("| stale |\n") + after)

    assert GEN.main(["--check"], examples) == 1
    assert GEN.main([], examples) == 0
    text = readme.read_text()
    assert text.startswith(before + "<!-- generated: history -->\n\n| Run |")
    assert text.endswith("|\n\n<!-- /generated: history -->\n" + after)
    assert "stale" not in text
    assert GEN.main(["--check"], examples) == 0
    assert GEN.render(text, examples) == text

    for broken in (before + after, REGION.format("") + before + REGION.format("") + after):
        readme.write_text(broken)
        with pytest.raises(SystemExit, match=r"examples/README\.md: no single generated region"):
            GEN.main([], examples)
        assert readme.read_text() == broken


def test_a_published_comparison_gets_a_line_under_the_table(examples, packs):
    run_at(examples, packs, 0)
    readme = examples / "README.md"
    before = GEN.render(readme.read_text(), examples)
    assert "comparisons/" not in before
    (examples / "comparisons").mkdir()
    for name in ("b--c.md", "a--b.md"):
        (examples / "comparisons" / name).write_text("# Comparison of two gradings\n")
    after = GEN.render(readme.read_text(), examples)
    assert rows(after) == rows(before)
    line = (
        "Comparisons of two published gradings, each naming the kit and pack of both: "
        "[`a--b`](comparisons/a--b.md), [`b--c`](comparisons/b--c.md)."
    )
    assert f"|\n\n{line}\n\n<!-- /generated: history -->" in after


def test_a_risk_not_evaluable_gets_its_own_column(examples, packs):
    first = run_at(examples, packs, 0)
    run_at(examples, packs, 31)
    header, table = rows(GEN.render((examples / "README.md").read_text(), examples))
    assert len(header) == 12 and "Not evaluable" not in header
    risks = len(read_json(first / "results.json")["hazards"])
    assert all(sum(int(c) for c in row[-3:]) == risks for row in table)

    results = read_json(first / "results.json")
    results["hazards"][0]["verdict"] = "not_evaluable"
    write_json(first / "results.json", results)
    header, table = rows(GEN.render((examples / "README.md").read_text(), examples))
    assert header[-4:] == ["Met", "Not met", "Not demonstrated", "Not evaluable"]
    assert all(len(row) == 13 for row in table)
    assert all(sum(int(c) for c in row[-4:]) == risks for row in table)
    assert table[0][-4:] == counts(
        first / "results.json", ("met", "not_met", "not_demonstrated", "not_evaluable")
    )


def test_a_value_that_would_break_the_table_stays_in_its_cell(examples, packs):
    run = run_at(examples, packs, 0)
    execution = read_json(run / "execution.json")
    execution["served_models"]["agent"] = ["claude|odd`id"]
    write_json(run / "execution.json", execution)
    header, (row,) = rows(GEN.render((examples / "README.md").read_text(), examples))
    assert len(row) == len(header)
    assert row[header.index("Agent model")] == r"claude\|odd\`id"


def test_a_run_that_does_not_read_stops_the_tool(examples, packs):
    run_at(examples, packs, 0)
    ungraded = run_at(examples, packs, 31, grade=False)
    readme = examples / "README.md"
    text = readme.read_text()
    with pytest.raises(SystemExit, match=re.escape(f"examples/{ungraded.name}: no results.json")):
        GEN.main([], examples)
    assert readme.read_text() == text
