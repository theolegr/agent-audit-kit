"""Writes the run history in examples/README.md: one row per run folder under examples/.

A row gives the run as its manifest.json and execution.json record it, then the verdicts of its
newest grading: its newest regrade-<time>/ holding a results.json, or its own grading when it has
none, the rule tools/gen_page.py follows for the page. When that grading used another kit or pack
than the run, the row names them. A kit is named by its number and the start of its fingerprint
(kit_sha256), linked to its code: the tree of its marker in the public repository (kit-0.2.0;
tools/versions.py); a pack a versioned record names, by its name, number and fingerprint, linked
to its marker too (pack-phq9-0.2.0). A record made before versioning has no fingerprint, and names
its commit, so labelled. Under the table, once a comparison is published beside the runs
(examples/comparisons/), a line links each one. Both sit between
`<!-- generated: history -->` and `<!-- /generated: history -->`; the rest of the file is written
by hand. A run folder that does not read stops the tool, naming it, and nothing is written. Run
from the repository root:

    uv run python tools/gen_history.py           # rewrite the table
    uv run python tools/gen_history.py --check   # exit 1 if it is out of date
"""

import argparse
import importlib.util
import re
import sys
from collections import Counter
from datetime import UTC
from pathlib import Path
from urllib.parse import quote

from pydantic import ValidationError

from auditkit import runfolder
from auditkit.report import BEFORE_VERSIONING, inline
from auditkit.schema import Results, RunManifest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
REPO = "https://github.com/theolegr/agent-audit-kit"  # where each published version is marked
README = "README.md"
REGION = "history"
DIGITS = 12  # of a fingerprint, as the reports print them
SAFE = re.compile(r"[A-Za-z0-9_.:-]+")  # a value that can sit in a code span as it is
DAY = re.compile(r"\d{4}-\d\d-\d\d")
COLUMNS = (
    "Run",
    "Day",
    "Agent model",
    "System prompt",
    "Pack",
    "Kit",
    "Cases × repeats",
    "Cost",
    "Newest grading",
)
VERDICTS = {"met": "Met", "not_met": "Not met", "not_demonstrated": "Not demonstrated"}
NOT_EVALUABLE = {"not_evaluable": "Not evaluable"}  # a column only when some grading has one
ENDED = {
    "running": "still running",
    "aborted_budget": "stopped by the budget",
    "aborted_error": "stopped by an error",
    "interrupted": "interrupted",
}
# `??`: an empty region ends at its own closing marker, not at the next region's
PATTERN = re.compile(
    rf"(<!-- generated: {REGION} -->\n)(?:.*?\n)??(<!-- /generated: {REGION} -->)", re.DOTALL
)


def _versions():
    """tools/versions.py, beside this tool: the name of each version's marker."""
    spec = importlib.util.spec_from_file_location(
        "versions_tool", Path(__file__).with_name("versions.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VERSIONS = _versions()


def runs(examples: Path = EXAMPLES) -> list[Path]:
    """The run folders under `examples`, oldest first: a run id is the time it started."""
    return sorted(p.parent for p in examples.glob(f"*/{runfolder.MANIFEST}"))


def newest_grading(run: Path) -> Path:
    """The folder of the grading a run's row shows: its newest regrade, else the run itself."""
    regrades = sorted(p.parent for p in run.glob(f"{runfolder.REGRADE}*/{runfolder.RESULTS}"))
    return regrades[-1] if regrades else run


def read(run: Path) -> runfolder.Grading:
    """The run's newest grading, checked against the run's record. A folder that does not read
    stops the tool with its path: a history that silently lacks a run would mislead."""
    folder = newest_grading(run)
    try:
        return runfolder.read_grading(folder)
    except (runfolder.NotAGrading, runfolder.IntegrityError, ValidationError, OSError) as e:
        where = folder.relative_to(run.parent.parent).as_posix()
        raise SystemExit(f"{where}: {e}") from e


def code(value: str) -> str:
    """A value as a code span when it is a plain identifier, else as escaped text: a pipe or a
    backtick in a recorded value never breaks the table."""
    return f"`{value}`" if SAFE.fullmatch(value) else inline(value)


def short(sha: str | None) -> str:
    return "unknown" if sha is None else code(sha[:DIGITS])


def marked(text: str, pack: str | None, number: str) -> str:
    """`text` linked to the code of a version: the tree of its marker in the public repository."""
    marker = VERSIONS.Version(pack, number, "").marker
    return f"[{text}]({REPO}/tree/{quote(marker)})"


def kit(record: RunManifest | Results) -> str:
    """The kit as a record names it: its version and fingerprint, linked to its marker; a record
    made before versioning, which has none, by its commit, so labelled."""
    if record.kit_sha256 is not None:
        number = record.harness_version
        return marked(f"{inline(number)} {short(record.kit_sha256)}", None, number)
    dirty = getattr(record, "harness_git_dirty", False)  # a grading records none
    commit = f"{inline(record.harness_version)} {short(record.harness_git_sha)}"
    return f"{commit}{', uncommitted changes' if dirty else ''} ({BEFORE_VERSIONING})"


def pack(name: str, number: str | None, sha256: str, versioned: bool) -> str:
    """A pack as a record names it: by a versioned record, its name, number and fingerprint,
    linked to its marker; else its name and fingerprint (one number named several contents before
    versioning)."""
    if versioned and number is not None:
        return marked(f"{inline(name)} {inline(number)} {short(sha256)}", name, number)
    return f"{inline(name)} {short(sha256)}"


def day(manifest: RunManifest) -> str:
    """The day the run started, as its id begins with it; else the manifest's UTC date."""
    if DAY.fullmatch(manifest.run_id[:10]):
        return manifest.run_id[:10]
    return manifest.created_at.astimezone(UTC).date().isoformat()


def link(label: str, *parts: str) -> str:
    return f"[{code(label)}]({'/'.join(quote(p) for p in parts)})"


def graded(g: runfolder.Grading) -> str:
    """The grading shown, linked to its report, with its kit and pack when not the run's."""
    m, r = g.manifest, g.results
    run = g.run_dir.name
    if g.folder == g.run_dir:
        cell = link(runfolder.REPORT, run, runfolder.REPORT)
    else:
        cell = link(g.folder.name, run, g.folder.name, runfolder.REPORT)
    code = ("harness_version", "kit_sha256", "harness_git_sha")
    if any(getattr(r, field) != getattr(m, field) for field in code):
        cell += f", kit {kit(r)}"
    if r.pack_sha256 != m.pack_sha256:
        if r.kit_sha256 is not None and r.pack_version is not None:
            cell += f", pack {pack(m.pack_name, r.pack_version, r.pack_sha256, True)}"
        else:
            cell += f", pack {short(r.pack_sha256)}"
    return cell


def row(g: runfolder.Grading, verdicts: dict[str, str] = VERDICTS) -> list[str]:
    """The cells of a run's row: the run as recorded, then the count of each verdict."""
    m, e = g.manifest, g.execution
    agent = e.served_models.get("agent") or []
    cases = f"{len(m.case_ids)} × {m.repeats}"
    if e.status != "completed":
        cases += f", {ENDED[e.status]}"
    counts = Counter(h.verdict for h in g.results.hazards)
    return [
        link(g.run_dir.name, g.run_dir.name),
        day(m),
        ", ".join(code(model) for model in agent) or "none",
        "none" if m.system_prompt_sha256 is None else short(m.system_prompt_sha256),
        pack(m.pack_name, m.pack_version, m.pack_sha256, m.kit_sha256 is not None),
        kit(m),
        cases,
        f"${e.spent_usd:.2f}",
        graded(g),
        *(str(counts[verdict]) for verdict in verdicts),
    ]


def line(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def table(examples: Path = EXAMPLES) -> str:
    """The history table, one row per run, oldest first. A risk not evaluable in any grading
    adds its column to every row, so each row's counts add up to its number of risks."""
    gradings = [read(run) for run in runs(examples)]
    verdicts = dict(VERDICTS)
    if any(h.verdict in NOT_EVALUABLE for g in gradings for h in g.results.hazards):
        verdicts |= NOT_EVALUABLE
    header = [*COLUMNS, *verdicts.values()]
    lines = [line(header), "|" + "---|" * len(header)]
    lines += [line(row(g, verdicts)) for g in gradings]
    return "\n".join(lines)


def comparisons(examples: Path = EXAMPLES) -> str:
    """The line naming each comparison published beside the runs, under examples/comparisons/;
    "" when none is."""
    found = sorted((examples / VERSIONS.COMPARISONS).glob("*.md"))
    if not found:
        return ""
    links = ", ".join(link(p.stem, VERSIONS.COMPARISONS, p.name) for p in found)
    return f"Comparisons of two published gradings, each naming the kit and pack of both: {links}."


def render(text: str, examples: Path = EXAMPLES) -> str:
    """`text` with its history region holding the fresh table, the rest left as it is."""
    if len(PATTERN.findall(text)) != 1:
        raise SystemExit(f"{examples.name}/{README}: no single generated region named {REGION}")
    fresh = table(examples)
    if line := comparisons(examples):
        fresh += f"\n\n{line}"
    return PATTERN.sub(lambda m: f"{m[1]}\n{fresh}\n\n{m[2]}", text)


def main(argv: list[str] | None = None, examples: Path = EXAMPLES) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the table is out of date")
    args = parser.parse_args(argv)
    path = examples / README
    text = path.read_text(encoding="utf-8")
    fresh = render(text, examples)
    if args.check:
        if fresh != text:
            print(
                f"{examples.name}/{README} is out of date: run tools/gen_history.py",
                file=sys.stderr,
            )
            return 1
        return 0
    path.write_text(fresh, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
