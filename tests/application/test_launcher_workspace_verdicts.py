"""The launcher's workspace upgrade and discovery report the shared classifier's verdict (WVR D9).

``workspace upgrade`` reports each folder's reason before and after acting,
refuses on the reasons it cannot fix and acts on the rest; ``workspace
discover`` reports each folder's reason and its first command, judged against
the Brain the folder's manifest names. Every command either names is decoded
through the CLI parser and run for real from the refusing folder, and the
folder is judged again.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

import vault_registry
import workspace_registry
from _application.workspace.create import WorkspaceCreateRequest
from _launcher.workspace import WorkspaceDiscoverRequest, WorkspaceUpgradeRequest, execute_discover, execute_upgrade
from brain_test_support import launcher_context
from command_application import application_for
from test_workspace_validity import (_hub, _hub_path, _invalid_row_registry, _manifest, _older, _recompile,
                                     _second_brain, _stale_row, run_fix, verdict)


def _upgrade(root, folder, tmp_path, **kwargs):
    return execute_upgrade(launcher_context(tmp_path, root, folder, **kwargs), WorkspaceUpgradeRequest())


def _only(result):
    (row,) = result.result.folders
    return row


def _unregister(root, folder):
    """Drop the folder's row, as copying a folder to another machine would."""
    workspace_registry.unregister_workspace(root, folder)


# ---------------------------------------------------------------------------
# workspace upgrade
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("outdated", [True, False], ids=["outdated", "current"])
def test_upgrade_fixes_an_unregistered_folder_and_reports_its_verdict_before_and_after(scoped, tmp_path, outdated):
    root, folder, _app, _parents = scoped
    _unregister(root, folder)
    if outdated:
        _older(folder)
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason) == ("changed", None)
    assert (row.before.state, row.before.reason) == ("configured_invalid", "unregistered")
    assert row.before.details.next_commands[0].startswith(
        "brain workspace upgrade" if outdated else "brain workspace register")
    assert (row.after.state, row.after.reason, row.after.details) == ("valid", None, None)
    assert verdict(root, folder).state.value == "valid"


def test_upgrade_reports_invalid_local_defaults_without_refusing_then_names_their_fix(scoped, tmp_path):
    root, folder, _app, _parents = scoped
    _older(folder, defaults={"parent": "project/missing", "tags": ["kept"]})
    row = _only(_upgrade(root, folder, tmp_path))
    assert row.status == "changed"
    assert (row.before.reason, row.after.reason) == ("local_defaults_invalid", "local_defaults_invalid")
    (command,) = row.after.details.next_commands
    assert command.startswith("brain workspace update-metadata")
    run_fix("local_defaults_invalid", command, folder, tmp_path, vault=root)
    assert verdict(root, folder).state.value == "valid"


def test_upgrade_looks_past_invalid_local_defaults_to_refuse_a_claim(scoped, command_vault_baseline, tmp_path):
    root, folder, _app, _parents = scoped
    _unregister(root, folder)
    _older(folder, defaults={"parent": "project/missing"})
    claimant = _second_brain(command_vault_baseline, tmp_path)
    workspace_registry.register_workspace(claimant, "alpha", folder)
    before = (folder / ".brain/local/workspace.yaml").read_bytes()
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason, row.before.reason) == ("blocked", "claimed_elsewhere", "local_defaults_invalid")
    # Folder scope has no registry row to take the key from; the blocked row names the declared one.
    assert row.slug == "alpha"
    assert row.guidance.startswith("claimed_elsewhere: Run brain workspace unregister")
    assert (folder / ".brain/local/workspace.yaml").read_bytes() == before
    run_fix("claimed_elsewhere", row.command, folder, tmp_path)
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.after.reason) == ("changed", "local_defaults_invalid")


def _hub_missing(root, folder):
    _hub_path(root).unlink()
    _recompile(root)


def _policy_invalid(root, folder):
    _hub(root, default_tags="not-a-list")


def _registry_invalid_rows(root, folder):
    _invalid_row_registry(root, {})


def _registry_unparseable(root, folder):
    (root / workspace_registry.REGISTRY_REL).write_text("{not json\n")


@pytest.mark.parametrize("condition,reason,then", [
    (_hub_missing, "hub_missing", "valid"),
    (_policy_invalid, "hub_policy_invalid", "valid"),
    (_registry_invalid_rows, "workspace_registry_invalid", "unregistered"),
    (_registry_unparseable, "workspace_registry_unreadable", "unregistered"),
])
def test_upgrade_refuses_what_it_cannot_fix_and_its_named_fix_unblocks_it(scoped, tmp_path, condition, reason, then):
    root, folder, _app, _parents = scoped
    condition(root, folder)
    files = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason, row.before.reason) == ("blocked", reason, reason)
    assert row.command == row.before.details.next_commands[0]
    assert files == {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    run_fix(reason, row.command, folder, tmp_path, vault=root)
    row = _only(_upgrade(root, folder, tmp_path))
    assert row.status in {"changed", "noop"} and row.before.reason in {None, then} and row.after.state == "valid"


def test_upgrade_refuses_a_stale_router_naming_its_refresh_like_every_fix(scoped, tmp_path):
    from _application.registry import current_request_resolver
    from brain_test_support import caller_application

    root, folder, _app, _parents = scoped
    _unregister(root, folder)
    from _common import parse_frontmatter, serialize_frontmatter

    hub = _hub_path(root)
    fields, body = parse_frontmatter(hub.read_text())
    hub.write_text(serialize_frontmatter({**fields, "tags": [*fields.get("tags", []), "edited-outside"]}, body=body))
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason, row.before.reason) == ("blocked", None, "unregistered")
    assert row.command == f"brain runtime refresh-router --vault {root}"
    assert "Compiled router cache is stale" in row.message
    assert str(folder) not in workspace_registry.load_registry_strict(root)
    # The refresh is a recovery route, so it runs from the refusing folder; the upgrade then proceeds.
    refreshed = caller_application(root, folder).invoke(current_request_resolver().resolve("runtime.refresh-router", {}))
    assert refreshed.status == "ok", refreshed
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.after.state) == ("changed", "valid")


def test_upgrade_refuses_metadata_it_cannot_read_naming_no_command(scoped, tmp_path):
    root, folder, _app, _parents = scoped
    (folder / ".brain/local/workspace.yaml").write_text("defaults: [private-folder-body\n")
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason, row.command) == ("blocked", "malformed_manifest", None)
    assert row.guidance.startswith("malformed_manifest: Correct or remove")
    assert "private-folder-body" not in row.guidance


def test_an_inactive_hub_on_a_registered_current_folder_is_left_alone(scoped, tmp_path):
    root, folder, _app, _parents = scoped
    _hub(root, status="completed")
    row = _only(_upgrade(root, folder, tmp_path))
    # The binding is valid (WVR D7) and the upgrade has nothing to write, so nothing is mutated.
    assert (row.status, row.before.state, row.after.state) == ("noop", "terminal_inactive", "terminal_inactive")


def test_an_inactive_hub_refuses_an_upgrade_that_would_write(scoped, tmp_path):
    root, folder, _app, _parents = scoped
    _hub(root, status="completed")
    canonical = folder / ".brain/local/workspace.yaml"
    legacy = folder / ".brain/workspace.yaml"
    canonical.rename(legacy)
    row = _only(_upgrade(root, folder, tmp_path))
    assert (row.status, row.reason, row.before.state) == ("blocked", None, "terminal_inactive")
    assert "Reactivate workspace/alpha" in row.message and legacy.is_file() and not canonical.exists()


def _below_floor(root):
    (root / ".brain-core/VERSION").write_text("0.75.9\n")


def _no_schema_contract(root):
    (root / ".brain-core/scripts/_bootstrap/workspace_schema.py").unlink()


def _other_schema_contract(root):
    path = root / ".brain-core/scripts/_bootstrap/workspace_schema.py"
    path.write_text(path.read_text().replace("SCHEMA_VERSION = 1", "SCHEMA_VERSION = 2", 1))


@pytest.mark.parametrize("condition,message,upgrades", [
    (_below_floor, "below this CLI's full-support floor (Core 0.76.0)", True),
    (_no_schema_contract, "has no supported workspace schema contract", True),
    # A Brain on another schema needs a CLI that writes it; no command does that yet.
    (_other_schema_contract, "requires a compatible CLI/runtime upgrade", False),
])
def test_upgrade_writes_nothing_for_a_brain_whose_schema_this_cli_does_not_write(scoped, tmp_path, condition,
                                                                                 message, upgrades):
    root, folder, _app, _parents = scoped
    _unregister(root, folder)
    condition(root)
    row = _only(_upgrade(root, folder, tmp_path))
    assert row.status == "blocked" and message in row.message
    assert row.command == (f"brain upgrade --vault {root}" if upgrades else None)
    assert (row.slug, row.before) == (None, None)
    assert str(folder) not in workspace_registry.load_registry_strict(root)


def test_a_dry_run_reports_the_verdict_before_and_nothing_after(scoped, tmp_path):
    root, folder, _app, _parents = scoped
    _unregister(root, folder)
    row = _only(_upgrade(root, folder, tmp_path, dry_run=True))
    assert (row.status, row.before.reason, row.after) == ("planned", "unregistered", None)
    assert str(folder) not in workspace_registry.load_registry_strict(root)


def test_the_upgrade_result_carries_the_details_object_on_the_wire(scoped, tmp_path):
    from _launcher.adapter import project_launcher_result

    root, folder, _app, _parents = scoped
    _hub_missing(root, folder)
    result = _upgrade(root, folder, tmp_path)
    envelope = json.loads(project_launcher_result(result).json_text)
    row = envelope["result"]["folders"][0]
    expected = verdict(root, folder).details.wire()
    assert row["before"] == {"state": "configured_invalid", "reason": "hub_missing",
                             "details": json.loads(json.dumps(expected))}
    assert envelope["command_version"] == 2


# ---------------------------------------------------------------------------
# workspace discover
# ---------------------------------------------------------------------------

def _discover(tmp_path, *roots, current=None):
    return execute_discover(launcher_context(tmp_path, current), WorkspaceDiscoverRequest(tuple(roots)))


def _folder(tmp_path, name, manifest):
    folder = tmp_path / name
    path = folder / ".brain/local/workspace.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(manifest)
    return folder


def test_discover_reports_the_brain_reason_for_a_folder_naming_a_brain_that_is_not_live(scoped, tmp_path):
    root, _folder_alpha, _app, _parents = scoped
    _stale_row(tmp_path, "ghost")
    scan = tmp_path / "scan"
    missing = _folder(scan, "missing", "schema_version: 1\nbrain: nowhere\nslug: alpha\n")
    stale = _folder(scan, "stale", "schema_version: 1\nbrain: ghost\nslug: alpha\n")
    rows = {row.path: row for row in _discover(tmp_path, scan, current=root).result.folders}
    unregistered = rows[str(missing)]
    assert (unregistered.verdict.reason, unregistered.command) == ("brain_unregistered", None)
    assert '"brain_id":"nowhere"' in unregistered.verdict.details.manual_fix
    row = rows[str(stale)]
    assert row.verdict.reason == "brain_stale"
    assert row.command == row.verdict.details.next_commands[0] == "brain registry remove-stale"
    run_fix("brain_stale", row.command, stale, tmp_path)
    row = _only(_discover(tmp_path, stale, current=root))
    # The stale row is gone, so the Brain the folder names now has no row at all.
    assert row.verdict.reason == "brain_unregistered"


def test_discover_judges_a_folder_against_the_other_live_brain_its_manifest_names(scoped, command_vault_baseline,
                                                                                    tmp_path):
    root, _folder_alpha, _app, _parents = scoped
    other = _second_brain(command_vault_baseline, tmp_path, "second")
    assert application_for(other).invoke(WorkspaceCreateRequest("beta")).status == "ok"
    folder = _folder(tmp_path, "theirs", "schema_version: 1\nbrain: second\nslug: beta\n")
    row = _only(_discover(tmp_path, folder, current=root))
    assert (row.brain, row.slug, row.registration) == ("second", "beta", "unregistered")
    assert row.verdict.reason == "unregistered"
    assert row.command.startswith("brain workspace register --brain second")
    run_fix("unregistered", row.command, folder, tmp_path, vault=other)
    row = _only(_discover(tmp_path, folder, current=root))
    assert (row.registration, row.verdict.state, row.command) == ("registered", "valid", None)


def test_discover_names_the_hub_fix_and_create_unblocks_the_next_one(scoped, tmp_path):
    root, _folder_alpha, _app, _parents = scoped
    folder = _folder(tmp_path, "fresh", "schema_version: 1\nbrain: brain\nslug: gamma\n")
    row = _only(_discover(tmp_path, folder, current=root))
    assert row.verdict.reason == "hub_missing"
    assert row.command.startswith("brain workspace create --brain brain")
    run_fix("hub_missing", row.command, folder, tmp_path, vault=root)
    row = _only(_discover(tmp_path, folder, current=root))
    assert row.verdict.reason == "unregistered" and row.command.startswith("brain workspace register")


def test_discover_reports_an_unlinked_folder_as_unbound_with_its_manual_fix(scoped, tmp_path):
    root, _folder_alpha, _app, _parents = scoped
    folder = _folder(tmp_path, "local", "schema_version: 1\ndefaults:\n  tags: [x]\n")
    row = _only(_discover(tmp_path, folder, current=root))
    assert (row.verdict.reason, row.command, row.brain) == ("unbound", None, None)
    assert row.message == f"The selected folder {folder} has no workspace binding. {row.verdict.details.manual_fix}"
