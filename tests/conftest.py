"""Fixtures shared by the kit's own tests."""

from collections.abc import Callable

import pytest

from auditkit import versions

KIT_SHA256 = "c0" * 32


@pytest.fixture
def kit_code(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], str]:
    """The records a test makes name the kit by `KIT_SHA256`, whatever the checkout holds; call
    the fixture's value with another fingerprint to change the kit's code in the middle of a
    test. A folder given to `versions.kit_sha256` is still hashed."""
    real = versions.kit_sha256

    def pin(sha256: str = KIT_SHA256) -> str:
        def kit_sha256(package=None):
            return sha256 if package is None else real(package)

        monkeypatch.setattr(versions, "kit_sha256", kit_sha256)
        return sha256

    pin()
    return pin
