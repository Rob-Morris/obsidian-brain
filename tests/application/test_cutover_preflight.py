"""Complete-registry and acknowledgement gates for global CLI cutover."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_ROOT = REPO_ROOT / "cli"
SCRIPTS_ROOT = REPO_ROOT / "src" / "brain-core" / "scripts"
for root in (CLI_ROOT, SCRIPTS_ROOT):
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

from _launcher.cutover import CutoverPreflightError, PreflightScope, preflight  # noqa: E402


def _brain(tmp_path, name, version):
    root = tmp_path / name
    core = root / ".brain-core"
    core.mkdir(parents=True)
    (core / "VERSION").write_text(version + "\n")
    return root.resolve()


def _registry(monkeypatch, tmp_path, lines):
    config = tmp_path / "config"
    path = config / "brain" / "vaults"
    path.parent.mkdir(parents=True)
    path.write_text("# brain registry v2\n" + "".join(lines))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    return path


def _preflight(selected, **kwargs):
    arguments = dict(
        scope=PreflightScope.REGISTRY,
        selected_vault=selected,
        previous_full_support_core_version="0.55.0",
        full_support_core_version="0.76.0",
        source_brain_core_version="0.55.0",
        old_cli_version="1.2.0",
        new_cli_version="2.0.0",
        interface_epoch=1,
        proxy_protocol=2,
        acknowledge_global_cli_cutover=False,
        excluded_stale_brain_ids=(),
    )
    arguments.update(kwargs)
    return preflight(**arguments)


@pytest.mark.parametrize("interface_epoch", [1, 3])
def test_known_other_pre_cutover_brain_requires_exact_global_acknowledgement(
    tmp_path, monkeypatch, interface_epoch
):
    selected = _brain(tmp_path, "selected", "0.54.59")
    other = _brain(tmp_path, "other", "0.54.40")
    _registry(
        monkeypatch,
        tmp_path,
        [f"selected\tlocal\t{selected}\n", f"other\tlocal\t{other}\n"],
    )

    with pytest.raises(CutoverPreflightError, match="other"):
        _preflight(selected)

    report = _preflight(selected, acknowledge_global_cli_cutover=True, interface_epoch=interface_epoch)
    assert report.registry_complete is True
    assert report.selected_brain_ids == ("selected",)
    assert report.affected_brain_ids == ("other",)
    assert report.classified_brains[0].requires_recovery_cli is True
    guidance = "\n".join(report.restart_actions)
    assert "brain_proxy_status({})" in guidance
    assert "highest-priority next_action" in guidance
    assert "when status requires it" in guidance
    assert "tools/list" in guidance and "every nextCursor" in guidance
    assert "command_list/command_describe are not host rediscovery" in guidance
    assert "incompatible earlier interface epochs" in guidance
    assert "pre-proxy startup failures require external repair and reconnect" in guidance
    assert "Restart every MCP client" not in guidance


def test_stale_registry_scope_requires_separate_exact_exclusion(tmp_path, monkeypatch):
    selected = _brain(tmp_path, "selected", "0.54.59")
    missing = tmp_path / "missing"
    _registry(
        monkeypatch,
        tmp_path,
        [f"selected\tlocal\t{selected}\n", f"stale\tlocal\t{missing}\n"],
    )

    with pytest.raises(CutoverPreflightError, match="stale"):
        _preflight(selected)

    report = _preflight(selected, excluded_stale_brain_ids=("stale",))
    assert report.excluded_stale_brain_ids == ("stale",)
    assert report.affected_brain_ids == ()
    with pytest.raises(CutoverPreflightError, match="not stale"):
        _preflight(selected, excluded_stale_brain_ids=("unknown",))


@pytest.mark.parametrize(
    "contents, message",
    (
        ("# brain registry v3\n", "newer than supported"),
        ("# brain registry v2\nbad row\n", "unreadable"),
        ("# brain registry v2\nfuture\tquantum\tvalue\n", "unsupported kind"),
    ),
)
def test_unknown_registry_scope_refuses_before_mutation(
    tmp_path, monkeypatch, contents, message
):
    selected = _brain(tmp_path, "selected", "0.54.59")
    config = tmp_path / "config"
    path = config / "brain" / "vaults"
    path.parent.mkdir(parents=True)
    path.write_text(contents)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))

    with pytest.raises(CutoverPreflightError, match=message):
        _preflight(selected)


def test_newer_other_brain_refuses_instead_of_installing_older_global_cli(
    tmp_path, monkeypatch
):
    selected = _brain(tmp_path, "selected", "0.54.59")
    newer = _brain(tmp_path, "newer", "0.56.0")
    _registry(
        monkeypatch,
        tmp_path,
        [f"selected\tlocal\t{selected}\n", f"newer\tlocal\t{newer}\n"],
    )

    with pytest.raises(CutoverPreflightError, match="newer than"):
        _preflight(selected, acknowledge_global_cli_cutover=True)


def test_selected_brain_must_be_classified_by_the_complete_registry(
    tmp_path, monkeypatch
):
    selected = _brain(tmp_path, "selected", "0.54.59")
    _registry(monkeypatch, tmp_path, [])

    with pytest.raises(CutoverPreflightError, match="not present"):
        _preflight(selected)


@pytest.mark.parametrize(
    "field, value, message",
    (
        ("source_brain_core_version", "0.54.59", "0.55.0"),
        ("old_cli_version", "malformed", "unsupported version"),
        ("new_cli_version", "1.9.9", "2.0.0"),
    ),
)
def test_unclassifiable_or_pre_cutover_source_versions_refuse(
    tmp_path, monkeypatch, field, value, message
):
    selected = _brain(tmp_path, "selected", "0.54.59")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{selected}\n"])

    with pytest.raises(CutoverPreflightError, match=message):
        _preflight(selected, **{field: value})


def _drifted(tmp_path, name, version):
    """A Brain moved with a symlink left at its old path, so its stored row is no longer canonical."""
    old = tmp_path / name
    moved = _brain(tmp_path, f"{name}-moved", version)
    old.symlink_to(moved)
    return old, moved


def test_a_drifted_other_row_is_stale_and_its_refusal_names_its_recovery(tmp_path, monkeypatch):
    """brain.upgrade v3: a drifted row is stale (needs exclusion), never an unsafe-path refusal."""
    selected = _brain(tmp_path, "selected", "0.55.0")
    old, moved = _drifted(tmp_path, "other", "0.55.0")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{selected}\n", f"other\tlocal\t{old}\n"])

    with pytest.raises(CutoverPreflightError, match="require explicit exclusion") as refused:
        _preflight(selected)
    assert str(old) in str(refused.value) and str(moved) in str(refused.value)
    assert "brain registry remove-stale" in str(refused.value), "the refusal names the recovery"

    report = _preflight(selected, excluded_stale_brain_ids=("other",))
    assert report.selected_brain_ids == ("selected",)


def test_a_drifted_selected_brain_names_its_recovery(tmp_path, monkeypatch):
    old, moved = _drifted(tmp_path, "selected", "0.55.0")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{old}\n"])

    with pytest.raises(CutoverPreflightError, match="not present in the complete local registry") as refused:
        _preflight(moved, excluded_stale_brain_ids=("selected",))
    assert "stale row" in str(refused.value) and '"brain_id":"selected"' in str(refused.value)


@pytest.mark.parametrize("identity", ["unknown", "uninstalled"])
@pytest.mark.parametrize("scope", [PreflightScope.SELECTED, PreflightScope.REGISTRY])
def test_missing_numeric_cli_identity_does_not_prevent_core_or_explicit_cli_change(
    tmp_path, monkeypatch, identity, scope,
):
    selected = _brain(tmp_path, "selected", "0.55.0")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{selected}\n"])
    refresh = scope is PreflightScope.REGISTRY
    report = _preflight(selected, old_cli_version=identity, scope=scope,
                        new_cli_version="2.0.0" if refresh else identity)
    assert report.old_cli_version == identity
    assert report.new_cli_version == ("2.0.0" if refresh else identity)
    assert report.registry_complete is refresh


@pytest.mark.parametrize("old_cli_version, expected", [("1.2.0", True), ("unknown", True), ("2.0.0", False),
                                                       ("uninstalled", False)])
def test_cli_2_cutover_surfaces_appear_only_for_a_cli_that_predates_it(
    tmp_path, monkeypatch, old_cli_version, expected,
):
    selected = _brain(tmp_path, "selected", "0.55.0")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{selected}\n"])
    report = _preflight(selected, old_cli_version=old_cli_version)
    assert bool(report.removed_surfaces) is expected
    assert any("pre-0.70 direct user-registration writers" in action
               for action in report.restart_actions) is expected
    assert "Use brain upgrade for each acknowledged below-floor Brain." in report.restart_actions
    selected_only = _preflight(selected, old_cli_version=old_cli_version, scope=PreflightScope.SELECTED)
    assert selected_only.removed_surfaces == ()


def test_the_cli_2_minimum_applies_only_to_a_cutover_from_cli_1(tmp_path, monkeypatch):
    selected = _brain(tmp_path, "selected", "0.55.0")
    _registry(monkeypatch, tmp_path, [f"selected\tlocal\t{selected}\n"])
    with pytest.raises(CutoverPreflightError, match="2.0.0"):
        _preflight(selected, old_cli_version="1.2.0", new_cli_version="1.9.9")
    assert _preflight(selected, old_cli_version="2.0.0", new_cli_version="1.9.9").new_cli_version == "1.9.9"


def test_a_selected_preflight_requires_its_brain_before_reading_anything(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "absent"))
    with pytest.raises(ValueError, match="requires the selected vault"):
        _preflight(None, scope=PreflightScope.SELECTED)
    assert not (tmp_path / "absent").exists()


def test_a_multi_brain_run_selects_every_brain_below_the_source_and_needs_no_acknowledgement_for_them(
    tmp_path, monkeypatch,
):
    old = _brain(tmp_path, "old", "0.75.0")
    current = _brain(tmp_path, "current", "0.76.6")
    _registry(monkeypatch, tmp_path, [f"current\tlocal\t{current}\n", f"old\tlocal\t{old}\n"])

    report = _preflight(None, select_below_source=True, source_brain_core_version="0.76.6")

    assert report.selected_brain_ids == ("old",) and report.affected_brain_ids == ()
    assert report.floor_raised is True and report.registry_complete is True
    # The same refresh for one selected Brain leaves the other below the floor, so it still asks.
    with pytest.raises(CutoverPreflightError, match="at once with: brain upgrade --all"):
        _preflight(current, source_brain_core_version="0.76.6")


def test_an_inventory_keeps_the_installed_floor_and_leaves_a_newer_brain_out_of_the_run(tmp_path, monkeypatch):
    old = _brain(tmp_path, "old", "0.75.0")
    newer = _brain(tmp_path, "newer", "9.0.0")
    _registry(monkeypatch, tmp_path, [f"newer\tlocal\t{newer}\n", f"old\tlocal\t{old}\n", "gone\tlocal\t/gone\n"])
    inventory = dict(scope=PreflightScope.INVENTORY, select_below_source=True, source_brain_core_version="0.76.6",
                     new_cli_version="1.2.0", previous_full_support_core_version="0.55.0",
                     full_support_core_version="0.55.0")

    report = _preflight(None, **inventory)

    assert report.selected_brain_ids == ("old",)
    assert [(brain.brain_id, brain.selected) for brain in report.classified_brains] == [
        ("newer", False), ("old", True)]
    assert report.floor_raised is False and report.registry_complete is True
    assert report.removed_surfaces == () and report.registry_warnings[0].startswith("Registry entry gone:")
    with pytest.raises(ValueError, match="floor cannot move"):
        _preflight(None, **{**inventory, "full_support_core_version": "0.76.0"})
    with pytest.raises(ValueError, match="finds a multi-Brain run"):
        _preflight(None, **{**inventory, "select_below_source": False})
    with pytest.raises(ValueError, match="selects no single Brain"):
        _preflight(old, select_below_source=True)
