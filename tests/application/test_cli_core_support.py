"""The CLI's support status for a Brain follows its two declared thresholds."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

CLI_ROOT = Path(__file__).resolve().parents[2] / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

from _version_contract import (  # noqa: E402
    CLI_FULL_SUPPORT_CORE_VERSION, COMMAND_INTERFACE_CORE_VERSION, CoreSupport, SEMVER_RE,
    core_support, version_tuple,
)


@pytest.mark.parametrize(
    ("core_version", "expected"),
    [
        (None, CoreSupport.NO_COMMAND_INTERFACE),
        ("", CoreSupport.NO_COMMAND_INTERFACE),
        ("0.76", CoreSupport.NO_COMMAND_INTERFACE),
        ("0.54.59", CoreSupport.NO_COMMAND_INTERFACE),
        (COMMAND_INTERFACE_CORE_VERSION, CoreSupport.RECOVERY_ONLY),
        ("0.75.9", CoreSupport.RECOVERY_ONLY),
        (CLI_FULL_SUPPORT_CORE_VERSION, CoreSupport.FULL),
        ("9.0.0", CoreSupport.FULL),
    ],
)
def test_core_support_classifies_declared_versions(core_version, expected):
    assert core_support(core_version) is expected


def test_floor_is_concrete_and_above_the_command_interface_boundary():
    assert SEMVER_RE.fullmatch(CLI_FULL_SUPPORT_CORE_VERSION)
    assert version_tuple(CLI_FULL_SUPPORT_CORE_VERSION) >= version_tuple(COMMAND_INTERFACE_CORE_VERSION)
