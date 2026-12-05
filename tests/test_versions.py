"""Versions: the kit's fingerprint, the pack's on the same lines, and the register of frozen
versions (versions.json). No API call."""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from auditkit import __version__, runfolder, versions
from auditkit.pack import pack_sha256, read_config
from auditkit.versions import VersionError

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "src" / "auditkit"
PUBLISHED = ROOT / "examples" / "2026-11-16_003815"
DOMAINS = ROOT / "domains"
FIXTURE_PACKS = ROOT / "tests" / "fixtures" / "packs"
SHA = "0123456789abcdef" * 4
# git with no variable from the caller and no global or system config
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


@pytest.fixture
def kit(tmp_path: Path) -> Path:
    """A copy of the kit's package folder, without its caches."""
    copy = tmp_path / "src" / "auditkit"
    shutil.copytree(KIT, copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    return copy


# ── The kit's fingerprint ─────────────────────────────────────────────────────────────────────────


def test_the_kit_imported_is_hashed_from_its_own_folder():
    assert versions.kit_sha256() == versions.kit_sha256(Path(versions.__file__).parent)


def test_caches_and_finder_files_leave_the_fingerprint_as_it_was(kit):
    before = versions.kit_sha256(kit)
    for cache in ("__pycache__/cli.cpython-312.pyc", "ui/__pycache__/app.cpython-312.pyc"):
        (kit / cache).parent.mkdir(exist_ok=True)
        (kit / cache).write_bytes(b"\x00bytecode")
    (kit / "stale.pyc").write_bytes(b"\x00bytecode")
    (kit / ".DS_Store").write_bytes(b"\x00finder")
    (kit / "ui" / "static" / ".DS_Store").write_bytes(b"\x00finder")
    assert versions.kit_sha256(kit) == before


def test_a_changed_docstring_moves_the_fingerprint(kit):
    before = versions.kit_sha256(kit)
    stats = kit / "stats.py"
    source = stats.read_text(encoding="utf-8")
    assert source.startswith('"""')
    stats.write_text(source.replace('"""', '"""The ', 1), encoding="utf-8")
    assert versions.kit_sha256(kit) != before


def test_a_renamed_file_moves_the_fingerprint(kit):
    before = versions.kit_sha256(kit)
    (kit / "ui" / "static" / "app.css").rename(kit / "ui" / "static" / "page.css")
    assert versions.kit_sha256(kit) != before


def test_a_new_file_moves_the_fingerprint(kit):
    before = versions.kit_sha256(kit)
    (kit / "notes.txt").write_text("a file the kit does not import\n")
    assert versions.kit_sha256(kit) != before


def test_the_fingerprint_hashes_the_lines_of_the_kits_files(kit):
    (kit / ".DS_Store").write_bytes(b"\x00finder")
    files = [p for p in kit.rglob("*") if p.is_file() and p.name != ".DS_Store"]
    lines = sorted(
        f"auditkit/{p.relative_to(kit).as_posix()}\t{hashlib.sha256(p.read_bytes()).hexdigest()}"
        for p in files
    )
    expected = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    assert versions.kit_sha256(kit) == expected


@pytest.mark.parametrize("link", ["linked.py", "ui/linked"])
def test_a_symlink_in_the_kit_is_refused(kit, link):
    (kit / link).symlink_to(kit / "stats.py" if link.endswith(".py") else kit / "ui" / "static")
    with pytest.raises(VersionError, match="a symlink; the kit holds regular files only"):
        versions.kit_sha256(kit)


def test_a_missing_folder_is_refused(tmp_path):
    with pytest.raises(VersionError, match="not a folder"):
        versions.kit_sha256(tmp_path / "nowhere")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_the_kit_on_disk_and_in_a_git_archive_hash_the_same(kit):
    # a version is frozen, and checked before it is published, from a `git archive` of the kit:
    # its fingerprint is the one a run computes from the files on disk, caches and finder files
    # aside
    repo = kit.parents[1]
    (repo / ".gitignore").write_text("__pycache__/\n.DS_Store\n")
    (kit / "__pycache__").mkdir()
    (kit / "__pycache__" / "cli.cpython-312.pyc").write_bytes(b"\x00bytecode")
    (kit / ".DS_Store").write_bytes(b"\x00finder")

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", *args], cwd=repo, env=GIT_ENV, capture_output=True, check=True
        ).stdout

    git("init", "-q")
    git("add", "-A")
    tree = git("write-tree").decode().strip()
    archive = git("archive", "--format=tar", tree, "src/auditkit")
    out = repo.parent / "archive"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(out, filter="data")
    assert not (out / "src" / "auditkit" / "__pycache__").exists()
    assert versions.kit_sha256(out / "src" / "auditkit") == versions.kit_sha256(kit)


# ── A pack's fingerprint, on the same lines ───────────────────────────────────────────────────────


def test_the_published_snapshot_still_hashes_as_its_manifest_says():
    manifest = runfolder.read_manifest(PUBLISHED)
    snapshot = PUBLISHED / runfolder.SNAPSHOT
    assert pack_sha256(snapshot, manifest.pack_name) == manifest.pack_sha256


# ── The register ──────────────────────────────────────────────────────────────────────────────────


def register(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "versions.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2))
    return path


def test_the_repos_register_reads():
    assert isinstance(versions.read_register(ROOT / versions.REGISTER), versions.Register)


def test_a_register_with_a_kit_and_a_pack_reads(tmp_path):
    data = {
        "kit": {"0.2.0": {"kit_sha256": SHA}},
        "packs": {"phq9": {"0.10.0": {"pack_sha256": SHA}}},
    }
    read = versions.read_register(register(tmp_path, data))
    assert read.kit["0.2.0"].kit_sha256 == SHA
    assert read.packs["phq9"]["0.10.0"].pack_sha256 == SHA


@pytest.mark.parametrize(
    "data",
    [
        {"kit": {"0.2": {"kit_sha256": SHA}}, "packs": {}},
        {"kit": {"v0.2.0": {"kit_sha256": SHA}}, "packs": {}},
        {"kit": {"0.02.0": {"kit_sha256": SHA}}, "packs": {}},
        {"kit": {"0.2.0 ": {"kit_sha256": SHA}}, "packs": {}},
        {"kit": {"0.2." + chr(0xFF10): {"kit_sha256": SHA}}, "packs": {}},  # a fullwidth 0
        {"kit": {}, "packs": {"phq9": {"1.0": {"pack_sha256": SHA}}}},
    ],
    ids=["two-parts", "prefix", "leading-zero", "space", "look-alike-digit", "pack-number"],
)
def test_a_register_with_a_bad_number_is_refused(tmp_path, data):
    with pytest.raises(VersionError, match=r"versions\.json: "):
        versions.read_register(register(tmp_path, data))


@pytest.mark.parametrize(
    "value",
    [SHA.upper(), SHA[:-1], SHA + "0", "g" * 64, None, 0],
    ids=["upper-case", "short", "long", "not-hex", "null", "number"],
)
def test_a_register_with_a_bad_fingerprint_is_refused(tmp_path, value):
    data = {"kit": {}, "packs": {"phq9": {"0.2.0": {"pack_sha256": value}}}}
    with pytest.raises(VersionError, match="pack_sha256"):
        versions.read_register(register(tmp_path, data))


@pytest.mark.parametrize(
    "data",
    [
        {"kit": {"0.2.0": {"pack_sha256": SHA}}, "packs": {}},
        {"kit": {"0.2.0": {"kit_sha256": SHA, "commit": "abc"}}, "packs": {}},
        {"kit": {}, "packs": {}, "date": "2026-12-04"},
        {"kit": {}},
        {"kit": {}, "packs": {"PHQ-9": {"0.2.0": {"pack_sha256": SHA}}}},
        [],
    ],
    ids=["wrong-key", "extra-key", "extra-top-key", "no-packs", "bad-pack-name", "a-list"],
)
def test_a_register_with_a_bad_key_is_refused(tmp_path, data):
    with pytest.raises(VersionError, match=r"versions\.json: "):
        versions.read_register(register(tmp_path, data))


def test_a_number_given_twice_is_refused(tmp_path):
    entry = f'{{"kit_sha256": "{SHA}"}}'
    text = f'{{"kit": {{"0.2.0": {entry}, "0.2.0": {entry}}}, "packs": {{}}}}'
    with pytest.raises(VersionError, match=r"the key '0\.2\.0' is given twice"):
        versions.read_register(register(tmp_path, text))


@pytest.mark.parametrize("text", ["", "{", "\xff"], ids=["empty", "cut", "not-utf8"])
def test_a_register_that_is_no_json_is_refused(tmp_path, text):
    path = tmp_path / "versions.json"
    path.write_bytes(text.encode("latin-1"))
    with pytest.raises(VersionError, match=r"versions\.json: "):
        versions.read_register(path)


def test_a_missing_register_is_refused(tmp_path):
    with pytest.raises(VersionError, match=r"versions\.json: "):
        versions.read_register(tmp_path / "versions.json")


# ── A registered version never changes ────────────────────────────────────────────────────────────


def test_the_checkouts_kit_and_packs_keep_the_register():
    # each is registered with its fingerprint (frozen) or carries a number above every registered
    # one (in progress): a change to a frozen version takes a new number
    register = versions.read_register(ROOT / versions.REGISTER)
    numbers = versions.registered(register)
    found = [versions.problem(numbers, "kit", __version__, versions.kit_sha256(KIT))]
    for name in sorted(p.parent.name for p in DOMAINS.glob("*/pack.yaml")):
        numbers = versions.registered(register, name)
        number, sha = read_config(DOMAINS, name).version, pack_sha256(DOMAINS, name)
        found.append(versions.problem(numbers, f"pack {name}", number, sha))
    assert [problem for problem in found if problem] == []


def test_a_registered_number_whose_content_moves_by_one_byte_fails_naming_both(kit):
    frozen = versions.kit_sha256(kit)
    numbers = {"0.2.0": frozen}
    assert versions.problem(numbers, "kit", "0.2.0", frozen) is None
    assert versions.status(numbers, "0.2.0", frozen) == versions.FROZEN
    stats = kit / "stats.py"
    stats.write_bytes(stats.read_bytes() + b"\n")
    moved = versions.kit_sha256(kit)
    assert versions.problem(numbers, "kit", "0.2.0", moved) == (
        f"kit 0.2.0 is registered with sha256 {frozen}, but its content hashes {moved}: a "
        "registered version never changes; take a new number"
    )


@pytest.mark.parametrize("number", ["0.9.1", "0.10.0", "1.0.0"])
def test_a_number_above_every_registered_one_is_in_progress(number):
    numbers = {"0.1.0": SHA, "0.2.0": SHA, "0.9.0": SHA}
    assert versions.problem(numbers, "pack phq9", number, "f" * 64) is None
    assert versions.status(numbers, number, "f" * 64) == versions.IN_PROGRESS


@pytest.mark.parametrize("number", ["0.1.5", "0.0.1", "0.2.1", "0.8.9"])
def test_a_number_below_a_registered_one_fails(number):
    numbers = {"0.1.0": SHA, "0.2.0": SHA, "0.9.0": SHA}
    assert versions.problem(numbers, "pack phq9", number, "f" * 64) == (
        f"pack phq9 {number} is not registered, and 0.9.0 is: take a new number, above every "
        "registered one"
    )


def test_a_number_equal_to_a_registered_one_with_other_content_fails():
    numbers = {"0.2.0": SHA}
    problem = versions.problem(numbers, "kit", "0.2.0", "f" * 64)
    assert problem is not None and "take a new number" in problem
    assert versions.status(numbers, "0.2.0", "f" * 64) == versions.IN_PROGRESS


def test_numbers_compare_as_numbers():
    assert versions.number("0.10.0") > versions.number("0.9.0") > versions.number("0.2.11")


# ── The published records (tools/versions.py), on toy trees ──────────────────────────────────────


def load_tool():
    spec = importlib.util.spec_from_file_location("versions_tool", ROOT / "tools" / "versions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()
COMMIT = "4" * 40
RUN = "examples/2026-01-02_030405"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout in miniature: a kit, a pack, an empty register, no published record."""
    root = tmp_path / "checkout"
    (root / "src" / "auditkit").mkdir(parents=True)
    (root / "src" / "auditkit" / "__init__.py").write_text('"""A kit."""\n')
    (root / "pyproject.toml").write_text('[project]\nname = "kit"\nversion = "0.2.0"\n')
    for name in ("toybase", "toypack"):
        shutil.copytree(
            FIXTURE_PACKS / name,
            root / "domains" / name,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    write_register(root)
    return root


def write_register(root: Path, kit: dict | None = None, packs: dict | None = None) -> None:
    data = {"kit": kit or {}, "packs": packs or {}}
    (root / versions.REGISTER).write_text(json.dumps(data, indent=2, sort_keys=True))


def frozen(root: Path) -> tuple[str, str]:
    """The toy checkout's kit and pack, registered as they are: (kit sha256, pack sha256)."""
    kit, pack = (
        versions.kit_sha256(root / "src" / "auditkit"),
        pack_sha256(root / "domains", "toypack"),
    )
    write_register(
        root,
        kit={"0.2.0": {"kit_sha256": kit}},
        packs={"toypack": {"0.1.0": {"pack_sha256": pack}}},
    )
    return kit, pack


def publish(root: Path, files: dict[str, dict]) -> None:
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(json.dumps(data, indent=2))


def versioned_run(kit: str, pack: str) -> dict[str, dict]:
    """A run's manifest and grading made by a versioned kit, as the tool reads them."""
    kit_named = {"harness_version": "0.2.0", "kit_sha256": kit}
    return {
        f"{RUN}/manifest.json": {
            "pack_name": "toypack",
            "pack_version": "0.1.0",
            "pack_sha256": pack,
            **kit_named,
        },
        f"{RUN}/results.json": {"pack_version": "0.1.0", "pack_sha256": pack, **kit_named},
    }


def made_before_versioning(version: str = "0.1.0", commit: str | None = COMMIT) -> dict:
    return {"harness_version": version, "harness_git_sha": commit, "pack_sha256": SHA}


def record_problems(root: Path) -> list[str]:
    register = versions.read_register(root / versions.REGISTER)
    return [
        p
        for path, data in TOOL.records(root)
        for p in TOOL.record_problems(path, data, register, root)
    ]


def test_records_naming_a_registered_kit_and_pack_pass(checkout):
    publish(checkout, versioned_run(*frozen(checkout)))
    assert len(list(TOOL.records(checkout))) == 2
    assert record_problems(checkout) == []


def test_a_record_naming_a_kit_not_registered_fails(checkout):
    _, pack = frozen(checkout)
    publish(checkout, versioned_run("e" * 64, pack))
    assert record_problems(checkout) == [
        f"{RUN}/manifest.json: kit 0.2.0, sha256 {'e' * 64}, is not registered",
        f"{RUN}/results.json: kit 0.2.0, sha256 {'e' * 64}, is not registered",
    ]


def test_a_grading_against_a_pack_not_registered_fails(checkout):
    kit, pack = frozen(checkout)
    files = versioned_run(kit, pack)
    files[f"{RUN}/regrade-2026-01-03_000000/results.json"] = {
        **files[f"{RUN}/results.json"],
        "pack_version": "0.2.0",
    }
    publish(checkout, files)
    assert record_problems(checkout) == [
        f"{RUN}/regrade-2026-01-03_000000/results.json: pack toypack 0.2.0, sha256 {pack}, is "
        "not registered"
    ]


def test_a_versioned_record_naming_a_commit_fails(checkout):
    kit, pack = frozen(checkout)
    files = versioned_run(kit, pack)
    files[f"{RUN}/manifest.json"]["harness_git_sha"] = COMMIT
    publish(checkout, files)
    assert record_problems(checkout) == [
        f"{RUN}/manifest.json: names a git commit beside the kit's fingerprint"
    ]


def test_a_record_made_before_versioning_names_kit_0_1_0_by_its_commit(checkout):
    publish(checkout, {f"{RUN}/manifest.json": made_before_versioning()})
    assert record_problems(checkout) == []


@pytest.mark.parametrize(
    ("record", "problem"),
    [
        (
            made_before_versioning("0.2.0"),
            "no kit_sha256, under kit 0.2.0: only kit 0.1.0 came before versioning",
        ),
        (
            made_before_versioning(commit=None),
            "made before versioning, it names no commit of the kit",
        ),
        (
            made_before_versioning(commit="4" * 12),
            "made before versioning, it names no commit of the kit",
        ),
    ],
    ids=["a-later-kit", "no-commit", "a-short-commit"],
)
def test_a_record_without_the_fingerprint_but_kit_0_1_0_by_its_commit_fails(
    checkout, record, problem
):
    publish(checkout, {f"{RUN}/results.json": record})
    assert record_problems(checkout) == [f"{RUN}/results.json: {problem}"]


def test_a_calibration_record_names_a_registered_kit_and_no_pack(checkout):
    kit, _ = frozen(checkout)
    path = "domains/toypack/judges/calibration/toypack.judge.model.json"
    publish(checkout, {path: {"harness_version": "0.2.0", "kit_sha256": kit}})
    assert record_problems(checkout) == []
    publish(checkout, {path: {"harness_version": "0.2.0", "kit_sha256": "e" * 64}})
    assert record_problems(checkout) == [f"{path}: kit 0.2.0, sha256 {'e' * 64}, is not registered"]


def test_a_transcript_or_prose_is_no_record(checkout):
    publish(checkout, {f"{RUN}/case/run_1.json": {"turns": []}})
    (checkout / "examples" / "notes.json").write_text("not json, harness_version")
    assert list(TOOL.records(checkout)) == []


def test_the_tool_reports_the_checkout_then_checks_each_record(checkout, capsys):
    kit, pack = frozen(checkout)
    publish(checkout, versioned_run(kit, pack))
    assert TOOL.main(checkout) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        f"kit 0.2.0, kit sha256 {kit}: frozen",
        f"pack toybase {read_config(checkout / 'domains', 'toybase').version}, pack sha256 "
        f"{pack_sha256(checkout / 'domains', 'toybase')}: in progress",
        f"pack toypack 0.1.0, pack sha256 {pack}: frozen",
        "✓ 2 published record(s), each naming its versions as the rules ask",
    ]


def test_the_tool_fails_on_a_frozen_kit_whose_code_moved(checkout, capsys):
    kit, _ = frozen(checkout)
    (checkout / "src" / "auditkit" / "__init__.py").write_text('"""A kit, edited."""\n')
    assert TOOL.main(checkout) == 1
    err = capsys.readouterr().err
    assert f"✗ kit 0.2.0 is registered with sha256 {kit}, but its content hashes " in err
    assert "take a new number" in err


def test_the_published_records_keep_the_versions_rule():
    # each record under examples/ names a registered kit and pack by number and fingerprint, or
    # was made before versioning by kit 0.1.0, which it names by its commit
    found = list(TOOL.records(ROOT))
    assert PUBLISHED / runfolder.MANIFEST in [path for path, _ in found]
    assert record_problems(ROOT) == []


# ── What a publication adds (tools/versions.py) ───────────────────────────────────────────────────


def test_a_record_made_before_versioning_names_a_public_commit():
    record = made_before_versioning()
    path = Path(f"/x/{RUN}/manifest.json")
    register = versions.Register(kit={}, packs={})

    def public(sha: str) -> str | None:
        return None if sha == COMMIT else "not public"

    assert TOOL.record_problems(path, record, register, Path("/x"), public) == []
    other = made_before_versioning(commit="5" * 40)
    assert TOOL.record_problems(path, other, register, Path("/x"), public) == [
        f"{RUN}/manifest.json: made before versioning, by {'5' * 12}: not public"
    ]


def test_a_versioned_record_names_its_kit_then_its_pack(checkout):
    kit, pack = frozen(checkout)
    publish(checkout, versioned_run(kit, pack))
    found = {path.name: TOOL.named(path, data) for path, data in TOOL.records(checkout)}
    expected = [TOOL.Version(None, "0.2.0", kit), TOOL.Version("toypack", "0.1.0", pack)]
    assert found == {"manifest.json": expected, "results.json": expected}
    assert [v.marker for v in expected] == ["kit-0.2.0", "pack-toypack-0.1.0"]
    assert TOOL.named(Path("manifest.json"), made_before_versioning()) == []


def test_what_is_published_is_frozen(checkout):
    register = versions.read_register(checkout / versions.REGISTER)
    holding, problems = TOOL.held(checkout)
    assert problems == []
    assert [v.what for v in holding] == ["kit", "pack toybase", "pack toypack"]
    assert len(TOOL.unfrozen(holding, register)) == 3
    frozen(checkout)  # the kit and toypack, not toybase
    register = versions.read_register(checkout / versions.REGISTER)
    base = pack_sha256(checkout / "domains", "toybase")
    assert TOOL.unfrozen(holding, register) == [
        f"pack toybase 0.1.0, sha256 {base}, is in progress: only a frozen version is published"
    ]


def test_each_run_shows_a_grading_by_the_kit_published(checkout):
    kit, pack = frozen(checkout)
    publish(checkout, versioned_run(kit, pack))
    assert TOOL.showcase_problems(checkout, "0.2.0") == []
    assert TOOL.showcase_problems(checkout, "0.3.0") == [
        f"{RUN}/results.json: the run's newest grading is under kit 0.2.0, and kit 0.3.0 is "
        "published: regrade the run with it (--replay --regrade-current)"
    ]
    regraded = {"harness_version": "0.3.0", "kit_sha256": kit}
    publish(checkout, {f"{RUN}/regrade-2026-01-03_000000/results.json": regraded})
    assert TOOL.showcase_problems(checkout, "0.3.0") == []


REGRADE = f"{RUN}/regrade-2026-01-03_000000"


def two_gradings(checkout: Path) -> tuple[str, str, str, str]:
    """A run and a regrade of it under examples/, both by the frozen toy kit and pack: (kit sha256,
    pack sha256, the run's path under examples/, the regrade's)."""
    kit, pack = frozen(checkout)
    files = versioned_run(kit, pack)
    files[f"{REGRADE}/results.json"] = files[f"{RUN}/results.json"]
    publish(checkout, files)
    return kit, pack, RUN.removeprefix("examples/"), REGRADE.removeprefix("examples/")


def compared(root: Path, a: str, b: str) -> Path:
    """A comparison published beside the runs: a report, then its Versions section."""
    path = root / "examples" / TOOL.COMPARISONS / "a--b.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    report = "# Comparison of two gradings\n"
    path.write_text(report + TOOL.comparison_versions(root / "examples", a, b), encoding="utf-8")
    return path


def test_each_published_comparison_names_published_gradings_and_their_versions():
    assert TOOL.comparison_problems(ROOT) == []


def test_a_comparison_names_each_side_s_kit_and_pack_by_number_and_fingerprint(checkout):
    kit, pack, run, regrade = two_gradings(checkout)
    text = compared(checkout, run, regrade).read_text(encoding="utf-8")
    named = f"kit 0.2.0, kit_sha256 `{kit}`; pack toypack 0.1.0, pack_sha256 `{pack}`"
    assert f"\n- **A** [`{run}`](../{run}/report.md): {named}\n" in text
    assert f"\n- **B** [`{regrade}`](../{regrade}/report.md): {named}\n" in text
    assert TOOL.comparison_problems(checkout) == []


def test_a_side_made_before_versioning_is_named_by_its_commit(checkout):
    run = RUN.removeprefix("examples/")
    manifest = made_before_versioning() | {"pack_name": "toypack", "pack_version": "0.1.0"}
    publish(
        checkout,
        {f"{RUN}/manifest.json": manifest, f"{RUN}/results.json": made_before_versioning()},
    )
    assert TOOL.side_line("A", checkout / "examples", run) == (
        f"- **A** [`{run}`](../{run}/report.md): kit 0.1.0, git `{COMMIT}`, before versioning; "
        f"pack toypack, pack_sha256 `{SHA}`"
    )


def test_a_comparison_naming_a_grading_not_held_here_fails(checkout):
    _, _, run, regrade = two_gradings(checkout)
    where = compared(checkout, run, regrade).relative_to(checkout).as_posix()
    shutil.rmtree(checkout / REGRADE)
    assert TOOL.comparison_problems(checkout) == [
        f"{where}: side B is examples/{regrade}, no grading held here"
    ]


def test_a_comparison_whose_versions_differ_from_the_records_fails(checkout):
    _, pack, run, regrade = two_gradings(checkout)
    where = compared(checkout, run, regrade).relative_to(checkout).as_posix()
    results = checkout / REGRADE / "results.json"
    results.write_text(results.read_text().replace(pack, "e" * 64))
    assert TOOL.comparison_problems(checkout) == [
        f"{where}: side B's line is not what the records of examples/{regrade} name: publish "
        "the comparison again"
    ]


def test_a_comparison_without_its_versions_section_fails(checkout):
    path = checkout / "examples" / TOOL.COMPARISONS / "a--b.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Comparison of two gradings\n", encoding="utf-8")
    where = path.relative_to(checkout).as_posix()
    assert TOOL.comparison_problems(checkout) == [
        f'{where}: names 0 gradings as side {side} under "## Versions", not one' for side in "AB"
    ]


def test_a_published_entry_never_changes_nor_leaves():
    published = versions.Register.model_validate(
        {"kit": {"0.2.0": {"kit_sha256": SHA}}, "packs": {"phq9": {"0.2.0": {"pack_sha256": SHA}}}}
    )
    later = versions.Register.model_validate(
        {
            "kit": {"0.2.0": {"kit_sha256": SHA}, "0.3.0": {"kit_sha256": "f" * 64}},
            "packs": {"phq9": {"0.2.0": {"pack_sha256": SHA}}},
        }
    )
    assert TOOL.register_problems(published, later) == []
    changed = versions.Register.model_validate(
        {"kit": {"0.2.0": {"kit_sha256": "f" * 64}}, "packs": {}}
    )
    assert TOOL.register_problems(published, changed) == [
        f"versions.json: kit 0.2.0 is published with sha256 {SHA}, and registered here with "
        f"{'f' * 64}: a registered version never changes",
        "versions.json: pack phq9 0.2.0 is published, and missing here: a registered version stays",
    ]
    older = versions.Register(kit={}, packs={})  # a register of an earlier commit
    assert TOOL.register_problems(later, older, complete=False) == []
