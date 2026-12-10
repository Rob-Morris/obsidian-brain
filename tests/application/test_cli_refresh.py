"""The one shared-CLI refresh decision: probe, decide, preflight, install (CLC D2, D9, D10, D12, D14)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
for root in (REPO_ROOT / "cli", REPO_ROOT / "src" / "brain-core" / "scripts"):
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

import _distribution  # noqa: E402
from _distribution import (  # noqa: E402
    EXIT_REFRESH_REFUSED,
    CliPolicy,
    CliRefreshRefused,
    CliState,
    RefreshDecision,
    apply_cli_refresh,
    prepare_cli_refresh,
    probe_cli,
    verify_installed_distribution,
)
from _launcher.cutover import CutoverPreflightError  # noqa: E402
from _version_contract import (  # noqa: E402
    CLI_FULL_SUPPORT_CORE_VERSION, COMMAND_INTERFACE_CORE_VERSION, ENFORCED_FLOOR_REPORT_VERSION, version_tuple,
)


CORE_VERSION = (REPO_ROOT / "src" / "brain-core" / "VERSION").read_text().strip()
OLDER_CORE = CLI_FULL_SUPPORT_CORE_VERSION
assert version_tuple(OLDER_CORE) < version_tuple(CORE_VERSION), "these tests need a Core older than the source"
# `brain version --json` from the released 6.3.2-0.76.6 CLI, recorded once and never edited.
RELEASED_REPORT = REPO_ROOT / "tests" / "fixtures" / "cli_version_reports" / "brain-6.3.2-0.76.6.json"
RELEASED_REPORT_SHA256 = "9c63738fd541e58beaa35e106e42105c3315d17664d26a99c841c92b7bac2e55"
PRESERVE, REPLACE, SKIP = CliPolicy.PRESERVE, CliPolicy.REPLACE, CliPolicy.SKIP


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Stale-row explanations read machine MCP state under the home directory."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _report(*, core=OLDER_CORE, floor=CLI_FULL_SUPPORT_CORE_VERSION, command_version=ENFORCED_FLOOR_REPORT_VERSION):
    return json.dumps({
        "schema": "brain.command-result/1", "command": "brain.version", "command_version": command_version,
        "status": "ok", "warnings": [], "committed_effects": [],
        "result": {"cli_version": "6.3.0", "distributed_with_core_version": core, "full_support_core_version": floor,
                   "launcher_catalogue_schema": "brain.launcher-catalogue/1",
                   "launcher_catalogue_fingerprint": "sha256:0", "launcher_command_count": 1},
    })


def _fake_cli(tmp_path, *, stdout=None, exit_code=0, stderr="", **report):
    """An installed CLI that answers only ``version --json``."""
    binary = tmp_path / "prefix" / "bin" / "brain"
    binary.parent.mkdir(parents=True, exist_ok=True)
    body = _report(**report) if stdout is None else stdout
    binary.write_text(
        "#!/bin/sh\n"
        f"if [ \"$1\" = version ] && [ \"$2\" = --json ]; then printf '%s\\n' '{body}'; "
        f"printf '%s' '{stderr}' >&2; exit {exit_code}; fi\n"
        "echo 'unexpected call' >&2; exit 2\n"
    )
    binary.chmod(0o755)
    return binary


def _brain(tmp_path, name, version):
    core = tmp_path / name / ".brain-core"
    core.mkdir(parents=True)
    (core / "VERSION").write_text(version + "\n")
    return (tmp_path / name).resolve()


def _registry(*rows):
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "brain" / "vaults"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# brain registry v2\n" + "".join(f"{brain_id}\tlocal\t{value}\n" for brain_id, value in rows))


def _stale(tmp_path, name="gone"):
    return name, tmp_path.resolve() / name


def _with_python_on_path(monkeypatch):
    """An installed bootloader finds its Python 3.12+ on PATH."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))


# --- probe -------------------------------------------------------------------

def test_probe_reads_an_enforced_floor_and_an_advisory_one_as_unknown(tmp_path):
    enforced = probe_cli(_fake_cli(tmp_path / "enforced"))
    assert enforced.state is CliState.HEALTHY
    assert (enforced.cli_version, enforced.distributed_with_core_version) == ("6.3.0", OLDER_CORE)
    assert enforced.full_support_core_version == CLI_FULL_SUPPORT_CORE_VERSION

    advisory = probe_cli(_fake_cli(tmp_path / "advisory", command_version=1))
    assert advisory.state is CliState.HEALTHY
    assert advisory.full_support_core_version is None, "a version 1 report's floor was never enforced"


def test_the_released_cli_report_counts_as_an_advisory_floor(tmp_path):
    recorded = RELEASED_REPORT.read_bytes()
    assert hashlib.sha256(recorded).hexdigest() == RELEASED_REPORT_SHA256, "the recorded report is immutable"

    released = probe_cli(_fake_cli(tmp_path, stdout=recorded.decode().strip()))

    assert (released.state, released.cli_version, released.distributed_with_core_version) == (
        CliState.HEALTHY, "6.3.2", "0.76.6")
    assert released.full_support_core_version is None, "6.3.2 reported 0.76.0 but never enforced it"
    assert _distribution.installed_floor(released) == COMMAND_INTERFACE_CORE_VERSION


def test_a_cli_1_report_is_healthy_with_an_unknown_bundled_core(tmp_path):
    legacy = _fake_cli(tmp_path, stdout="brain 1.0.3")

    installed = probe_cli(legacy)
    plan = prepare_cli_refresh(REPO_ROOT, legacy, policy=PRESERVE)

    assert (installed.state, installed.cli_version, installed.distributed_with_core_version) == (
        CliState.HEALTHY, "1.0.3", None)
    assert plan.decision is RefreshDecision.REFRESH
    assert plan.preflight.previous_full_support_core_version == COMMAND_INTERFACE_CORE_VERSION
    assert plan.preflight.removed_surfaces, "a CLI 1 refresh is the CLI 2 cutover"


def test_probe_reports_absence_and_structural_damage(tmp_path):
    assert probe_cli(tmp_path / "prefix" / "bin" / "brain").state is CliState.ABSENT
    damaged = _fake_cli(tmp_path, stdout="", exit_code=4, stderr="brain: CLI distribution x is missing or incomplete")
    assert probe_cli(damaged).state is CliState.DAMAGED


@pytest.mark.parametrize("stdout, exit_code, reason", [
    ("not json", 0, "not JSON"),
    ("", 1, "exited 1"),
    (_report(core="unknown"), 0, "does not name its CLI and bundled Core versions"),
])
def test_an_unreadable_version_report_never_authorises_a_refresh(tmp_path, stdout, exit_code, reason):
    binary = _fake_cli(tmp_path, stdout=stdout, exit_code=exit_code, stderr="permission denied")
    before = binary.read_bytes()
    with pytest.raises(ValueError, match=r"preserved; inspect or explicitly replace it \(replace_cli, --replace-cli\), or leave it unchanged \(skip_cli, --skip-cli\)") as refused:
        prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE)
    assert isinstance(refused.value, CliRefreshRefused) and reason in str(refused.value)
    assert _distribution.main([str(REPO_ROOT), str(binary), "--when-needed"]) == EXIT_REFRESH_REFUSED
    assert binary.read_bytes() == before
    assert not (tmp_path / "prefix" / "lib").exists()


def test_replacing_an_unreadable_cli_says_so(tmp_path):
    binary = tmp_path / "prefix" / "bin" / "brain"
    binary.parent.mkdir(parents=True)
    binary.write_text('#!/bin/sh\nexit 2\n')
    binary.chmod(0o755)

    plan = prepare_cli_refresh(REPO_ROOT, binary, policy=REPLACE)

    assert plan.decision is RefreshDecision.REPLACE and plan.installed.state is CliState.UNREADABLE
    assert plan.warnings[0].startswith("replacing a CLI that could not be read:") and "exited 2" in plan.warnings[0]
    assert plan.preflight.old_cli_version == "unknown"
    assert plan.preflight.previous_full_support_core_version == COMMAND_INTERFACE_CORE_VERSION


# --- decide ------------------------------------------------------------------

def test_a_cli_bundling_an_older_core_is_refreshed_through_the_registry_preflight(tmp_path):
    plan = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path), policy=PRESERVE)
    assert plan.decision is RefreshDecision.REFRESH and plan.changes_cli
    assert plan.preflight.registry_complete and plan.preflight.old_cli_version == "6.3.0"


@pytest.mark.parametrize("core", [CORE_VERSION, "99.0.0"])
def test_a_cli_bundling_the_same_or_a_newer_core_is_preserved(tmp_path, core):
    """Refresh only moves forward; an install that keeps the CLI needs no preflight."""
    binary = _fake_cli(tmp_path, core=core)
    before = binary.read_bytes()
    plan = prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE)
    assert plan.decision is RefreshDecision.CURRENT and plan.preflight is None
    assert apply_cli_refresh(plan) is None
    assert binary.read_bytes() == before
    assert not (tmp_path / "prefix" / "lib").exists()


def test_a_selected_brain_gets_its_own_preflight_when_the_cli_is_kept_but_a_skipped_cli_is_only_probed(tmp_path):
    selected = _brain(tmp_path, "selected", CORE_VERSION)
    _registry(("selected", selected), _stale(tmp_path))
    kept = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "current", core=CORE_VERSION), policy=PRESERVE,
                               selected_vault=selected)
    assert not kept.changes_cli
    assert kept.preflight.registry_complete is False
    assert kept.preflight.selected_brain_ids == ("selected",)

    skipped = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "older"), policy=SKIP, selected_vault=selected)
    assert skipped.preflight is None and len(skipped.warnings) == 1
    report = skipped.report()
    assert (report.registry_complete, report.selected_brain_ids, report.classified_brains) == (False, (), ())
    assert report.source_brain_core_version == CORE_VERSION


def test_deciding_alone_never_reads_the_registry(tmp_path):
    from _distribution import CliRefreshRequest

    registry = Path(os.environ["XDG_CONFIG_HOME"]) / "brain" / "vaults"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("not a registry\n")
    decided = CliRefreshRequest(REPO_ROOT, _fake_cli(tmp_path), PRESERVE, selected_vault=tmp_path).decide()
    assert decided.decision is RefreshDecision.REFRESH and decided.preflight is None


def test_the_policy_follows_the_skip_and_replace_flags():
    assert CliPolicy.from_flags(skip=False, replace=False) is PRESERVE
    assert CliPolicy.from_flags(skip=True, replace=False) is SKIP
    assert CliPolicy.from_flags(skip=False, replace=True) is REPLACE
    with pytest.raises(ValueError, match="cannot be combined"):
        CliPolicy.from_flags(skip=True, replace=True)


def test_absence_damage_and_an_explicit_request_each_refresh(tmp_path):
    assert prepare_cli_refresh(REPO_ROOT, tmp_path / "none/bin/brain", policy=PRESERVE).decision is (
        RefreshDecision.INSTALL)
    damaged = _fake_cli(tmp_path / "damaged", stdout="", exit_code=4, stderr="is missing or incomplete")
    assert prepare_cli_refresh(REPO_ROOT, damaged, policy=PRESERVE).decision is RefreshDecision.REPAIR
    current = _fake_cli(tmp_path / "current", core=CORE_VERSION)
    replaced = prepare_cli_refresh(REPO_ROOT, current, policy=REPLACE)
    assert replaced.decision is RefreshDecision.REPLACE and replaced.preflight.registry_complete


def test_an_explicit_replacement_never_moves_the_cli_backwards(tmp_path):
    newer = _fake_cli(tmp_path, core="99.0.0")
    with pytest.raises(CliRefreshRefused) as refused:
        prepare_cli_refresh(REPO_ROOT, newer, policy=REPLACE)
    assert "99.0.0" in str(refused.value) and CORE_VERSION in str(refused.value)
    for state_cli in (tmp_path / "none/bin/brain",
                      _fake_cli(tmp_path / "damaged", stdout="", exit_code=4, stderr="is missing or incomplete")):
        assert prepare_cli_refresh(REPO_ROOT, state_cli, policy=REPLACE).decision is RefreshDecision.REPLACE


def test_skip_reports_a_behind_or_damaged_cli_it_leaves_in_place(tmp_path):
    older = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "older"), policy=SKIP)
    assert older.decision is RefreshDecision.SKIPPED and not older.changes_cli
    assert len(older.warnings) == 1 and OLDER_CORE in older.warnings[0]
    assert "Rerun without skip_cli (--skip-cli) to refresh it." in older.warnings[0]
    damaged = _fake_cli(tmp_path / "damaged", stdout="", exit_code=4, stderr="is missing or incomplete")
    assert "damaged" in prepare_cli_refresh(REPO_ROOT, damaged, policy=SKIP).warnings[0]
    unreadable = _fake_cli(tmp_path / "unreadable", stdout="", exit_code=1)
    assert "could not be checked" in prepare_cli_refresh(REPO_ROOT, unreadable, policy=SKIP).warnings[0]
    assert prepare_cli_refresh(REPO_ROOT, tmp_path / "none/bin/brain", policy=SKIP).warnings == ()
    current = _fake_cli(tmp_path / "current", core=CORE_VERSION)
    assert prepare_cli_refresh(REPO_ROOT, current, policy=SKIP).warnings == ()


# --- preflight ---------------------------------------------------------------

def test_stale_rows_are_warnings_with_their_fix_when_the_floor_does_not_rise(tmp_path):
    _registry(_stale(tmp_path))

    plan = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path), policy=PRESERVE)

    assert plan.preflight.floor_raised is False and plan.decision is RefreshDecision.REFRESH
    assert plan.warnings == plan.preflight.registry_warnings
    assert len(plan.warnings) == 1 and plan.warnings[0].startswith("Registry entry gone:")
    assert "brain registry remove-stale" in plan.warnings[0]


def test_stale_rows_block_a_floor_raising_refresh_until_excluded(tmp_path):
    name, missing = _stale(tmp_path)
    _registry((name, missing))
    advisory = _fake_cli(tmp_path, command_version=1)

    with pytest.raises(CutoverPreflightError, match="require explicit exclusion") as refused:
        prepare_cli_refresh(REPO_ROOT, advisory, policy=PRESERVE)
    assert "raises the full-support floor" in str(refused.value) and str(missing) in str(refused.value)

    plan = prepare_cli_refresh(REPO_ROOT, advisory, policy=PRESERVE, excluded_stale_brain_ids=(name,))
    assert plan.preflight.floor_raised is True
    assert plan.preflight.excluded_stale_brain_ids == (name,) and plan.warnings == ()


def test_a_malformed_version_is_an_unreadable_brain_not_a_stale_row(tmp_path):
    _registry(("broken", _brain(tmp_path, "broken", "not-a-version")))

    warned = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "enforced"), policy=PRESERVE)
    assert len(warned.warnings) == 1
    assert "malformed .brain-core/VERSION ('not-a-version')" in warned.warnings[0]
    assert "reinstall that Brain's Core" in warned.warnings[0] and "--exclude-stale-brain" in warned.warnings[0]
    assert "remove-stale" not in warned.warnings[0], "remove-stale never removes a Brain it cannot read"

    advisory = _fake_cli(tmp_path / "advisory", command_version=1)
    with pytest.raises(CutoverPreflightError, match="stale or unreadable registry entries require explicit exclusion"):
        prepare_cli_refresh(REPO_ROOT, advisory, policy=PRESERVE)
    excluded = prepare_cli_refresh(REPO_ROOT, advisory, policy=PRESERVE, excluded_stale_brain_ids=("broken",))
    assert excluded.preflight.excluded_stale_brain_ids == ("broken",) and excluded.warnings == ()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that bind this user")
def test_an_unreadable_version_names_the_permission_fix_and_that_fix_works(tmp_path):
    brain = _brain(tmp_path, "locked", OLDER_CORE)
    version = brain / ".brain-core" / "VERSION"
    _registry(("locked", brain))
    binary = _fake_cli(tmp_path)
    version.chmod(0o000)
    try:
        warned = prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE)
        assert len(warned.warnings) == 1
        assert "cannot read" in warned.warnings[0] and f"repair the permissions of {version}" in warned.warnings[0]
    finally:
        version.chmod(0o644)

    repaired = prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE)
    assert repaired.warnings == ()
    assert [item.brain_id for item in repaired.preflight.classified_brains] == ["locked"]


def test_the_selected_brain_with_an_unreadable_version_is_refused_not_excluded(tmp_path):
    selected = _brain(tmp_path, "selected", "not-a-version")
    _registry(("selected", selected))
    for binary in (_fake_cli(tmp_path / "enforced"), _fake_cli(tmp_path / "current", core=CORE_VERSION)):
        with pytest.raises(CutoverPreflightError, match="Brain 'selected' version is unreadable") as refused:
            prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE, selected_vault=selected)
        assert "exclude" not in str(refused.value) and "remove-stale" not in str(refused.value)


@pytest.mark.parametrize("installed", ["advisory", "absent"])
def test_a_floor_raising_refresh_refuses_below_floor_brains_until_acknowledged(tmp_path, installed):
    old = _brain(tmp_path, "old", "0.70.0")
    current = _brain(tmp_path, "current", CORE_VERSION)
    _registry(("old", old), ("current", current))
    binary = (_fake_cli(tmp_path, command_version=1) if installed == "advisory"
              else tmp_path / "prefix" / "bin" / "brain")

    with pytest.raises(CutoverPreflightError) as refused:
        prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE)
    message = str(refused.value)
    assert f"from Brain Core {COMMAND_INTERFACE_CORE_VERSION} to {CLI_FULL_SUPPORT_CORE_VERSION}" in message
    assert "old (Core 0.70.0): brain upgrade --brain old" in message
    assert "current" not in message.split("recovery-only until upgraded:")[1]
    assert not (tmp_path / "prefix" / "lib").exists()

    plan = prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE, acknowledge_global_cli_cutover=True)
    assert plan.preflight.affected_brain_ids == ("old",)


def test_below_floor_brains_need_no_acknowledgement_when_the_floor_does_not_rise(tmp_path):
    _registry(("old", _brain(tmp_path, "old", "0.70.0")))
    plan = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path), policy=PRESERVE)
    assert plan.preflight.floor_raised is False and plan.preflight.affected_brain_ids == ()


def test_a_selected_brain_below_the_floor_is_never_its_own_acknowledgement(tmp_path):
    selected = _brain(tmp_path, "selected", "0.70.0")
    _registry(("selected", selected))
    plan = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path, command_version=1), policy=PRESERVE,
                               selected_vault=selected)
    assert plan.preflight.selected_brain_ids == ("selected",) and plan.preflight.affected_brain_ids == ()


def test_a_brain_newer_than_the_distribution_refuses_any_refresh(tmp_path):
    _registry(("newer", _brain(tmp_path, "newer", "99.0.0")))
    with pytest.raises(CutoverPreflightError, match="newer than this CLI distribution"):
        prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path), policy=PRESERVE, acknowledge_global_cli_cutover=True)


# --- install -----------------------------------------------------------------

def test_apply_installs_the_source_distribution_and_its_enforced_floor(tmp_path, monkeypatch):
    _with_python_on_path(monkeypatch)
    binary = _fake_cli(tmp_path)

    installed = apply_cli_refresh(prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE))

    assert installed is not None and installed.brain_core_version == CORE_VERSION
    root, manifest = verify_installed_distribution(binary)
    assert root == installed.distribution_root and manifest["brain_core_version"] == CORE_VERSION
    after = probe_cli(binary)
    assert after.distributed_with_core_version == CORE_VERSION
    assert after.full_support_core_version == CLI_FULL_SUPPORT_CORE_VERSION, "this CLI enforces its floor"
    assert prepare_cli_refresh(REPO_ROOT, binary, policy=PRESERVE).decision is RefreshDecision.CURRENT
    assert prepare_cli_refresh(REPO_ROOT, binary, policy=REPLACE).preflight.floor_raised is False


def test_standalone_refusal_is_its_own_exit_and_changes_nothing(tmp_path, capsys):
    _registry(("old", _brain(tmp_path, "old", "0.70.0")))
    binary = tmp_path / "prefix" / "bin" / "brain"

    assert _distribution.main([str(REPO_ROOT), str(binary), "--when-needed"]) == EXIT_REFRESH_REFUSED

    assert "refused before any change" in capsys.readouterr().err
    assert not binary.exists() and not (tmp_path / "prefix" / "lib").exists()


def test_standalone_backward_replacement_is_a_refusal(tmp_path, capsys):
    binary = _fake_cli(tmp_path, core="99.0.0")
    before = binary.read_bytes()
    assert _distribution.main([str(REPO_ROOT), str(binary)]) == EXIT_REFRESH_REFUSED
    assert "only moves forward" in capsys.readouterr().err
    assert binary.read_bytes() == before


def test_standalone_preserve_reports_the_decision(tmp_path, capsys):
    binary = _fake_cli(tmp_path, core=CORE_VERSION)

    assert _distribution.main([str(REPO_ROOT), str(binary), "--when-needed"]) == 0

    assert json.loads(capsys.readouterr().out) == {"status": "preserved", "decision": "current",
                                                   "cli_binary": str(binary), "warnings": []}


def test_standalone_refresh_prints_registry_warnings_and_reports_them(tmp_path, capsys):
    _registry(_stale(tmp_path))
    binary = _fake_cli(tmp_path)

    assert _distribution.main([str(REPO_ROOT), str(binary), "--when-needed"]) == 0

    captured = capsys.readouterr()
    warning = next(line for line in captured.err.splitlines() if line.startswith("Warning: Registry entry gone:"))
    assert "brain registry remove-stale" in warning
    payload = json.loads(captured.out)
    assert payload["decision"] == "refresh" and payload["brain_core_version"] == CORE_VERSION
    assert payload["warnings"] == [warning.removeprefix("Warning: ")]


def test_standalone_forwards_acknowledgement_and_exclusions(tmp_path, monkeypatch):
    name, missing = _stale(tmp_path)
    _registry((name, missing), ("old", _brain(tmp_path, "old", "0.70.0")))
    binary = _fake_cli(tmp_path, command_version=1)
    applied = []
    monkeypatch.setattr(_distribution, "apply_cli_refresh", lambda plan: applied.append(plan))

    assert _distribution.main([str(REPO_ROOT), str(binary), "--when-needed",
                               "--acknowledge-global-cli-cutover", "--exclude-stale-brain", name]) == 0

    assert applied[0].preflight.registry_complete
    assert applied[0].preflight.affected_brain_ids == ("old",)
    assert applied[0].preflight.excluded_stale_brain_ids == (name,)


def test_preflight_scope_follows_whether_the_cli_changes(tmp_path):
    selected = _brain(tmp_path, "selected", CORE_VERSION)
    _registry(("selected", selected))
    kept = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "a", core=CORE_VERSION), policy=PRESERVE,
                               selected_vault=selected)
    changed = prepare_cli_refresh(REPO_ROOT, _fake_cli(tmp_path / "b"), policy=PRESERVE, selected_vault=selected)
    assert kept.preflight.registry_complete is False and changed.preflight.registry_complete is True
