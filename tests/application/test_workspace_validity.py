"""One validator: a bound folder is valid only when every check passes, and every refusal's fix is run.

The check order is metadata, the Brain, the hub, hub policy and local
defaults, registration, then the current schema. Each condition below is set
up on a real Brain; its verdict is taken through the selected-Brain
classifier, and each command the refusal names is decoded through the CLI
parser and the catalogue, run with the refusing folder as the workspace, and
the folder is classified again.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

import compile_router
import vault_registry
import workspace_registry
from _application.artefact.archive import ArtefactArchiveRequest
from _application.artefact.create import ArtefactCreateRequest
from _application.artefact.read import ArtefactReadRequest
from _application.artefact.set_status import ArtefactSetStatusRequest
from _application.registry import current_request_resolver
from _application.vault.check import VaultCheckRequest
from _application.workspace.create import WorkspaceCreateRequest
from _bootstrap.workspace_binding import (LinkVerdict, classify_link, read_workspace_manifest,
                                          read_workspace_metadata, workspace_upgrade_guidance)
from _bootstrap.workspace_validity import BUILDERS, resolve_selected_workspace_binding
from _common import parse_frontmatter, serialize_frontmatter
from _common._workspace import BindingObservation, BindingState, InvalidBindingCause, resolve_workspace_binding
from _common._yaml import dump_mapping_text
from _launcher.adapter import LauncherAdapter
from _launcher.contracts import Ok as LauncherOk
from _launcher.owners import LAUNCHER_OWNERS
from _lifecycle.workspace_checks import workspace_findings
from _local_cli import main as cli_main
from brain_test_support import caller_application, launcher_context, register_other_brain
from command_application import application_for
from launcher_catalogue import LAUNCHER_CATALOGUE
from session import build_session_model

Cause = InvalidBindingCause
POSIX_USER = os.name != "nt" and not (hasattr(os, "geteuid") and os.geteuid() == 0)


# ---------------------------------------------------------------------------
# Verdicts, condition helpers and the fix runner
# ---------------------------------------------------------------------------

def _router(root):
    """The persisted router, exactly as the fixes will read it, stale or not."""
    return json.loads((Path(root) / ".brain/local/compiled-router.json").read_text())


def _recompile(root):
    compile_router.persist_compiled_router(str(root), compile_router.compile(str(root)))


def verdict(root, folder, *, explicit=False):
    return resolve_selected_workspace_binding(root, _router(root), read_workspace_metadata(folder), explicit=explicit)


def _write_manifest(folder, data):
    path = folder / ".brain/local/workspace.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(dump_mapping_text(data) if isinstance(data, dict) else data)


def _manifest(folder, **changes):
    data = read_workspace_manifest(folder)
    data.update(changes)
    _write_manifest(folder, data)


def _older(folder, slug="alpha", **extra):
    """The older unversioned top-level shape a v0.53-era writer left."""
    _write_manifest(folder, {"brain": "brain", "slug": slug, **extra})


def _hub_path(root, key="alpha"):
    return Path(root) / _router(root)["artefact_index"][f"workspace/{key}"]["path"]


def _hub(root, key="alpha", **changes):
    path = _hub_path(root, key)
    fields, body = parse_frontmatter(path.read_text())
    fields.update(changes)
    path.write_text(serialize_frontmatter(fields, body=body))
    _recompile(root)


def _invalid_row_registry(root, rows):
    """A registry whose ``rows`` are valid and which holds one more row naming no usable folder."""
    registrations = {path: {"slug": slug, "path": path} for path, slug in rows.items()}
    registrations["/nowhere/invalid"] = {"slug": "Not A Key", "path": "/nowhere/invalid"}
    (Path(root) / workspace_registry.REGISTRY_REL).write_text(
        json.dumps({"schema_version": 1, "registrations": registrations}) + "\n")


def _stale_row(tmp_path, brain_id="ghost"):
    """A registered Brain whose folder is no longer a Brain."""
    ghost = register_other_brain(tmp_path, brain_id)
    (ghost / ".brain-core/VERSION").unlink()
    (ghost / ".brain-core").rmdir()
    return ghost


def _second_brain(baseline, tmp_path, brain_id="claimant"):
    """A second full, registered Brain on this machine."""
    from command_vault import clone_command_vault

    other = clone_command_vault(baseline, tmp_path / brain_id).vault_root
    vault_registry.register(other, brain_id)
    return other


def _selected_vault(common):
    if common.brain_id is not None:
        return Path(vault_registry.require_live(common.brain_id)).resolve()
    return Path(common.vault).resolve() if common.vault is not None else None


# Every (reason, command words) a builder can emit; run_fix refuses any other.
OFFERED = {
    ("brain_unregistered", "register"),
    ("brain_stale", "registry remove-stale"), ("brain_stale", "unregister"),
    ("hub_missing", "runtime refresh-router"), ("hub_missing", "workspace create"),
    ("hub_policy_invalid", "workspace update-policy"),
    ("local_defaults_invalid", "workspace update-metadata"),
    ("unregistered", "workspace register"), ("unregistered", "workspace upgrade"),
    ("registration_mismatch", "workspace unregister"),
    ("claimed_elsewhere", "workspace unregister"),
    ("claims_incomplete", "registry remove-stale"), ("claims_incomplete", "workspace repair-registry"),
    ("workspace_registry_invalid", "workspace repair-registry"),
    ("workspace_registry_unreadable", "workspace repair-registry"),
    ("upgrade_required", "workspace upgrade"),
}


def run_fix(reason, command, folder, tmp_path, *, vault=None):
    """Decode ``command`` through the CLI parser and the catalogue, then run it with ``folder`` as the workspace.

    ``vault`` is the Brain the command must select, when it selects one; a
    wrong selector would otherwise run against the wrong Brain unnoticed.
    """
    argv = shlex.split(command)
    assert argv[0] == "brain", command
    common, words = cli_main._parse_common(argv[1:])
    assert (reason, " ".join(words)) in OFFERED, (reason, command)
    if common.workspace is not None:
        assert Path(common.workspace) == folder, command
    payload = json.loads(common.request_json) if common.request_json else {}
    target = _selected_vault(common)
    if vault is not None and target is not None:
        assert target == Path(vault).resolve(), command
    launcher = cli_main._launcher_entry_for_argv(words)
    # Every fix runs from the refusing folder, whether or not the command names it.
    if launcher is not None:
        ctx = launcher_context(tmp_path, target, folder)
        result = LauncherAdapter(LAUNCHER_CATALOGUE, LAUNCHER_OWNERS).invoke(ctx, launcher.command_id, payload).result
        assert isinstance(result, LauncherOk), (command, result)
        return result
    assert len(words) == 2 and target is not None, command
    request = current_request_resolver().resolve(".".join(words), payload)
    result = caller_application(target, folder).invoke(request)
    assert result.status == "ok", (command, result)
    return result


def run_next(root, folder, tmp_path, *, vault=None):
    """Run the current refusal's first command; return the reason it fixed."""
    details = verdict(root, folder).details
    run_fix(details.reason, details.next_commands[0], folder, tmp_path, vault=vault or root)
    return details.reason


def run_fixes(root, folder, tmp_path):
    """Run each refusal's command until the folder is valid; return the reasons seen, in order."""
    seen = []
    for _ in range(6):
        current = verdict(root, folder)
        if current.state in {BindingState.VALID, BindingState.TERMINAL_INACTIVE}:
            return seen
        details = current.details
        assert details.next_commands, (details.reason, details.manual_fix)
        seen.append(details.reason)
        run_fix(details.reason, details.next_commands[0], folder, tmp_path,
                vault=None if details.reason in {"claimed_elsewhere", "claims_incomplete"} else root)
    raise AssertionError(f"fixes did not converge: {seen}")


# ---------------------------------------------------------------------------
# The classifier's own contract
# ---------------------------------------------------------------------------

def test_every_reason_has_one_builder():
    # An unreadable router is not a check's reason: no check runs, and its verdict has its own builder.
    assert set(BUILDERS) == set(InvalidBindingCause) - {InvalidBindingCause.ROUTER_UNAVAILABLE}


def test_classifier_contract_violations_raise_type_error(scoped):
    root, local, _app, _parents = scoped
    with pytest.raises(TypeError):
        resolve_workspace_binding([], None)
    with pytest.raises(TypeError):
        resolve_workspace_binding({}, {"brain": "brain"})
    metadata = read_workspace_metadata(local).observation
    with pytest.raises(TypeError, match="Brain"):
        resolve_workspace_binding(_router(root), BindingObservation(metadata, False, None, None, None))


def test_a_valid_folder_and_an_unconfigured_one(scoped, tmp_path):
    root, local, _app, _parents = scoped
    assert verdict(root, local).state is BindingState.VALID
    bare = tmp_path / "bare"
    bare.mkdir()
    assert verdict(root, bare).state is BindingState.UNCONFIGURED
    unbound = verdict(root, bare, explicit=True).details
    assert (unbound.reason, unbound.next_commands) == ("unbound", ())
    _write_manifest(bare, {"schema_version": 1, "defaults": {"tags": ["x"]}})
    assert verdict(root, bare).state is BindingState.UNCONFIGURED


def test_a_programming_error_while_resolving_the_brain_propagates(scoped, monkeypatch):
    root, local, _app, _parents = scoped

    def broken(_entries, _brain_id, **_options):
        raise RuntimeError("programming error")

    monkeypatch.setattr(vault_registry, "require_live_in", broken)
    with pytest.raises(RuntimeError, match="programming error"):
        verdict(root, local)
    with pytest.raises(TypeError, match="workspace_verdict"):
        # A selected folder is classified once, by its caller; the checks never classify it again.
        workspace_findings(root, _router(root), workspace_dir=local)


# ---------------------------------------------------------------------------
# (1) Metadata
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("content,cause,field", [
    ("brain: [unclosed\n", Cause.MALFORMED_MANIFEST, None),
    (b"brain: brain\nslug: \xff\n", Cause.MALFORMED_MANIFEST, None),
    ({"brain": "brain", "slug": "alpha", "links": "not-a-mapping"}, Cause.MALFORMED_MANIFEST, "links"),
    ({"schema_version": 1, "brain": "brain", "slug": "bad/path"}, Cause.MALFORMED_BINDING, "slug"),
    ({"schema_version": 1, "slug": "alpha"}, Cause.MALFORMED_BINDING, "brain"),
    ({"schema_version": 0, "brain": "brain", "slug": "alpha"}, Cause.INVALID_VERSION, "schema_version"),
    ({"schema_version": 99, "brain": "brain", "slug": "alpha"}, Cause.FUTURE_VERSION, "schema_version"),
], ids=["yaml", "not-utf8", "links", "slug", "no-brain", "invalid-version", "future-version"])
def test_unusable_metadata_names_the_file_and_key_and_no_command(scoped, content, cause, field):
    root, local, _app, _parents = scoped
    # Every later check fails too: no row.
    workspace_registry.save_registry(root, {})
    _write_manifest(local, content)
    result = verdict(root, local)
    details = result.details
    assert (result.cause, details.field) == (cause, field)
    assert details.next_commands == () and details.remediation_command == ""
    assert str(local / ".brain/local/workspace.yaml") in details.message
    # The manual fix: remove the file. A selected folder is then unbound.
    (local / ".brain/local/workspace.yaml").unlink()
    assert verdict(root, local, explicit=True).cause is Cause.UNBOUND
    assert verdict(root, local).state is BindingState.UNCONFIGURED


def test_the_legacy_manifest_actually_read_is_named(scoped):
    root, local, _app, _parents = scoped
    (local / ".brain/local/workspace.yaml").unlink()
    legacy = local / ".brain/workspace.yaml"
    legacy.write_text("schema_version: 0\nbrain: brain\nslug: alpha\n")
    assert str(legacy) in verdict(root, local).details.message


@pytest.mark.skipif(not POSIX_USER, reason="permission refusal requires non-root POSIX")
def test_an_unreadable_manifest_is_its_own_reason(scoped):
    root, local, _app, _parents = scoped
    manifest = local / ".brain/local/workspace.yaml"
    manifest.chmod(0)
    try:
        details = verdict(root, local).details
        assert details.reason == "manifest_unreadable" and details.next_commands == ()
        assert str(manifest) in details.manual_fix
    finally:
        manifest.chmod(0o644)
    assert verdict(root, local).state is BindingState.VALID


def test_a_future_schema_names_no_host_command(scoped):
    root, local, _app, _parents = scoped
    _manifest(local, schema_version=99)
    details = verdict(root, local).details
    assert details.next_commands == () and "brain upgrade" in details.manual_fix
    assert details.compatibility is None and details.detected_version == 99


# ---------------------------------------------------------------------------
# (2) The Brain decision table
# ---------------------------------------------------------------------------

def test_brain_unregistered_runs_brain_register(scoped, tmp_path):
    root, local, _app, _parents = scoped
    vault_registry.unregister(root)
    details = verdict(root, local).details
    assert (details.reason, details.field) == ("brain_unregistered", "brain")
    assert details.next_commands == (vault_registry.register_guidance(root, brain_id="brain"),)
    assert run_fixes(root, local, tmp_path) == ["brain_unregistered"]


def test_a_stale_row_runs_its_recovery_then_registers(scoped, tmp_path):
    root, local, _app, _parents = scoped
    vault_registry.unregister(root)
    _stale_row(tmp_path)
    _manifest(local, brain="ghost")
    details = verdict(root, local).details
    assert details.reason == "brain_stale"
    assert details.next_commands == ("brain registry remove-stale",)
    assert "every stale Brain row" in details.message
    run_next(root, local, tmp_path)
    after = verdict(root, local).details
    assert after.reason == "brain_unregistered"
    assert after.next_commands == (vault_registry.register_guidance(root, brain_id="ghost"),)


@pytest.mark.parametrize("blocked", ["removable", "none"])
def test_a_blocked_stale_row_names_its_single_row_recovery_or_none(scoped, tmp_path, monkeypatch, blocked):
    root, local, _app, _parents = scoped
    vault_registry.unregister(root)
    ghost = _stale_row(tmp_path)
    _manifest(local, brain="ghost")
    refusal = vault_registry.RemovalRefusal("another stale row is held", vault_registry.MANUAL_RECOVERY)
    blocker = "ghost" if blocked == "none" else "blocker"
    monkeypatch.setattr(vault_registry, "prune_refusals", lambda entries: {blocker: refusal})
    details = verdict(root, local).details
    assert details.reason == "brain_stale" and "every stale Brain row" not in details.message
    if blocked == "none":
        assert details.next_commands == () and details.manual_fix
        return
    assert details.next_commands == (vault_registry.unregister_guidance(str(ghost.resolve())),)
    run_next(root, local, tmp_path)
    assert verdict(root, local).cause is Cause.BRAIN_UNREGISTERED


@pytest.mark.parametrize("cell", ["live-elsewhere", "live-elsewhere-selected-unregistered",
                                  "none-selected-registered", "stale-selected-registered", "not-local"])
def test_brain_mismatch_cells_name_no_command(scoped, tmp_path, cell):
    root, local, _app, _parents = scoped
    if cell.startswith("live-elsewhere"):
        other = register_other_brain(tmp_path, "other")
        _manifest(local, brain="other")
        if cell.endswith("unregistered"):
            vault_registry.unregister(root)
    elif cell == "none-selected-registered":
        _manifest(local, brain="nobody")
    elif cell == "not-local":
        with open(vault_registry.registry_path(), "a", encoding="utf-8") as registry:
            registry.write("far\tremote\thttps://brain.example\n")
        _manifest(local, brain="far")
    else:
        _stale_row(tmp_path)
        _manifest(local, brain="ghost")
    details = verdict(root, local).details
    assert (details.reason, details.field, details.next_commands) == ("brain_mismatch", "brain", ())
    if cell.startswith("live-elsewhere"):
        assert str(other) in details.manual_fix
    if cell == "not-local":
        assert "not a local Brain" in details.manual_fix


@pytest.mark.skipif(not POSIX_USER, reason="permission refusal requires non-root POSIX")
def test_an_unreadable_vault_registry_names_the_file(scoped):
    root, local, _app, _parents = scoped
    registry = Path(vault_registry.registry_path())
    registry.chmod(0)
    try:
        details = verdict(root, local).details
    finally:
        registry.chmod(0o644)
    assert details.reason == "vault_registry_unreadable" and details.next_commands == ()
    assert str(registry) in details.manual_fix


# ---------------------------------------------------------------------------
# (3) The hub
# ---------------------------------------------------------------------------

def test_a_missing_hub_runs_workspace_create(scoped, tmp_path):
    root, local, _app, _parents = scoped
    _manifest(local, slug="nope", defaults={})
    details = verdict(root, local).details
    assert (details.reason, details.field) == ("hub_missing", "slug")
    run_next(root, local, tmp_path)
    assert verdict(root, local).cause is Cause.REGISTRATION_MISMATCH


def test_a_hub_deleted_out_of_band_refreshes_the_router_then_creates(scoped, tmp_path):
    root, local, _app, _parents = scoped
    _hub_path(root).unlink()
    details = verdict(root, local).details
    assert details.reason == "hub_missing" and "runtime refresh-router" in details.next_commands[0]
    run_next(root, local, tmp_path)
    after = verdict(root, local).details
    assert after.reason == "hub_missing" and "workspace create" in after.next_commands[0]
    assert run_fixes(root, local, tmp_path) == ["hub_missing"]


@pytest.mark.parametrize("change,field", [({"type": "living/project"}, "type"),
                                          ({"workspace": "workspace/beta"}, "workspace"),
                                          ({"parent": "project/vanished"}, "parent")])
def test_an_invalid_hub_identity_names_the_field_and_no_command(scoped, change, field):
    root, local, _app, _parents = scoped
    _hub(root, **change)
    details = verdict(root, local).details
    assert (details.reason, details.field, details.next_commands) == ("hub_invalid", field, ())


def test_a_non_standard_hub_file_names_vault_repair_text_from_the_vault(scoped, tmp_path):
    root, local, _app, _parents = scoped
    hub = _hub_path(root)
    # A UTF-16 hub is left out of the identity index; its byte-order mark is a clear-text code.
    hub.write_bytes(hub.read_text().encode("utf-16"))
    _recompile(root)
    details = verdict(root, local).details
    assert (details.reason, details.field, details.next_commands) == ("hub_invalid", None, ())
    assert str(hub.relative_to(root)) in details.message
    repair = details.manual_fix.split("Run ", 1)[1].split(" from the vault", 1)[0]
    # The manual fix runs from the vault, not from the refusing folder.
    common, words = cli_main._parse_common(shlex.split(repair)[1:])
    request = current_request_resolver().resolve(".".join(words), json.loads(common.request_json))
    assert application_for(root).invoke(request).status == "ok"
    _recompile(root)
    assert verdict(root, local).state is BindingState.VALID


def test_a_hub_file_no_conversion_can_read_blocks_every_workspace(scoped):
    root, local, _app, _parents = scoped
    hub = _hub_path(root)
    hub.write_bytes(hub.read_bytes().replace(b"type:", b"note: \xff\ntype:", 1))
    _recompile(root)
    assert "workspace/alpha" not in _router(root)["artefact_index"]
    details = verdict(root, local).details
    assert (details.reason, details.field, details.next_commands) == ("hub_invalid", None, ())
    assert str(hub.relative_to(root)) in details.message and "any workspace" in details.message
    # workspace create would refuse on the same file, which is why it is not offered.
    assert application_for(root).invoke(WorkspaceCreateRequest("alpha")).status == "error"


def test_an_unreadable_archived_file_blocks_create_and_names_the_file(scoped):
    root, local, _app, _parents = scoped
    vault = application_for(root)
    archived = root / "_Archive/Workspaces/20260101-broken.md"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_bytes(b"---\ntype: living/workspace\nkey: \xff\n---\n# Broken\n")
    refused = vault.invoke(WorkspaceCreateRequest("gamma"))
    assert refused.status == "error" and "_Archive/Workspaces/20260101-broken.md" in refused.error.message
    _manifest(local, slug="gamma", defaults={})
    details = verdict(root, local).details
    assert (details.reason, details.next_commands) == ("hub_invalid", ())
    assert "_Archive/Workspaces/20260101-broken.md" in details.manual_fix


@pytest.mark.parametrize("state,next_reason", [("unregistered", "unregistered"),
                                               ("outdated", "upgrade_required"), ("archived", None)])
def test_an_inactive_hub_is_hub_inactive_unless_registered_and_current(scoped, tmp_path, state, next_reason):
    root, local, _app, _parents = scoped
    vault = application_for(root)
    hub = _hub_path(root)
    archived = root / "_Archive/Workspaces" / hub.name
    if state == "archived":
        # Out of band: alpha still has members, so the archive command itself would refuse.
        archived.parent.mkdir(parents=True, exist_ok=True)
        hub.rename(archived)
        _recompile(root)
    else:
        assert vault.invoke(ArtefactSetStatusRequest("workspace/alpha", "completed")).status == "ok"
    if state == "unregistered":
        workspace_registry.save_registry(root, {})
    elif state == "outdated":
        _older(local, defaults={"parent": "project/local", "tags": ["local", "both"]})
    details = verdict(root, local).details
    assert (details.reason, details.next_commands) == ("hub_inactive", ())
    # The manual fix: reactivate or unarchive from the vault; the next call names the next fix.
    if state == "archived":
        archived.rename(hub)
    else:
        assert vault.invoke(ArtefactSetStatusRequest("workspace/alpha", "active")).status == "ok"
    _recompile(root)
    after = verdict(root, local)
    assert after.cause == (None if next_reason is None else Cause(next_reason))
    run_fixes(root, local, tmp_path)
    assert verdict(root, local).state is BindingState.VALID


@pytest.mark.parametrize("fault", ["hub-policy", "local-defaults"])
def test_an_inactive_hub_on_a_registered_current_folder_reads_and_refuses_scoped_mutation(scoped, fault):
    root, local, _app, _parents = scoped
    assert application_for(root).invoke(ArtefactSetStatusRequest("workspace/alpha", "completed")).status == "ok"
    if fault == "hub-policy":
        _hub(root, default_parent="project/vanished")
    else:
        _manifest(local, defaults={"parent": "workspace/beta"})
    assert verdict(root, local).state is BindingState.TERMINAL_INACTIVE
    session = build_session_model(_router(root), str(root), workspace_dir=str(local),
                                  workspace_verdict=verdict(root, local, explicit=True))
    assert session["workspace_configuration"]["binding_status"] == "terminal_inactive"
    app = application_for(root, workspace_dir=local)
    assert app.invoke(ArtefactReadRequest("workspace/alpha")).status == "ok"
    refused = app.invoke(ArtefactCreateRequest("living/design", "Subject", key="subject"))
    assert refused.status == "error" and "Reactivate workspace/alpha" in refused.error.message


def test_workspace_create_refuses_a_key_held_by_an_archived_hub(scoped):
    root, _local, _app, _parents = scoped
    vault = application_for(root)
    assert vault.invoke(WorkspaceCreateRequest("gamma")).status == "ok"
    assert vault.invoke(ArtefactArchiveRequest("workspace/gamma")).status == "ok"
    refused = vault.invoke(WorkspaceCreateRequest("gamma"))
    assert refused.status == "error" and "archived hub" in refused.error.message
    assert "workspace/gamma" not in _router(root)["artefact_index"]


# ---------------------------------------------------------------------------
# (4) Hub policy and local defaults
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("changes,fields", [({"default_parent": "project/vanished"}, ("default_parent",)),
                                            ({"default_tags": "not-a-list"}, ("default_tags",)),
                                            ({"default_parent": "project/vanished", "default_tags": "x"},
                                             ("default_parent", "default_tags"))])
def test_hub_policy_clears_exactly_the_failing_fields(scoped, tmp_path, changes, fields):
    root, local, _app, _parents = scoped
    before = parse_frontmatter(_hub_path(root).read_text())[0]
    _hub(root, **changes)
    details = verdict(root, local).details
    assert (details.reason, details.fields) == ("hub_policy_invalid", fields)
    run_next(root, local, tmp_path)
    after = parse_frontmatter(_hub_path(root).read_text())[0]
    for name in {"default_parent", "default_tags"} - set(fields):
        assert after.get(name) == before.get(name)
    assert verdict(root, local).state is BindingState.VALID


@pytest.mark.parametrize("defaults,fields", [({"parent": "workspace/beta", "tags": ["local"]}, ("defaults.parent",)),
                                             ({"parent": "project/local", "tags": "x"}, ("defaults.tags",)),
                                             ({"parent": "workspace/beta", "tags": "x"},
                                              ("defaults.parent", "defaults.tags"))])
def test_local_defaults_clear_exactly_the_failing_fields(scoped, tmp_path, defaults, fields):
    root, local, _app, _parents = scoped
    _manifest(local, defaults=defaults)
    details = verdict(root, local).details
    assert (details.reason, details.fields) == ("local_defaults_invalid", fields)
    run_next(root, local, tmp_path)
    kept = read_workspace_manifest(local).get("defaults", {})
    if "defaults.tags" not in fields:
        assert kept.get("tags") == defaults["tags"]
    if "defaults.parent" not in fields:
        assert kept.get("parent") == defaults["parent"]
    assert verdict(root, local).state is BindingState.VALID


def test_local_defaults_that_are_not_a_mapping_name_no_command(scoped):
    root, local, _app, _parents = scoped
    _manifest(local, defaults="not-a-mapping")
    details = verdict(root, local).details
    assert (details.reason, details.fields, details.next_commands) == ("local_defaults_invalid", ("defaults",), ())


# ---------------------------------------------------------------------------
# (5) Registration and (6) the current schema
# ---------------------------------------------------------------------------

def test_an_unregistered_current_folder_runs_register(scoped, tmp_path):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    details = verdict(root, local).details
    assert details.reason == "unregistered" and "workspace register" in details.next_commands[0]
    assert details.compatibility == "current"
    assert run_fixes(root, local, tmp_path) == ["unregistered"]


@pytest.mark.parametrize("registered", [False, True])
def test_outdated_metadata_runs_upgrade_registered_or_not(scoped, tmp_path, registered):
    root, local, _app, _parents = scoped
    _older(local)
    if not registered:
        workspace_registry.save_registry(root, {})
    details = verdict(root, local).details
    assert details.reason == ("upgrade_required" if registered else "unregistered")
    assert details.next_commands == (f"brain workspace upgrade --brain brain --workspace {local}",)
    assert (details.compatibility, details.detected_version, details.supported_version) == ("legacy", None, 1)
    if registered:
        assert details.message == workspace_upgrade_guidance(local, read_workspace_manifest(local))
    assert run_fixes(root, local, tmp_path) == [details.reason]


def test_a_registration_for_another_key_unregisters_then_registers_the_declared_key(scoped, tmp_path):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {"beta": {"path": workspace_registry.canonical_path(local)}})
    details = verdict(root, local).details
    assert details.reason == "registration_mismatch"
    unregistered = run_fix(details.reason, details.next_commands[0], local, tmp_path, vault=root)
    assert read_workspace_manifest(local)["slug"] == "alpha"
    after = verdict(root, local).details
    assert after.reason == "unregistered" and '"slug":"alpha"' in after.next_commands[0]
    assert '"slug":"alpha"' in unregistered.warnings[0].message
    assert run_fixes(root, local, tmp_path) == ["unregistered"]


@pytest.mark.parametrize("hub", ["active", "inactive"])
@pytest.mark.parametrize("registry", ["absent", "unparseable", "invalid-rows"])
def test_an_embedded_workspace_needs_no_row_whatever_the_registry(scoped, hub, registry):
    root, local, _app, _parents = scoped
    embedded = root / workspace_registry.EMBEDDED_DATA_DIR / "alpha"
    _write_manifest(embedded, read_workspace_manifest(local))
    if registry == "absent":
        workspace_registry.save_registry(root, {})
    elif registry == "unparseable":
        (root / workspace_registry.REGISTRY_REL).write_text("{broken\n")
    else:
        _invalid_row_registry(root, {})
    if hub == "inactive":
        assert application_for(root).invoke(ArtefactSetStatusRequest("workspace/alpha", "completed")).status == "ok"
    expected = BindingState.VALID if hub == "active" else BindingState.TERMINAL_INACTIVE
    assert verdict(root, embedded).state is expected
    assert verdict(root, local).state is BindingState.CONFIGURED_INVALID


@pytest.mark.parametrize("state,next_cause", [("unregistered", Cause.UNREGISTERED),
                                              ("registered-outdated", Cause.UPGRADE_REQUIRED)])
def test_a_folder_claimed_by_another_brain_unregisters_it_there(scoped, command_vault_baseline, tmp_path,
                                                                state, next_cause):
    root, local, _app, _parents = scoped
    other = _second_brain(command_vault_baseline, tmp_path)
    workspace_registry.register_workspace(other, "alpha", local)
    if state == "unregistered":
        workspace_registry.save_registry(root, {})
    else:
        _older(local)
    details = verdict(root, local).details
    assert details.reason == "claimed_elsewhere"
    assert shlex.split(details.next_commands[0])[-4:] == ["--vault", str(other), "--workspace", str(local)]
    run_next(root, local, tmp_path, vault=other)
    assert verdict(root, local).cause is next_cause
    run_fixes(root, local, tmp_path)
    assert verdict(root, local).state is BindingState.VALID


@pytest.mark.parametrize("gap", ["unreachable", "stale", "invalid-rows"])
def test_another_brain_that_cannot_be_read_for_claims_names_its_recovery(scoped, command_vault_baseline,
                                                                         tmp_path, gap):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    if gap == "invalid-rows":
        other = _second_brain(command_vault_baseline, tmp_path)
        _invalid_row_registry(other, {})
    else:
        other = register_other_brain(tmp_path, "other")
        if gap == "unreachable":
            other.rename(tmp_path / "moved-away")
        else:
            (other / ".brain-core/VERSION").unlink()
    details = verdict(root, local).details
    assert details.reason == "claims_incomplete"
    assert run_fixes(root, local, tmp_path) == ["claims_incomplete", "unregistered"]


def test_an_unparseable_registry_in_another_brain_names_no_command(scoped, command_vault_baseline, tmp_path):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    other = _second_brain(command_vault_baseline, tmp_path)
    (other / workspace_registry.REGISTRY_REL).write_text("{broken\n")
    details = verdict(root, local).details
    assert (details.reason, details.next_commands) == ("claims_incomplete", ())
    assert str(other / workspace_registry.REGISTRY_REL) in details.manual_fix


def test_outdated_metadata_is_not_blocked_by_an_unreachable_brain(scoped, tmp_path):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    _older(local)
    register_other_brain(tmp_path, "other").rename(tmp_path / "moved-away")
    assert verdict(root, local).cause is Cause.UNREGISTERED
    assert run_fixes(root, local, tmp_path) == ["unregistered"]


@pytest.mark.parametrize("state,next_reason", [("unregistered", "unregistered"), ("outdated", "upgrade_required"),
                                               ("mismatched", "unregistered")])
def test_invalid_rows_elsewhere_block_a_fix_that_writes_the_registry(scoped, tmp_path, state, next_reason):
    root, local, _app, _parents = scoped
    folder = workspace_registry.canonical_path(local)
    elsewhere = str((tmp_path / "elsewhere").resolve())
    rows = {elsewhere: "beta"} if state == "unregistered" else {folder: "beta" if state == "mismatched" else "alpha"}
    if state == "outdated":
        _older(local)
    _invalid_row_registry(root, rows)
    assert verdict(root, local).details.reason == "workspace_registry_invalid"
    run_next(root, local, tmp_path)
    assert verdict(root, local).details.reason == next_reason
    run_fixes(root, local, tmp_path)
    assert verdict(root, local).state is BindingState.VALID


def test_a_registered_current_folder_with_its_own_valid_row_stays_valid_beside_invalid_rows(scoped):
    root, local, _app, _parents = scoped
    _invalid_row_registry(root, {workspace_registry.canonical_path(local): "alpha"})
    assert verdict(root, local).state is BindingState.VALID


def test_an_unparseable_registry_names_the_row_losing_rebuild(scoped, tmp_path):
    root, local, _app, _parents = scoped
    (root / workspace_registry.REGISTRY_REL).write_text("{broken\n")
    details = verdict(root, local).details
    assert details.reason == "workspace_registry_unreadable"
    assert '"allow_row_loss":true' in details.next_commands[0] and "discards every row" in details.message
    assert run_fixes(root, local, tmp_path) == ["workspace_registry_unreadable", "unregistered"]


def test_an_unsupported_registry_schema_names_no_command(scoped):
    root, local, _app, _parents = scoped
    (root / workspace_registry.REGISTRY_REL).write_text('{"schema_version": 2, "registrations": {}}\n')
    details = verdict(root, local).details
    assert (details.reason, details.next_commands) == ("workspace_registry_unreadable", ())
    assert "never rebuild" in details.manual_fix


@pytest.mark.skipif(not POSIX_USER, reason="permission refusal requires non-root POSIX")
def test_an_os_unreadable_registry_names_the_file(scoped):
    root, local, _app, _parents = scoped
    registry = root / workspace_registry.REGISTRY_REL
    registry.chmod(0)
    try:
        details = verdict(root, local).details
    finally:
        registry.chmod(0o644)
    assert (details.reason, details.next_commands) == ("workspace_registry_unreadable", ())
    assert str(registry) in details.manual_fix


# ---------------------------------------------------------------------------
# Compound faults and the agent-skills reproduction
# ---------------------------------------------------------------------------

def test_outdated_metadata_with_a_missing_hub_reports_the_hub_first(scoped):
    root, local, _app, _parents = scoped
    _older(local, slug="nope")
    workspace_registry.save_registry(root, {})
    assert verdict(root, local).cause is Cause.HUB_MISSING


@pytest.mark.parametrize("registration", ["unregistered", "outdated", "invalid-rows"])
@pytest.mark.parametrize("fault,first", [("hub-policy", "hub_policy_invalid"),
                                         ("local-defaults", "local_defaults_invalid"),
                                         ("hub-missing", "hub_missing")])
def test_hub_and_policy_fixes_succeed_beside_a_registration_fault(scoped, tmp_path, registration, fault, first):
    root, local, _app, _parents = scoped
    if fault == "hub-policy":
        _hub(root, default_parent="project/vanished", default_tags="x")
    elif fault == "local-defaults":
        _manifest(local, defaults={"parent": "workspace/beta", "tags": "x"})
    else:
        _manifest(local, slug="fresh", defaults={})
    if registration == "outdated":
        manifest = read_workspace_manifest(local)
        _older(local, slug=manifest["slug"], **({"defaults": manifest["defaults"]} if "defaults" in manifest else {}))
    elif registration == "unregistered":
        workspace_registry.save_registry(root, {})
    else:
        _invalid_row_registry(root, {str((tmp_path / "elsewhere").resolve()): "beta"})
    seen = run_fixes(root, local, tmp_path)
    assert seen[0] == first
    assert verdict(root, local).state is BindingState.VALID


def test_the_agent_skills_folder_is_fixed_by_create_then_upgrade(command_vault_clone, tmp_path):
    """An older top-level manifest, no hub and no row: create, then upgrade, then ordinary use."""
    root = command_vault_clone.vault_root
    vault_registry.register(root, "brain")
    local = tmp_path / "agent-skills"
    _write_manifest(local, "brain: brain\nslug: agent-skills\n")
    _recompile(root)
    assert run_fixes(root, local, tmp_path) == ["hub_missing", "unregistered"]
    created = application_for(root, workspace_dir=local).invoke(
        ArtefactCreateRequest("living/design", "Skill Notes", key="skill-notes"))
    assert created.status == "ok", created


# ---------------------------------------------------------------------------
# Every offered command is run
# ---------------------------------------------------------------------------

def _blocked_stale(ctx):
    vault_registry.unregister(ctx.root)
    _stale_row(ctx.tmp)
    _manifest(ctx.local, brain="ghost")
    refusal = vault_registry.RemovalRefusal("another stale row is held", vault_registry.MANUAL_RECOVERY)
    ctx.monkeypatch.setattr(vault_registry, "prune_refusals", lambda entries: {"blocker": refusal})


def _incomplete_claims(ctx, gap):
    workspace_registry.save_registry(ctx.root, {})
    if gap == "invalid-rows":
        _invalid_row_registry(_second_brain(ctx.baseline, ctx.tmp), {})
    else:
        (register_other_brain(ctx.tmp, "other") / ".brain-core/VERSION").unlink()


FIX_CASES = {
    ("brain_unregistered", "register"): lambda ctx: vault_registry.unregister(ctx.root),
    ("brain_stale", "registry remove-stale"): lambda ctx: (vault_registry.unregister(ctx.root), _stale_row(ctx.tmp),
                                                           _manifest(ctx.local, brain="ghost")),
    ("brain_stale", "unregister"): _blocked_stale,
    ("hub_missing", "runtime refresh-router"): lambda ctx: _hub_path(ctx.root).unlink(),
    ("hub_missing", "workspace create"): lambda ctx: _manifest(ctx.local, slug="nope", defaults={}),
    ("hub_policy_invalid", "workspace update-policy"): lambda ctx: _hub(ctx.root, default_parent="project/vanished"),
    ("local_defaults_invalid", "workspace update-metadata"): lambda ctx: _manifest(
        ctx.local, defaults={"parent": "workspace/beta"}),
    ("unregistered", "workspace register"): lambda ctx: workspace_registry.save_registry(ctx.root, {}),
    ("unregistered", "workspace upgrade"): lambda ctx: (workspace_registry.save_registry(ctx.root, {}),
                                                        _older(ctx.local)),
    ("registration_mismatch", "workspace unregister"): lambda ctx: workspace_registry.save_registry(
        ctx.root, {"beta": {"path": workspace_registry.canonical_path(ctx.local)}}),
    ("claimed_elsewhere", "workspace unregister"): lambda ctx: (
        workspace_registry.register_workspace(_second_brain(ctx.baseline, ctx.tmp), "alpha", ctx.local),
        workspace_registry.save_registry(ctx.root, {})),
    ("claims_incomplete", "registry remove-stale"): lambda ctx: _incomplete_claims(ctx, "stale"),
    ("claims_incomplete", "workspace repair-registry"): lambda ctx: _incomplete_claims(ctx, "invalid-rows"),
    ("workspace_registry_invalid", "workspace repair-registry"): lambda ctx: _invalid_row_registry(ctx.root, {}),
    ("workspace_registry_unreadable", "workspace repair-registry"): lambda ctx: (
        ctx.root / workspace_registry.REGISTRY_REL).write_text("{broken\n"),
    ("upgrade_required", "workspace upgrade"): lambda ctx: _older(ctx.local),
}
# The reason each fix leaves behind, in check order; None when the folder is then valid.
NEXT_REASON = {
    ("brain_unregistered", "register"): None,
    ("brain_stale", "registry remove-stale"): "brain_unregistered",
    ("brain_stale", "unregister"): "brain_unregistered",
    ("hub_missing", "runtime refresh-router"): "hub_missing",
    ("hub_missing", "workspace create"): "registration_mismatch",
    ("hub_policy_invalid", "workspace update-policy"): None,
    ("local_defaults_invalid", "workspace update-metadata"): None,
    ("unregistered", "workspace register"): None,
    ("unregistered", "workspace upgrade"): None,
    ("registration_mismatch", "workspace unregister"): "unregistered",
    ("claimed_elsewhere", "workspace unregister"): "unregistered",
    ("claims_incomplete", "registry remove-stale"): "unregistered",
    ("claims_incomplete", "workspace repair-registry"): "unregistered",
    ("workspace_registry_invalid", "workspace repair-registry"): "unregistered",
    ("workspace_registry_unreadable", "workspace repair-registry"): "unregistered",
    ("upgrade_required", "workspace upgrade"): None,
}
# Reasons whose only fix is manual; each is pinned by its own test above.
MANUAL_ONLY = {Cause.MANIFEST_UNREADABLE, Cause.MALFORMED_MANIFEST, Cause.MALFORMED_BINDING, Cause.INVALID_VERSION,
               Cause.FUTURE_VERSION, Cause.UNBOUND, Cause.BRAIN_MISMATCH, Cause.VAULT_REGISTRY_UNREADABLE,
               Cause.HUB_INVALID, Cause.HUB_INACTIVE}


# Not a check's reason: an unreadable router leaves the folder unclassified; its fix runs in test_workspace_composition.
PRECONDITIONS = {Cause.ROUTER_UNAVAILABLE}


def test_every_offered_command_has_a_fix_run_and_every_reason_is_covered():
    assert set(FIX_CASES) == set(NEXT_REASON) == OFFERED
    assert {Cause(reason) for reason, _verb in OFFERED} | MANUAL_ONLY | PRECONDITIONS == set(Cause)


@pytest.mark.parametrize("case", sorted(FIX_CASES), ids=lambda case: f"{case[0]}:{case[1]}")
def test_each_offered_command_runs_and_the_folder_moves_on(scoped, command_vault_baseline, tmp_path,
                                                           monkeypatch, case):
    root, local, _app, _parents = scoped
    reason, verb = case
    FIX_CASES[case](SimpleNamespace(root=root, local=local, tmp=tmp_path, baseline=command_vault_baseline,
                                    monkeypatch=monkeypatch))
    details = verdict(root, local).details
    common, words = cli_main._parse_common(shlex.split(details.next_commands[0])[1:])
    assert (details.reason, " ".join(words)) == case
    run_fix(reason, details.next_commands[0], local, tmp_path)
    after = verdict(root, local)
    assert (None if after.state is BindingState.VALID else after.details.reason) == NEXT_REASON[case]
    if NEXT_REASON[case] == reason:
        # A fix that leaves the same reason names a different next command (the router refresh, then the hub).
        assert after.details.next_commands[0] != details.next_commands[0]


# ---------------------------------------------------------------------------
# Every caller reports the same verdict
# ---------------------------------------------------------------------------

def _claimed(ctx):
    workspace_registry.register_workspace(_second_brain(ctx.baseline, ctx.tmp), "alpha", ctx.local)
    workspace_registry.save_registry(ctx.root, {})


CONDITIONS = {
    # The router precondition: nothing is classified, so no caller reports a check's reason; pinned on its own.
    Cause.ROUTER_UNAVAILABLE: None,
    Cause.MANIFEST_UNREADABLE: "chmod-manifest",
    Cause.MALFORMED_MANIFEST: lambda ctx: _manifest(ctx.local, links="not-a-mapping"),
    Cause.MALFORMED_BINDING: lambda ctx: _manifest(ctx.local, slug="bad/path"),
    Cause.INVALID_VERSION: lambda ctx: _manifest(ctx.local, schema_version=0),
    Cause.FUTURE_VERSION: lambda ctx: _manifest(ctx.local, schema_version=99),
    Cause.UNBOUND: lambda ctx: (ctx.local / ".brain/local/workspace.yaml").unlink(),
    Cause.BRAIN_UNREGISTERED: lambda ctx: vault_registry.unregister(ctx.root),
    Cause.BRAIN_STALE: lambda ctx: (vault_registry.unregister(ctx.root), _stale_row(ctx.tmp),
                                    _manifest(ctx.local, brain="ghost")),
    Cause.BRAIN_MISMATCH: lambda ctx: _manifest(ctx.local, brain="nobody"),
    Cause.VAULT_REGISTRY_UNREADABLE: "chmod",
    Cause.HUB_MISSING: lambda ctx: _manifest(ctx.local, slug="nope"),
    Cause.HUB_INVALID: lambda ctx: _hub(ctx.root, parent="project/vanished"),
    Cause.HUB_INACTIVE: lambda ctx: (
        application_for(ctx.root).invoke(ArtefactSetStatusRequest("workspace/alpha", "completed")),
        workspace_registry.save_registry(ctx.root, {})),
    Cause.HUB_POLICY_INVALID: lambda ctx: _hub(ctx.root, default_parent="project/vanished"),
    Cause.LOCAL_DEFAULTS_INVALID: lambda ctx: _manifest(ctx.local, defaults={"parent": "workspace/beta"}),
    Cause.UNREGISTERED: lambda ctx: workspace_registry.save_registry(ctx.root, {}),
    Cause.REGISTRATION_MISMATCH: lambda ctx: workspace_registry.save_registry(
        ctx.root, {"beta": {"path": workspace_registry.canonical_path(ctx.local)}}),
    Cause.CLAIMED_ELSEWHERE: _claimed,
    Cause.CLAIMS_INCOMPLETE: lambda ctx: _incomplete_claims(ctx, "stale"),
    Cause.WORKSPACE_REGISTRY_INVALID: lambda ctx: _invalid_row_registry(ctx.root, {}),
    Cause.WORKSPACE_REGISTRY_UNREADABLE: lambda ctx: (
        ctx.root / workspace_registry.REGISTRY_REL).write_text("{broken\n"),
    Cause.UPGRADE_REQUIRED: lambda ctx: _older(ctx.local),
}


def test_every_cause_has_a_caller_condition():
    assert set(CONDITIONS) == set(Cause)


def _verdicts(root, local, selected):
    """The binding verdict as session.start, vault.check and composition's refusal each report it."""
    from _command_interface.direct import WorkspaceCompatibilityError

    session = build_session_model(_router(root), str(root), workspace_dir=str(local),
                                  workspace_verdict=selected)["workspace_configuration"]
    app = application_for(root, workspace_dir=local)
    check = app.invoke(VaultCheckRequest(check="workspace_contract"))
    assert check.status == "ok", check
    raw = [item for item in workspace_findings(root, _router(root), workspace_dir=local, workspace_verdict=selected)
           if item["file"].startswith(str(local))]
    with pytest.raises(WorkspaceCompatibilityError) as refused:
        app.invoke(ArtefactCreateRequest("living/design", "Subject", key="subject"))
    return session, check.result.findings, raw, refused.value


@pytest.mark.parametrize("cause", [cause for cause, setup in CONDITIONS.items() if setup is not None],
                         ids=lambda cause: cause.value)
def test_each_caller_reports_the_reason_and_its_fix(scoped, command_vault_baseline, tmp_path, cause):
    root, local, _app, _parents = scoped
    setup = CONDITIONS[cause]
    registry = Path(vault_registry.registry_path())
    manifest = local / ".brain/local/workspace.yaml"
    if setup in {"chmod", "chmod-manifest"}:
        if not POSIX_USER:
            pytest.skip("permission refusal requires non-root POSIX")
        (registry if setup == "chmod" else manifest).chmod(0)
    else:
        setup(SimpleNamespace(root=root, local=local, tmp=tmp_path, baseline=command_vault_baseline))
    try:
        selected = verdict(root, local, explicit=True)
        session, findings, raw, refusal = _verdicts(root, local, selected)
    finally:
        registry.chmod(0o644)
        if manifest.exists():
            manifest.chmod(0o644)
    assert selected.cause is cause
    details = selected.details

    assert session["binding_status"] == "configured_invalid"
    assert session["guidance"] == details.message
    assert ("metadata_upgrade" in session) is (details.compatibility == "legacy")

    code = ("workspace_registry_missing" if cause in {Cause.UNREGISTERED, Cause.REGISTRATION_MISMATCH}
            else "workspace_binding_configured_invalid")
    mine = [item for item in findings if item.file and item.file.startswith(str(local))]
    assert [(item.code, item.severity) for item in mine] == [(code, "error")]
    [finding] = raw
    assert finding["evidence"] == {"reason": cause.value, "field": details.field, "workspace": selected.reference}
    assert finding["fix"] == details.fix

    assert refusal.details.reason == cause.value
    assert refusal.error.message == details.message


def test_session_start_shows_the_upgrade_block_for_outdated_metadata_whatever_the_reason(scoped):
    root, local, _app, _parents = scoped
    _older(local)
    workspace_registry.save_registry(root, {})
    session = build_session_model(_router(root), str(root), workspace_dir=str(local),
                                  workspace_verdict=verdict(root, local, explicit=True))["workspace_configuration"]
    assert session["metadata_upgrade"]["reason"] == "unregistered"
    assert session["metadata_upgrade"]["remediation_command"] == f"brain workspace upgrade --brain brain --workspace {local}"


# ---------------------------------------------------------------------------
# classify_link shares the Brain outcome
# ---------------------------------------------------------------------------

def test_classify_link_takes_the_shared_brain_outcome(scoped, tmp_path):
    root, local, _app, _parents = scoped
    assert classify_link(root, local, "alpha").verdict is LinkVerdict.MATCHES
    register_other_brain(tmp_path, "other")
    _manifest(local, brain="other")
    assert classify_link(root, local, "alpha").verdict is LinkVerdict.OTHER_BRAIN
    _stale_row(tmp_path)
    _manifest(local, brain="ghost")
    assert classify_link(root, local, "alpha").verdict is LinkVerdict.BRAIN_UNRESOLVED
