"""A version of the kit or of a pack: a number and the fingerprint of its content.

A fingerprint is the sha256 of the sorted lines `<path>\\t<sha256 of the file's bytes>`, one per
file, joined by newlines. The kit's (`kit_sha256`) covers every file of the package folder, each
path written `auditkit/<path>`; a pack's (`pack_sha256`, pack.py) the files of the pack and of the
packs it depends on. Bytes as stored: a docstring, a comment or a static file of the local page
counts, so a number names one text. Caches (`__pycache__/`, `*.pyc`) and `.DS_Store` are left out;
a symlink is refused, as its target could change without changing the fingerprint.

The register, `versions.json` at the repository root, lists each frozen version with its
fingerprint: `{"kit": {"0.2.0": {"kit_sha256": …}}, "packs": {"phq9": {"0.2.0": {"pack_sha256":
…}}}}`. A registered number names that content and no other, and a number not registered comes
after every registered one: a version is frozen (registered with its content) or in progress
(the next number, not registered yet); the first change after a freeze takes a new number.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from auditkit.schema import PackName, Strict

KIT = "auditkit"  # the first part of each path the kit's fingerprint hashes
REGISTER = "versions.json"
SKIPPED_DIRS = {"__pycache__"}
SKIPPED_FILES = {".DS_Store"}
SKIPPED_SUFFIXES = (".pyc",)

# x.y.z, no leading zero; [0-9], not \d, which also matches look-alike digits
Number = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class VersionError(Exception):
    """A fingerprint cannot be computed, or the register does not read. The message names the
    file."""


class KitVersion(Strict):
    kit_sha256: Sha256


class PackVersion(Strict):
    pack_sha256: Sha256


class Register(Strict):  # versions.json
    kit: dict[Number, KitVersion]
    packs: dict[PackName, dict[Number, PackVersion]]


def fingerprint(files: Iterable[tuple[str, bytes]]) -> str:
    """sha256 over the sorted lines "<path>\\t<sha256 of the bytes>" of `files` (path, bytes),
    joined by newlines. Reads bytes only: no file is parsed."""
    lines = sorted(f"{path}\t{hashlib.sha256(data).hexdigest()}" for path, data in files)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def kit_files(package: Path) -> list[Path]:
    """The files of the kit's package folder that its fingerprint covers. A symlink is an error:
    its target could change without changing the fingerprint."""
    found: list[Path] = []
    for root, dirs, files in os.walk(package):
        here = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        kept = [f for f in files if f not in SKIPPED_FILES and not f.endswith(SKIPPED_SUFFIXES)]
        for entry in (*dirs, *kept):
            if (here / entry).is_symlink():
                raise VersionError(f"{here / entry}: a symlink; the kit holds regular files only")
        found += [here / f for f in kept]
    return sorted(found)


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as e:
        raise VersionError(f"{path}: {e.strerror or e}") from e


def kit_sha256(package: Path | None = None) -> str:
    """The kit's fingerprint. `package` is its package folder: `src/auditkit`, or that folder in a
    `git archive` of it; None, the folder this kit was imported from, hashed once per process."""
    if package is None:
        return _imported_kit_sha256()
    package = Path(package)
    if not package.is_dir():
        raise VersionError(f"{package}: not a folder")
    return fingerprint(
        (f"{KIT}/{path.relative_to(package).as_posix()}", _read(path))
        for path in kit_files(package)
    )


@functools.cache
def _imported_kit_sha256() -> str:
    return kit_sha256(Path(__file__).resolve().parent)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object, refused when a key repeats: the second would hide the first."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"the key {key!r} is given twice")
        out[key] = value
    return out


def read_register(path: Path) -> Register:
    """The register at `path`, validated: x.y.z numbers, pack names, 64 lower-case hex digits,
    no other key, none twice."""
    try:
        data = json.loads(Path(path).read_bytes(), object_pairs_hook=_unique_keys)
        return Register.model_validate(data)
    except OSError as e:
        raise VersionError(f"{path}: {e.strerror or e}") from e
    except ValueError as e:  # bad JSON or UTF-8, a key given twice, a model error
        raise VersionError(f"{path}: {e}") from e


def load_register(path: Path = Path(REGISTER)) -> Register:
    """The register at `path` (by default `./versions.json`, found as `domains/` and `runs/` are);
    an empty one where there is none: nothing is frozen there."""
    if not Path(path).exists():
        return Register(kit={}, packs={})
    return read_register(path)


FROZEN, IN_PROGRESS = "frozen", "in progress"


def number(version: str) -> tuple[int, ...]:
    """A version number as numbers, to compare: 0.10.0 comes after 0.9.0."""
    return tuple(int(part) for part in version.split("."))


def registered(register: Register, pack: str | None = None) -> dict[str, str]:
    """The kit's registered numbers, or `pack`'s, each with its fingerprint."""
    if pack is None:
        return {n: v.kit_sha256 for n, v in register.kit.items()}
    return {n: v.pack_sha256 for n, v in register.packs.get(pack, {}).items()}


def problem(numbers: Mapping[str, str], what: str, version: str, sha256: str) -> str | None:
    """How `what` (the kit, or a pack) at `version`, its content hashing `sha256`, breaks the
    register, whose `numbers` are its registered numbers with their fingerprints: a registered
    number names one content, and a number not registered comes after every registered one.
    None when it keeps the rule."""
    if version in numbers:
        if numbers[version] == sha256:
            return None
        return (
            f"{what} {version} is registered with sha256 {numbers[version]}, but its content "
            f"hashes {sha256}: a registered version never changes; take a new number"
        )
    if higher := [n for n in numbers if number(n) > number(version)]:
        top = max(higher, key=number)
        return (
            f"{what} {version} is not registered, and {top} is: take a new number, above "
            "every registered one"
        )
    return None


def status(numbers: Mapping[str, str], version: str, sha256: str) -> str:
    """Frozen: `version` is registered with this content; else in progress."""
    return FROZEN if numbers.get(version) == sha256 else IN_PROGRESS
