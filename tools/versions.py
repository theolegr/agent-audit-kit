"""Checks the versions of the kit and of the packs against the register, versions.json: the ones
this checkout holds, and the ones the published records name.

A version is a number and the fingerprint of its content (src/auditkit/versions.py). The tool
prints the kit's number and fingerprint, then each pack's under domains/, each frozen (registered
with that content) or in progress. Then it reads every published record: each JSON file holding
`harness_version` under examples/ and domains/*/judges/calibration/.

- A record that names the kit's fingerprint (`kit_sha256`) names a registered kit, by number and
  fingerprint, and no git commit; a run's manifest or grading also a registered pack, by name,
  number and `pack_sha256`.
- A record without it was made before versioning, by kit 0.1.0, which it names by its git
  commit (`harness_git_sha`).

Exit 0 when the checkout and every record keep these rules; 1 otherwise, each problem named.
Run from the repository root:

    uv run python tools/versions.py

A publication of the checkout keeps three more rules, which its own check applies from here:
every version it holds is frozen (`unfrozen`); each published run's newest grading is under the
kit it publishes, so its results replay with the code beside them (`showcase_problems`); and an
entry of the register, once published, never changes nor leaves it (`register_problems`). Each
frozen version it publishes is marked in the public history by a tag named after it (`marker`,
`kit-0.2.0`, `pack-phq9-0.2.0`).

A comparison published beside the runs, examples/comparisons/<A>--<B>.md, is the report `eval
--compare` wrote between two published gradings, then a Versions section naming each, A and B,
by its path under examples/, with the kit and the pack its records name (`comparison_versions`):
each side a grading the checkout holds, its line as its records give it (`comparison_problems`).
"""

import json
import re
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from auditkit import runfolder, versions
from auditkit.pack import PackError, pack_sha256, read_config

ROOT = Path(__file__).resolve().parents[1]
BEFORE_VERSIONING = "0.1.0"  # the last kit whose records name a git commit
COMMIT = re.compile(r"[0-9a-f]{40}")
COMPARISONS = "comparisons"  # examples/comparisons/: the comparisons published beside the runs
VERSIONS_HEADING = "## Versions"  # a published comparison's last section
SIDE = re.compile(r"- \*\*([AB])\*\* \[`([^`\n]+)`\]")  # a side's line there: its grading


@dataclass(frozen=True)
class Version:
    """A version of the kit (`pack` None) or of a pack: its number and its fingerprint."""

    pack: str | None
    number: str
    sha256: str

    @property
    def what(self) -> str:
        return "kit" if self.pack is None else f"pack {self.pack}"

    @property
    def marker(self) -> str:
        """The tag that marks it in the public history: kit-0.2.0, pack-phq9-0.2.0."""
        return f"kit-{self.number}" if self.pack is None else f"pack-{self.pack}-{self.number}"


def records(root: Path) -> Iterator[tuple[Path, dict]]:
    """Each published record under `root`, with its JSON: a file holding harness_version."""
    calibrations = root.glob("domains/*/judges/calibration/*.json")
    for path in sorted([*(root / "examples").rglob("*.json"), *calibrations]):
        text = path.read_bytes()
        if b'"harness_version"' not in text:  # a transcript, say: read no further
            continue
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            yield path, {}  # it names harness_version, but reads as no record
        elif "harness_version" in data:
            yield path, data


def pack_named(path: Path, data: dict) -> tuple[str, str | None, str | None] | None:
    """The pack a record names, (name, number, pack_sha256): a run's manifest names its own, a
    grading its run's name with the number and fingerprint it graded against; None for any other
    record (a judge's calibration lives in its pack)."""
    if path.name == runfolder.MANIFEST:
        return data.get("pack_name"), data.get("pack_version"), data.get("pack_sha256")
    if path.name != runfolder.RESULTS:
        return None
    try:
        run = runfolder.grading_run_dir(path.parent)
        name = json.loads((run / runfolder.MANIFEST).read_bytes()).get("pack_name")
    except (runfolder.NotAGrading, OSError, ValueError, AttributeError):
        name = None
    return name, data.get("pack_version"), data.get("pack_sha256")


def named(path: Path, data: dict) -> list[Version]:
    """The versions a record names by number and fingerprint: its kit, then, for a run's manifest
    or a grading, its pack. None for a record made before versioning."""
    if data.get("kit_sha256") is None:
        return []
    found = [Version(None, data.get("harness_version"), data["kit_sha256"])]
    if (pack := pack_named(path, data)) is not None:
        found.append(Version(*pack))
    return found


def record_problems(
    path: Path,
    data: dict,
    register: versions.Register,
    root: Path,
    public: Callable[[str], str | None] | None = None,
) -> list[str]:
    """How one record breaks the rules. `public`, when given, says why the commit a record made
    before versioning names is not one a reader can check out (None when it is)."""
    where = path.relative_to(root).as_posix()
    if not data:
        return [f"{where}: names harness_version but does not read as a JSON object"]
    kit, version = data.get("kit_sha256"), data.get("harness_version")
    if kit is None:
        found = []
        if version != BEFORE_VERSIONING:
            found.append(
                f"{where}: no kit_sha256, under kit {version}: only kit {BEFORE_VERSIONING} "
                "came before versioning"
            )
        commit = data.get("harness_git_sha")
        if not COMMIT.fullmatch(str(commit)):
            found.append(f"{where}: made before versioning, it names no commit of the kit")
        elif public is not None and (why := public(commit)):
            found.append(f"{where}: made before versioning, by {commit[:12]}: {why}")
        return found
    found = []
    numbers = versions.registered(register)
    if numbers.get(version) != kit:
        found.append(f"{where}: kit {version}, sha256 {kit}, is not registered")
    if "harness_git_sha" in data or "harness_git_dirty" in data:
        found.append(f"{where}: names a git commit beside the kit's fingerprint")
    if (pack := pack_named(path, data)) is not None:
        name, number, sha = pack
        if name is None or versions.registered(register, name).get(number) != sha:
            found.append(f"{where}: pack {name} {number}, sha256 {sha}, is not registered")
    return found


def held(root: Path) -> tuple[list[Version], list[str]]:
    """The kit and each pack under domains/ as the checkout at `root` holds them, and what could
    not be read."""
    found: list[Version] = []
    problems: list[str] = []
    try:
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        number = str(project["version"])
        found.append(Version(None, number, versions.kit_sha256(root / "src" / "auditkit")))
    except (OSError, ValueError, KeyError, TypeError) as e:
        problems.append(f"pyproject.toml: no version of the kit ({e})")
    except versions.VersionError as e:
        problems.append(str(e))
    domains = root / "domains"
    for folder in sorted(p.parent for p in domains.glob("*/pack.yaml")):
        try:
            number = read_config(domains, folder.name).version
            found.append(Version(folder.name, number, pack_sha256(domains, folder.name)))
        except PackError as e:
            problems.append(str(e))
    return found, problems


def checkout(root: Path, register: versions.Register) -> tuple[list[str], list[str]]:
    """The checkout's kit and packs, one line each, and how they break the register."""
    lines, found = [], []
    holding, found = held(root)
    for v in holding:
        numbers = versions.registered(register, v.pack)
        kind = "kit" if v.pack is None else "pack"
        state = versions.status(numbers, v.number, v.sha256)
        lines.append(f"{v.what} {v.number}, {kind} sha256 {v.sha256}: {state}")
        if problem := versions.problem(numbers, v.what, v.number, v.sha256):
            found.append(problem)
    return lines, found


def unfrozen(holding: list[Version], register: versions.Register) -> list[str]:
    """Each version held that the register does not hold frozen, with its content: a published
    kit or pack is a frozen one."""
    found = []
    for v in holding:
        numbers = versions.registered(register, v.pack)
        if versions.status(numbers, v.number, v.sha256) == versions.FROZEN:
            continue
        found.append(
            versions.problem(numbers, v.what, v.number, v.sha256)
            or f"{v.what} {v.number}, sha256 {v.sha256}, is in progress: only a frozen version "
            "is published"
        )
    return found


def newest_grading(run: Path) -> Path:
    """The folder of the grading a run is shown by: its newest regrade, else the run itself."""
    regrades = sorted(p.parent for p in run.glob(f"{runfolder.REGRADE}*/{runfolder.RESULTS}"))
    return regrades[-1] if regrades else run


def showcase_problems(root: Path, number: str) -> list[str]:
    """Each run under examples/ whose newest grading is not under the kit `number`, the one
    published beside it: the results shown replay with the code that holds them."""
    found = []
    for run in sorted(p.parent for p in (root / "examples").glob(f"*/{runfolder.MANIFEST}")):
        path = newest_grading(run) / runfolder.RESULTS
        where = path.relative_to(root).as_posix()
        try:
            version = json.loads(path.read_bytes()).get("harness_version")
        except (OSError, ValueError, AttributeError):
            found.append(f"{where}: the run's newest grading does not read")
            continue
        if version != number:
            found.append(
                f"{where}: the run's newest grading is under kit {version}, and kit {number} is "
                "published: regrade the run with it (--replay --regrade-current)"
            )
    return found


def register_problems(
    published: versions.Register, register: versions.Register, complete: bool = True
) -> list[str]:
    """How `register` breaks `published`, the register already published: an entry, once
    published, never changes, nor leaves (unless `complete` is False: an older register may lack
    the later entries)."""
    found = []
    for pack in [None, *sorted(published.packs)]:
        before, now = versions.registered(published, pack), versions.registered(register, pack)
        what = "kit" if pack is None else f"pack {pack}"
        for number in sorted(before, key=versions.number):
            if number not in now:
                if complete:
                    found.append(
                        f"{versions.REGISTER}: {what} {number} is published, and missing here: "
                        "a registered version stays"
                    )
            elif now[number] != before[number]:
                found.append(
                    f"{versions.REGISTER}: {what} {number} is published with sha256 "
                    f"{before[number]}, and registered here with {now[number]}: a registered "
                    "version never changes"
                )
    return found


def side_versions(examples: Path, grading: str) -> str:
    """A published grading's kit and pack, as its records name them: the kit's number and
    fingerprint (its commit, before versioning), the pack's name, number and fingerprint (its name
    and fingerprint when the grading names no number). ValueError when a record does not read."""
    folder = examples / grading
    try:
        results = json.loads((folder / runfolder.RESULTS).read_bytes())
        run = runfolder.grading_run_dir(folder)
        manifest = json.loads((run / runfolder.MANIFEST).read_bytes())
        if not isinstance(results, dict) or not isinstance(manifest, dict):
            raise ValueError("not a JSON object")
    except (runfolder.NotAGrading, OSError, ValueError) as e:
        raise ValueError(f"examples/{grading}: its records do not read ({e})") from e
    number = results.get("harness_version")
    if (kit := results.get("kit_sha256")) is not None:
        kit_named = f"kit {number}, kit_sha256 `{kit}`"
    else:
        kit_named = f"kit {number}, git `{results.get('harness_git_sha')}`, before versioning"
    pack = " ".join(str(p) for p in (manifest.get("pack_name"), results.get("pack_version")) if p)
    return f"{kit_named}; pack {pack}, pack_sha256 `{results.get('pack_sha256')}`"


def side_line(label: str, examples: Path, grading: str) -> str:
    """A side's line in a published comparison: its grading, by its path under examples/, linked
    to its report, then its versions."""
    link = f"[`{grading}`](../{grading}/{runfolder.REPORT})"
    return f"- **{label}** {link}: {side_versions(examples, grading)}"


def comparison_versions(examples: Path, a: str, b: str) -> str:
    """The section a published comparison ends with, after the report `eval --compare` wrote: the
    two gradings compared, A and B, each with the kit and pack its records name."""
    return "\n".join(
        [
            "",
            VERSIONS_HEADING,
            "",
            "Each side's grading, then the kit and the pack its records name. versions.json lists "
            "each frozen version with its fingerprint.",
            "",
            side_line("A", examples, a),
            side_line("B", examples, b),
            "",
        ]
    )


def comparison_problems(root: Path) -> list[str]:
    """How each comparison published under examples/comparisons/ breaks its rule: its Versions
    section names two gradings, A and B, by their path under examples/, each one held here (its
    results.json and its run's manifest.json), each line as their records give it."""
    examples = root / "examples"
    found = []
    for path in sorted((examples / COMPARISONS).glob("*.md")):
        where = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            found.append(f"{where}: does not read as UTF-8")
            continue
        section = text.partition(f"\n{VERSIONS_HEADING}\n")[2]
        lines = [(m[1], m[2], line) for line in section.splitlines() if (m := SIDE.match(line))]
        for label in "AB":
            named = [(grading, line) for side, grading, line in lines if side == label]
            if len(named) != 1:
                found.append(
                    f"{where}: names {len(named)} gradings as side {label} under "
                    f'"{VERSIONS_HEADING}", not one'
                )
                continue
            grading, line = named[0]
            folder = (examples / grading).resolve()
            try:
                if examples.resolve() not in folder.parents:
                    raise ValueError("not under examples/")
                expected = side_line(label, examples, grading)
            except ValueError:
                found.append(f"{where}: side {label} is examples/{grading}, no grading held here")
                continue
            if line != expected:
                found.append(
                    f"{where}: side {label}'s line is not what the records of examples/{grading} "
                    "name: publish the comparison again"
                )
    return found


def main(root: Path = ROOT) -> int:
    try:
        register = versions.read_register(root / versions.REGISTER)
    except versions.VersionError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    lines, found = checkout(root, register)
    print("\n".join(lines), flush=True)
    found_records = list(records(root))
    for path, data in found_records:
        found += record_problems(path, data, register, root)
    found += comparison_problems(root)
    for problem in found:
        print(f"✗ {problem}", file=sys.stderr)
    if not found:
        print(
            f"✓ {len(found_records)} published record(s), each naming its versions as the rules ask"
        )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
