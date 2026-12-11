"""Host-local approvals compose native edits, receipts and existing registration."""

from dataclasses import replace
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cli"))

from _launcher.approvals import (ApprovalAction, ApprovalClient, ApprovalScope, ApprovalSurface,
                                 ApprovalsConfigureRequest, ApprovalsInspectRequest)
from _launcher import approval_management as manager
from test_launcher_agent_skill_owner import _invocation
from _bootstrap.approval_policy import CommandFact, snapshot
from _bootstrap.file_transaction import FileTransactionError
import vault_registry


@pytest.fixture
def configured(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core/VERSION").write_text("0.70.3")
    (vault / ".brain-core/approval-contract.json").write_text(json.dumps(snapshot((
        CommandFact("artefact.read", 1, "application", "observation", "artefact_read", ("artefact", "read")),
        CommandFact("access.request", 1, "application", "control", "access_request", ("access", "request")),
    ))))
    vault_registry.register(vault)
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/config.toml").write_text('[mcp_servers.brain]\ncommand="brain"\nargs=["mcp","serve"]\n')
    invocation = _invocation(tmp_path, home_dir=home, current_vault=vault)
    monkeypatch.setattr(manager, "_client_version", lambda client: "99.0.0")
    return invocation, home, vault


def request(*, surfaces=(ApprovalSurface.MCP,), **kwargs):
    return ApprovalsConfigureRequest(ApprovalClient.ALL, ApprovalScope.USER,
                                     surfaces, **kwargs)


def test_install_update_idempotence_and_ownership(configured):
    invocation, home, _ = configured
    first = invocation.invoke(request())
    assert first.status == "ok", first
    assert first.committed_effects
    before = (home / ".claude/settings.json").read_bytes()
    second = invocation.invoke(request())
    assert second.status == "ok", second
    assert not second.committed_effects
    assert (home / ".claude/settings.json").read_bytes() == before
    removed = invocation.invoke(request(action=ApprovalAction.REMOVE))
    assert removed.status == "ok", removed
    assert not manager.read_records(manager.FilePlan(), home)


def test_approval_configuration_leaves_transport_diagnostics_and_repair_current(configured):
    from _bootstrap import mcp_inventory, mcp_registration as registration
    from _bootstrap.file_transaction import FilePlan, apply_file_changes

    invocation, home, _ = configured
    binary = invocation._context.cli_binary
    path = home / ".codex/config.toml"
    path.write_text("")
    server = registration.stable_server_config(binary)
    clients = (registration.McpClient.CODEX,)
    scope = registration.McpScope.USER
    plan = registration._configure_plan(None, home, None, scope, clients, server)
    plan.validate()
    apply_file_changes(plan.changes())

    result = invocation.invoke(ApprovalsConfigureRequest(
        ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.MCP,)))
    assert result.status == "ok" and result.committed_effects, result
    before = path.read_bytes()
    inventory = mcp_inventory.inspect_registrations(home, (), binary)
    assert inventory["healthy"], inventory
    assert next(item for item in inventory["registrations"]
                if item["client"] == "codex")["state"] == "current"
    assert not registration._configure_plan(None, home, None, scope, clients, server, repair=True).changes()
    assert path.read_bytes() == before

    replacement = registration.stable_server_config(binary.parent / "new-brain")
    stale = mcp_inventory.inspect_registrations(home, (), binary.parent / "new-brain")
    assert next(item for item in stale["registrations"]
                if item["client"] == "codex")["state"] == "stale"
    plan = registration._configure_plan(None, home, None, scope, clients, replacement, repair=True)
    plan.validate()
    apply_file_changes(plan.changes())
    current = registration.observed_server(FilePlan(), registration.McpClient.CODEX, path)
    assert current["command"] == replacement["command"]
    assert current["tools"]["artefact_read"]["approval_mode"] == "approve"
    assert mcp_inventory.inspect_registrations(home, (), binary.parent / "new-brain")["healthy"]


def test_inspect_is_read_only_and_repair_does_not_opt_in(configured):
    invocation, home, _ = configured
    inspected = invocation.invoke(ApprovalsInspectRequest())
    assert inspected.status == "ok", inspected
    assert inspected.result.changed_paths
    assert not manager.ledger_path(home).exists()
    assert not (home / ".claude").exists()
    repaired = invocation.invoke(request(action=ApprovalAction.REPAIR))
    assert repaired.status == "ok", repaired
    assert not repaired.committed_effects


@pytest.mark.parametrize("deny_storage", [False, True])
def test_dry_run_needs_no_receipt_storage_or_policy_writes(configured, tmp_path, monkeypatch, deny_storage):
    from _launcher.invocation import LauncherInvocation
    from _local_cli.runtime import LauncherReceiptStore

    invocation, home, _ = configured
    storage = tmp_path / "outcomes"
    mkdir = Path.mkdir
    attempts = []
    def checked_mkdir(path, *args, **kwargs):
        if path == storage or storage in path.parents:
            attempts.append(path)
            if deny_storage:
                raise PermissionError("machine state is outside the sandbox")
        return mkdir(path, *args, **kwargs)
    monkeypatch.setattr(Path, "mkdir", checked_mkdir)
    context = replace(invocation._context, dry_run=True, receipt_writer=LauncherReceiptStore(storage))
    preview = LauncherInvocation(context, invocation._catalogue, invocation._owners).invoke(request())
    assert preview.status == "ok" and preview.result.complete
    assert preview.result.changed_paths and not preview.committed_effects
    assert attempts == [] and not storage.exists()
    assert not manager.ledger_path(home).exists()
    assert not (home / ".claude").exists()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("outcome", ["committed", "known_partial", "unknown"])
def test_actual_or_uncertain_effects_keep_durable_receipts(configured, tmp_path, dry_run, outcome):
    from _launcher.approvals import ApprovalsPayload
    from _launcher.contracts import Ok, Partial, Error, CommandError, ErrorCode, CommittedEffect, OutcomeReference, OutcomeUnknownDetails
    from _launcher.invocation import LauncherInvocation
    from _launcher.owners import LauncherOwners
    from _local_cli.runtime import LauncherReceiptStore

    invocation, _, _ = configured
    req = request()
    effects = (CommittedEffect(req.COMMAND_ID, "fixture-policy"),)
    error = CommandError(ErrorCode.CONFLICT, "fixture outcome")
    if outcome == "committed":
        result = Ok(req.COMMAND_ID, req.COMMAND_VERSION, ApprovalsPayload(manager.POLICY, (), ()), effects)
    elif outcome == "known_partial":
        result = Partial(req.COMMAND_ID, req.COMMAND_VERSION, error, effects)
    else:
        reference = OutcomeReference("fixture-unknown")
        error = CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN, "fixture outcome", OutcomeUnknownDetails(reference))
        result = Error(req.COMMAND_ID, req.COMMAND_VERSION, error, effects="unknown", outcome_reference=reference)
    owners = LauncherOwners(tuple(replace(o, executor=lambda *_: result) if o.command_id == req.COMMAND_ID else o
                                  for o in invocation._owners.entries))
    storage = tmp_path / "outcomes"
    context = replace(invocation._context, dry_run=dry_run, receipt_writer=LauncherReceiptStore(storage))
    tested = LauncherInvocation(context, invocation._catalogue, owners)
    assert tested.invoke(req) == result
    receipt = json.loads(next(storage.glob("*.json")).read_text())
    assert receipt["state"] == outcome
    unavailable = tmp_path / "not-a-directory"
    unavailable.write_text("receipt storage unavailable")
    failed = LauncherInvocation(replace(context, receipt_writer=LauncherReceiptStore(unavailable)), invocation._catalogue, owners).invoke(req)
    assert failed.status == "error" and failed.effects == "unknown"
    assert failed.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN


def test_unselected_surface_and_unrelated_settings_untouched(configured):
    invocation, home, _ = configured
    root = home / ".claude"
    root.mkdir()
    (root / "settings.json").write_text(json.dumps({"model": "opus", "permissions": {"ask": ["Read(secret)"]}}))
    result = invocation.invoke(ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.USER, (ApprovalSurface.MCP,)))
    assert result.status == "ok", result
    settings = json.loads((root / "settings.json").read_text())
    assert settings["model"] == "opus"
    assert "Read(secret)" in settings["permissions"]["ask"]
    assert not any(rule.startswith("Bash(") for rule in settings["permissions"]["allow"])


def test_pending_journal_blocks_writes_and_explicit_recovery_preserves_edits(configured, monkeypatch):
    invocation, home, _ = configured
    real = manager.apply_file_changes
    count = 0
    def interrupted(changes, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            real(changes[:1], **kwargs)
            raise RuntimeError("interrupted")
        return real(changes, **kwargs)
    monkeypatch.setattr(manager, "apply_file_changes", interrupted)
    result = invocation.invoke(request())
    assert result.status == "partial", result
    assert manager.journal_path(home).exists()
    monkeypatch.setattr(manager, "apply_file_changes", real)
    assert invocation.invoke(request()).status == "error"
    recovered = invocation.invoke(request(action=ApprovalAction.RECOVER, surfaces=(ApprovalSurface.MCP, ApprovalSurface.CLI)))
    assert recovered.status == "ok", recovered
    assert not manager.journal_path(home).exists()


def test_multi_scope_recovery_restores_only_selected_layout_before_ledger(configured, monkeypatch):
    invocation, home, vault = configured
    user_path = home / ".claude/settings.json"
    project_path = vault / ".claude/settings.json"
    plan = manager.FilePlan()
    plan.write_text(user_path, '{"permissions": {"allow": ["mcp__brain__artefact_read"]}}')
    plan.write_text(project_path, '{"permissions": {"ask": ["mcp__brain__access_request"]}}')
    manager._save_records(plan, home, {"fixture": {}})
    real = manager.apply_file_changes
    calls = 0
    def crash_after_writes(changes, **kwargs):
        nonlocal calls
        calls += 1
        real(changes, **kwargs)
        if calls == 2:
            raise RuntimeError("process stopped before receipt cleanup")
    monkeypatch.setattr(manager, "apply_file_changes", crash_after_writes)
    with pytest.raises(FileTransactionError):
        manager.commit(plan, home)
    monkeypatch.setattr(manager, "apply_file_changes", real)
    ledger_after = manager.ledger_path(home).read_bytes()
    request_user = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.USER,
                                             (ApprovalSurface.MCP,), action=ApprovalAction.RECOVER)
    refused = invocation.invoke(request_user)
    assert refused.status == "ok" and not refused.result.complete
    assert user_path.exists() and project_path.exists()
    assert "both MCP and CLI" in refused.result.targets[0].activation
    request_user = replace(request_user, surfaces=(ApprovalSurface.MCP, ApprovalSurface.CLI))
    first = invocation.invoke(request_user)
    assert first.status == "ok" and not first.result.complete
    assert not user_path.exists() and project_path.exists()
    assert manager.ledger_path(home).read_bytes() == ledger_after
    assert manager.journal_path(home).exists()
    second = manager.manage(replace(invocation._context, workspace_dir=vault),
                            replace(request_user, scope=ApprovalScope.PROJECT))
    assert second.complete
    assert not project_path.exists() and not manager.ledger_path(home).exists()
    assert not manager.journal_path(home).exists()


def test_registration_tightens_shared_policy_before_new_target_is_visible(configured):
    from _launcher.approval_lifecycle import invoke, transition_path
    from _launcher.registry import BrainRegisterRequest, BrainRegisterPayload, RegistryMutationStatus
    from _launcher.contracts import Ok
    import tomllib

    invocation, home, vault = configured
    assert invocation.invoke(request()).status == "ok"
    other = vault.parent / "other"
    (other / ".brain-core").mkdir(parents=True)
    (other / ".brain-core/VERSION").write_text("0.70.4")
    (other / ".brain-core/approval-contract.json").write_text(json.dumps(snapshot((
        CommandFact("artefact.read", 2, "application", "exceptional", "artefact_read", ("artefact", "read")),
    ))))
    req = BrainRegisterRequest(other, "other")
    def register(context, request):
        data = tomllib.loads((home / ".codex/config.toml").read_text())
        assert data["mcp_servers"]["brain"]["tools"]["artefact_read"]["approval_mode"] == "prompt"
        assert transition_path(home).exists()
        vault_registry.register(other, brain_id="other")
        return Ok(req.COMMAND_ID, req.COMMAND_VERSION, BrainRegisterPayload(RegistryMutationStatus.CHANGED, "other"))
    result = invoke(invocation._context, req, "add", register)
    assert result.status == "ok", result
    assert not transition_path(home).exists()
    assert json.loads((home / ".claude/settings.json").read_text())["permissions"]["ask"].count("mcp__brain__artefact_read") == 1


def test_unavailable_client_does_not_abort_other_selected_surfaces(configured, monkeypatch):
    invocation, home, _ = configured
    def version(client):
        if client == "codex":
            raise ValueError("Codex is unavailable")
        return "99.0.0"
    monkeypatch.setattr(manager, "_client_version", version)
    result = invocation.invoke(request())
    assert result.status == "ok" and not result.result.complete
    assert {t.state for t in result.result.targets if t.client == "codex"} == {"blocked"}
    assert (home / ".claude/settings.json").exists()
    assert {r["client"] for r in manager.read_records(manager.FilePlan(), home).values()} == {"claude"}


def test_remove_missing_codex_file_retires_receipt_without_recreating_file(configured):
    invocation, home, _ = configured
    req = ApprovalsConfigureRequest(ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.MCP,))
    assert invocation.invoke(req).result.complete
    path = home / ".codex/config.toml"
    path.unlink()
    result = invocation.invoke(replace(req, action=ApprovalAction.REMOVE))
    assert result.result.complete and not path.exists()
    assert manager.read_records(manager.FilePlan(), home) == {}


def test_remove_does_not_require_registered_brains_to_be_available(configured):
    invocation, home, vault = configured
    assert invocation.invoke(request()).result.complete
    (vault / ".brain-core/VERSION").unlink()
    result = invocation.invoke(request(action=ApprovalAction.REMOVE))
    assert result.result.complete
    assert manager.read_records(manager.FilePlan(), home) == {}


@pytest.mark.parametrize("executable", ["bin/brain", "Brain CLI/brain"])
def test_codex_cli_is_blocked_independently_of_path_and_other_surfaces(configured, executable):
    invocation, home, _ = configured
    context = replace(invocation._context, cli_binary=home / executable)
    result = manager.manage(context, request(surfaces=(ApprovalSurface.MCP, ApprovalSurface.CLI)))
    assert not result.complete
    blocked = [t for t in result.targets if t.state == "blocked"]
    assert [(t.client, t.surface) for t in blocked] == [("codex", "cli")]
    assert "even a space-free" in blocked[0].activation
    assert not (home / ".codex/rules/brain.rules").exists()
    assert any(t.client == "claude" and t.surface == "cli" and t.state == "changed" for t in result.targets)
    records = manager.read_records(manager.FilePlan(), home)
    assert {(r["client"], r["surface"]) for r in records.values()} == {
        ("claude", "cli"), ("claude", "mcp"), ("codex", "mcp"),
    }


def test_stale_root_prune_removes_project_rules_using_recorded_owner(configured):
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import RegistryRemoveStaleRequest, execute_remove_stale

    invocation, home, vault = configured
    project = vault.parent / "project"
    project.mkdir()
    (vault / ".brain/local").mkdir(parents=True)
    (vault / ".brain/local/workspaces.json").write_text(json.dumps({"workspaces": {"project": {"path": str(project)}}}))
    context = replace(invocation._context, workspace_dir=project)
    req = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.PROJECT, (ApprovalSurface.MCP,))
    assert manager.manage(context, req).complete
    vault.rename(vault.with_name("retired-vault"))
    result = invoke(replace(context, current_vault=None), RegistryRemoveStaleRequest(), "prune", execute_remove_stale)
    assert result.status == "ok", result
    assert not manager.read_records(manager.FilePlan(), home)
    assert "mcp__brain__artefact_read" not in (project / ".claude/settings.json").read_text()


def test_failed_removal_keeps_opt_in_and_reconciles_still_registered_owner(configured):
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import BrainUnregisterRequest
    from _launcher.contracts import ErrorCode, no_effect_error

    invocation, home, vault = configured
    context = replace(invocation._context, workspace_dir=vault)
    req = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.PROJECT, (ApprovalSurface.MCP,))
    assert manager.manage(context, req).complete
    path = vault / ".claude/settings.json"
    original = path.read_text()
    def refused(ctx, operation):
        assert "mcp__brain__artefact_read" not in path.read_text()
        assert manager.read_records(manager.FilePlan(), home)
        return no_effect_error(type(operation), ErrorCode.CONFLICT, "owner removal refused")
    result = invoke(context, BrainUnregisterRequest(vault), "remove", refused)
    assert result.status == "partial", result
    assert path.read_text() == original
    assert manager.read_records(manager.FilePlan(), home)


def test_inventory_migration_tightens_against_frozen_selected_targets(configured, monkeypatch):
    from _launcher.approval_lifecycle import invoke
    from _launcher.machine import BrainMigrateLegacyInstallationsRequest
    from _launcher import machine
    from _launcher.contracts import Ok
    import tomllib

    invocation, home, vault = configured
    assert invocation.invoke(request()).result.complete
    other = vault.parent / "legacy"
    (other / ".brain-core").mkdir(parents=True)
    (other / ".brain-core/VERSION").write_text("0.70.4")
    (other / ".brain-core/approval-contract.json").write_text(json.dumps(snapshot((
        CommandFact("artefact.read", 2, "application", "exceptional", "artefact_read", ("artefact", "read")),
    ))))
    summary = {"brains": [{"path": str(other), "runtime": {"status": "legacy_vault_venv"}}]}
    monkeypatch.setattr(machine, "prepare_legacy_migration", lambda ctx: summary)
    def migrate(ctx, req, prepared):
        assert prepared is summary
        data = tomllib.loads((home / ".codex/config.toml").read_text())
        assert data["mcp_servers"]["brain"]["tools"]["artefact_read"]["approval_mode"] == "prompt"
        vault_registry.register(other, brain_id="legacy")
        return Ok(req.COMMAND_ID, req.COMMAND_VERSION, None)
    monkeypatch.setattr(machine, "execute_prepared_legacy_migration", migrate)
    result = invoke(invocation._context, BrainMigrateLegacyInstallationsRequest(), "inventory", None)
    assert result.status == "ok", result


def test_project_mcp_uses_pinned_transport_owner_after_workspace_moves(configured):
    from _bootstrap import mcp_registration as registration
    from _bootstrap.approval_clients import Selection

    invocation, home, vault = configured
    project = vault.parent / "project"
    project.mkdir()
    other = vault.parent / "other"
    (other / ".brain/local").mkdir(parents=True)
    (other / ".brain/local/workspaces.json").write_text(json.dumps({"workspaces": {"project": {"path": str(project)}}}))
    plan = manager.FilePlan()
    slot = registration._record_for(registration.McpClient.CLAUDE, registration.McpScope.PROJECT,
                                    project, project / ".mcp.json", {"command": "brain", "args": ["mcp", "serve"]})
    registration._save_records(plan, vault / ".brain/local/init-state.json", [slot])
    selection = Selection("claude", "project", "mcp", project / ".claude", invocation._context.cli_binary)
    assert manager._target_roots(plan, selection, project, (vault, other), home) == (vault,)


def test_first_opt_in_cannot_race_an_unmanaged_target_transition(configured):
    from _launcher.approval_lifecycle import invoke, transition_path
    from _launcher.registry import BrainRegisterRequest
    from _launcher.contracts import Ok

    invocation, home, vault = configured
    def transition(ctx, req):
        assert transition_path(home).exists()
        assert invocation.invoke(request()).status == "error"
        return Ok(req.COMMAND_ID, req.COMMAND_VERSION, None)
    result = invoke(invocation._context, BrainRegisterRequest(vault, "vault"), "add", transition)
    assert result.status == "ok"
    assert not manager.ledger_path(home).exists()
    assert not transition_path(home).exists()


def test_unknown_unopted_transition_is_recoverable_with_missing_root(configured):
    from _launcher.approval_lifecycle import invoke, transition_path
    from _launcher.registry import BrainRegisterRequest

    invocation, home, vault = configured
    def uncertain(ctx, req):
        (vault / ".brain-core/VERSION").unlink()
        raise RuntimeError("owner did not return an outcome")
    with pytest.raises(RuntimeError, match="did not return"):
        invoke(invocation._context, BrainRegisterRequest(vault, "vault"), "add", uncertain)
    assert transition_path(home).exists()
    recovered = invocation.invoke(request(action=ApprovalAction.RECOVER))
    assert recovered.status == "ok", recovered
    assert not transition_path(home).exists()


@pytest.fixture
def legacy_codex_cli(configured):
    from _bootstrap.approval_clients import Selection, desired_items
    from _bootstrap.approval_migration import legacy_identity

    invocation, home, _ = configured
    selection = Selection("codex", "user", "cli", home / ".codex", invocation._context.cli_binary)
    rule = next(iter(desired_items(selection, {json.dumps(("artefact", "read")): "allow"})))
    generated = home / ".codex/rules/brain.rules"
    generated.parent.mkdir()
    generated.write_text(rule + "\n# unrelated generated-file comment\n")
    legacy = generated.with_name("default.rules")
    original = rule + "\n# unrelated\n" + rule + "\n"
    legacy.write_text("# unrelated\n")
    record = {**manager._new_record(selection, None),
              "owned": {rule: {"before": None, "last": 1}},
              "legacy": {legacy_identity(selection, rule): {"line": rule, "positions": [0, 2]}}}
    plan = manager.FilePlan()
    manager._save_records(plan, home, {selection.identity: record})
    manager.commit(plan, home)
    return invocation, home, generated, legacy, original


@pytest.mark.parametrize("action", [ApprovalAction.REMOVE, ApprovalAction.DETACH])
def test_unsupported_codex_cli_retains_explicit_ownership_cleanup(legacy_codex_cli, action):
    invocation, home, generated, legacy, original = legacy_codex_cli
    before = generated.read_text(), legacy.read_text()
    req = ApprovalsConfigureRequest(ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.CLI,), action=action)
    assert invocation.invoke(req).result.complete
    assert manager.read_records(manager.FilePlan(), home) == {}
    if action is ApprovalAction.REMOVE:
        assert generated.read_text() == "# unrelated generated-file comment\n"
        assert legacy.read_text() == original
    else:
        assert (generated.read_text(), legacy.read_text()) == before


@pytest.mark.parametrize("action", [ApprovalAction.CONFIGURE, ApprovalAction.ADOPT, ApprovalAction.REPAIR])
def test_existing_codex_cli_is_preserved_and_diagnosed(legacy_codex_cli, action):
    invocation, home, generated, legacy, _ = legacy_codex_cli
    paths = (generated, legacy, manager.ledger_path(home))
    before = [p.read_bytes() for p in paths]
    inspected = invocation.invoke(ApprovalsInspectRequest(ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.CLI,)))
    assert inspected.result.targets[0].state == "blocked"
    configured = invocation.invoke(ApprovalsConfigureRequest(ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.CLI,), action=action))
    assert not configured.result.complete
    assert configured.result.targets[0].state == "blocked"
    assert manager.inspect_registered(invocation._context)[0].state == "blocked"
    assert [p.read_bytes() for p in paths] == before


def test_existing_unsupported_codex_cli_blocks_transition_before_owner(legacy_codex_cli):
    from _launcher.approval_lifecycle import invoke, transition_path
    from _launcher.registry import BrainRegisterRequest

    invocation, home, generated, _, _ = legacy_codex_cli
    before = generated.read_bytes()
    def never_execute(*args):
        pytest.fail("owner must not execute with unsupported managed CLI policy")
    result = invoke(invocation._context, BrainRegisterRequest(invocation._context.current_vault, "vault"), "add", never_execute)
    assert result.status == "error" and "Codex CLI approvals are unsupported" in result.error.message
    assert generated.read_bytes() == before
    assert not transition_path(home).exists()


def test_unsupported_codex_cli_does_not_trap_abandoned_transition_cleanup(legacy_codex_cli):
    from _launcher.approval_lifecycle import transition_path

    invocation, home, generated, legacy, _ = legacy_codex_cli
    marker = transition_path(home)
    marker.write_text(json.dumps({"schema": "brain.approval-transitions/1", "active": {"abandoned": 12345}}))
    paths = (generated, legacy, manager.ledger_path(home))
    before = [p.read_bytes() for p in paths]
    req = ApprovalsConfigureRequest(ApprovalClient.CODEX, ApprovalScope.USER, (ApprovalSurface.CLI,))
    assert invocation.invoke(replace(req, action=ApprovalAction.REMOVE)).status == "error"
    recovered = invocation.invoke(replace(req, action=ApprovalAction.RECOVER))
    assert recovered.status == "ok" and not recovered.result.complete
    assert recovered.result.targets[0].state == "blocked"
    assert not marker.exists()
    assert [p.read_bytes() for p in paths] == before
    assert invocation.invoke(replace(req, action=ApprovalAction.REMOVE)).result.complete


def test_deleted_rule_is_not_restored_without_explicit_selection(configured):
    invocation, home, _ = configured
    req = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.USER, (ApprovalSurface.MCP,))
    assert invocation.invoke(req).result.complete
    path = home / ".claude/settings.json"
    data = json.loads(path.read_text())
    data["permissions"]["allow"].remove("mcp__brain__artefact_read")
    path.write_text(json.dumps(data))
    result = invocation.invoke(replace(req, action=ApprovalAction.REPAIR))
    assert not result.result.complete
    key = next(i.identity for t in result.result.targets for i in t.items if i.state == "deleted")
    assert "mcp__brain__artefact_read" not in json.loads(path.read_text())["permissions"]["allow"]
    restored = invocation.invoke(replace(req, action=ApprovalAction.REPAIR, restore_items=(key,)))
    assert restored.result.complete
    assert "mcp__brain__artefact_read" in json.loads(path.read_text())["permissions"]["allow"]


def test_doctor_pending_recovery_is_read_only(configured):
    invocation, home, _ = configured
    manager.journal_path(home).parent.mkdir(parents=True)
    manager.journal_path(home).write_text("{}")
    before = manager.journal_path(home).read_bytes()
    result = manager.inspect_registered(invocation._context)
    assert result[0].state == "blocked"
    assert manager.journal_path(home).read_bytes() == before
    assert not manager.ledger_path(home).exists()


def test_concurrent_native_edit_is_preserved_and_journal_retained(configured, monkeypatch):
    invocation, home, _ = configured
    real = manager.apply_file_changes
    def edit_after_journal(changes, **kwargs):
        result = real(changes, **kwargs)
        if any(change.path == manager.journal_path(home) for change in changes):
            with (home / ".codex/config.toml").open("a") as file:
                file.write("# concurrent user edit\n")
        return result
    monkeypatch.setattr(manager, "apply_file_changes", edit_after_journal)
    result = invocation.invoke(request())
    assert result.status == "partial", result
    assert "# concurrent user edit" in (home / ".codex/config.toml").read_text()
    assert manager.journal_path(home).exists()


def test_unchanged_transition_has_no_policy_effects(configured):
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import BrainRegisterRequest, BrainRegisterPayload, RegistryMutationStatus
    from _launcher.contracts import Ok
    invocation, _, vault = configured
    assert invocation.invoke(request()).result.complete
    req = BrainRegisterRequest(vault, "vault")
    result = invoke(invocation._context, req, "add", lambda context, request: Ok(
        req.COMMAND_ID, req.COMMAND_VERSION, BrainRegisterPayload(RegistryMutationStatus.NOOP, "vault")))
    assert result.status == "ok", result
    assert not result.committed_effects


@pytest.fixture
def managed_distribution(configured, monkeypatch):
    from _distribution import install_from_source
    from _launcher.invocation import LauncherInvocation

    invocation, home, vault = configured
    monkeypatch.setattr(Path, "home", lambda: home)
    installed = install_from_source(ROOT, invocation._context.cli_binary)
    context = replace(invocation._context, distribution_root=ROOT)
    invocation = LauncherInvocation(context, invocation._catalogue, invocation._owners)
    assert invocation.invoke(request()).result.complete
    assert invocation.invoke(ApprovalsConfigureRequest(
        ApprovalClient.CLAUDE, ApprovalScope.USER, (ApprovalSurface.CLI,))).result.complete
    return invocation, home, installed


@pytest.mark.parametrize("nested", [False, True])
def test_distribution_replacement_with_managed_approvals(managed_distribution, nested):
    from _distribution import install_distribution, verify_distribution
    from _launcher.approval_lifecycle import active_transitions, invoke, transition_path
    from _launcher.lifecycle import BrainUpgradeRequest
    from _launcher.contracts import Ok

    invocation, home, previous = managed_distribution
    paths = (home / ".codex/config.toml", home / ".claude/settings.json")
    before = {path: path.read_bytes() for path in paths}
    stages = []

    def observe(stage):
        if stage != "after_cli_replace":
            return
        active = active_transitions(manager.FilePlan(), home)
        assert len(active) == (2 if nested else 1)
        assert any(identity.startswith("distribution-") for identity in active)
        assert not manager.journal_path(home).exists()
        stages.append(stage)

    def install():
        installed = install_distribution(
            ROOT, previous.cli_binary, cli_version=previous.cli_version,
            expected_brain_core_version=previous.brain_core_version, failpoint=observe)
        assert verify_distribution(installed.distribution_root)["fingerprint"] == installed.manifest_fingerprint
        from _distribution import verify_installed_distribution
        assert verify_installed_distribution(installed.cli_binary)[0] == installed.distribution_root
        active = active_transitions(manager.FilePlan(), home)
        assert set(active) == ({invocation._context.invocation_id} if nested else set())
        return installed

    if nested:
        req = BrainUpgradeRequest()
        result = invoke(invocation._context, req, "version", lambda *_: Ok(
            req.COMMAND_ID, req.COMMAND_VERSION, install()))
        assert result.status == "ok", result
    else:
        install()
    assert stages == ["after_cli_replace"]
    assert not manager.journal_path(home).exists()
    assert not transition_path(home).exists()
    assert {path: path.read_bytes() for path in paths} == before
    assert {target.state for target in manager.inspect_registered(invocation._context)} == {"current"}


def test_distribution_replacement_preserves_pending_journal(managed_distribution):
    from _distribution import DistributionInstallError, install_from_source
    from _launcher.approval_lifecycle import transition_path

    _, home, previous = managed_distribution
    journal = manager.journal_path(home)
    journal.write_text("pending recovery evidence\n")
    before = previous.cli_binary.read_bytes()
    with pytest.raises(DistributionInstallError, match="Recover pending approval writes") as refused:
        install_from_source(ROOT, previous.cli_binary)
    assert refused.value.rollback_verified is True and refused.value.recovery_paths == ()
    assert journal.read_text() == "pending recovery evidence\n"
    assert previous.cli_binary.read_bytes() == before
    assert not transition_path(home).exists()


def test_distribution_replacement_still_checks_external_dependencies(managed_distribution, monkeypatch):
    from _distribution import DistributionInstallError, install_from_source
    from _launcher.approval_lifecycle import transition_path

    _, home, previous = managed_distribution
    native = home / ".codex/config.toml"
    before = previous.cli_binary.read_bytes()
    real = manager.apply_file_changes

    def edit_after_journal(changes, **kwargs):
        result = real(changes, **kwargs)
        if any(change.path == manager.journal_path(home) for change in changes):
            native.write_text(native.read_text() + "# concurrent user edit\n")
        return result

    monkeypatch.setattr(manager, "apply_file_changes", edit_after_journal)
    with pytest.raises(DistributionInstallError, match="admission evidence changed") as failure:
        install_from_source(ROOT, previous.cli_binary)
    assert str(native) in str(failure.value)
    assert "# concurrent user edit" in native.read_text()
    assert previous.cli_binary.read_bytes() == before
    assert manager.journal_path(home).exists()
    assert not transition_path(home).exists()


def test_new_allowance_follows_committed_contract_and_failed_transition_does_not_widen(configured, tmp_path):
    from _launcher.approval_lifecycle import invoke
    from _launcher.lifecycle import BrainUpgradeRequest
    from _launcher.contracts import Ok, no_effect_error, ErrorCode
    from types import SimpleNamespace
    invocation, home, vault = configured
    assert invocation.invoke(request()).result.complete
    source = tmp_path / "source"
    core = source / "src/brain-core"
    core.mkdir(parents=True)
    (source / "cli").mkdir()
    (source / "cli/approval-contract.json").write_bytes((ROOT / "cli/approval-contract.json").read_bytes())
    old = (vault / ".brain-core/approval-contract.json").read_text()
    facts = manager.read_snapshot(json.loads(old))
    new = json.dumps(snapshot((*facts, CommandFact("artefact.new", 1, "application", "content", "artefact_new", ("artefact", "new")))))
    (core / "approval-contract.json").write_text(new)
    context = replace(invocation._context, distribution_root=source)
    req = BrainUpgradeRequest()
    def check():
        data = json.loads((home / ".claude/settings.json").read_text())
        assert "mcp__brain__artefact_new" not in data["permissions"]["allow"]
    def fail(context, request):
        check()
        return no_effect_error(type(req), ErrorCode.CONFLICT, "fixture transition refused")
    assert invoke(context, req, "version", fail).status == "partial"
    check()
    def succeed(context, request):
        check()
        (vault / ".brain-core/approval-contract.json").write_text(new)
        return Ok(req.COMMAND_ID, req.COMMAND_VERSION, SimpleNamespace())
    assert invoke(context, req, "version", succeed).status == "ok"
    assert "mcp__brain__artefact_new" in json.loads((home / ".claude/settings.json").read_text())["permissions"]["allow"]


def test_an_upgrade_of_every_brain_transitions_the_approvals_of_the_brains_it_moves(configured, tmp_path):
    """No Brain is selected: the transition still tightens and then widens for every Brain below the source."""
    from _launcher.approval_lifecycle import invoke
    from _launcher.lifecycle import BrainUpgradeRequest, BrainUpgradeScope
    from _launcher.contracts import Ok
    from types import SimpleNamespace
    invocation, home, vault = configured
    assert invocation.invoke(request()).result.complete
    source = tmp_path / "source"
    core = source / "src/brain-core"
    core.mkdir(parents=True)
    (core / "VERSION").write_text("0.76.6\n")
    (source / "cli").mkdir()
    (source / "cli/approval-contract.json").write_bytes((ROOT / "cli/approval-contract.json").read_bytes())
    facts = manager.read_snapshot(json.loads((vault / ".brain-core/approval-contract.json").read_text()))
    new = json.dumps(snapshot((*facts, CommandFact("artefact.new", 1, "application", "content", "artefact_new", ("artefact", "new")))))
    (core / "approval-contract.json").write_text(new)
    context = replace(invocation._context, distribution_root=source, current_vault=None)
    req = BrainUpgradeRequest(scope=BrainUpgradeScope.ALL)
    def succeed(context, request):
        assert "mcp__brain__artefact_new" not in json.loads((home / ".claude/settings.json").read_text())["permissions"]["allow"]
        (vault / ".brain-core/approval-contract.json").write_text(new)
        (vault / ".brain-core/VERSION").write_text("0.76.6\n")
        return Ok(req.COMMAND_ID, req.COMMAND_VERSION, SimpleNamespace())
    assert invoke(context, req, "version", succeed).status == "ok"
    assert "mcp__brain__artefact_new" in json.loads((home / ".claude/settings.json").read_text())["permissions"]["allow"]


def test_an_upgrade_of_every_brain_with_an_unknown_brain_keeps_the_transition_and_does_not_widen(
    configured, monkeypatch,
):
    """The refresh committed, so effects are known; one Brain's outcome is not, so neither is the run's."""
    import _distribution
    from _launcher import approval_lifecycle, lifecycle
    from _launcher.contracts import ReceiptState
    from _launcher.invocation import LauncherInvocation
    from _launcher.lifecycle import BrainUpgradeRequest, BrainUpgradeScope
    from _launcher.owners import LAUNCHER_OWNERS
    from _bootstrap.file_transaction import FilePlan
    from launcher_catalogue import LAUNCHER_CATALOGUE
    invocation, home, vault = configured
    assert invocation.invoke(request()).result.complete
    widened = json.dumps(snapshot((*manager.read_snapshot(json.loads(
        (vault / ".brain-core/approval-contract.json").read_text())),
        CommandFact("artefact.new", 1, "application", "content", "artefact_new", ("artefact", "new")))))
    monkeypatch.setattr(_distribution, "probe_cli", lambda _binary: _distribution.InstalledCli(
        _distribution.CliState.HEALTHY, "6.3.0", "0.76.0", "0.76.0"))
    monkeypatch.setattr(_distribution, "install_from_source", lambda source, binary, **_: (
        _distribution.InstalledDistribution(binary, home / "lib/brain-cli/new", "6.3.2", "0.76.6", "sha256:abc")))

    def crashed(vault_root, core, **kwargs):
        # The Brain's contract changed before its upgrade stopped: its true state is unknown.
        (Path(vault_root) / ".brain-core/approval-contract.json").write_text(widened)
        raise RuntimeError("upgrader crashed")

    monkeypatch.setattr(lifecycle, "_load_upgrade", lambda _core: type("Upgrade", (), {"upgrade": staticmethod(crashed)}))
    receipts = []
    context = replace(invocation._context, distribution_root=ROOT, current_vault=None,
                      receipt_writer=type("Receipts", (), {"write": staticmethod(receipts.append)})())

    result = LauncherInvocation(context, LAUNCHER_CATALOGUE, LAUNCHER_OWNERS).invoke(
        BrainUpgradeRequest(scope=BrainUpgradeScope.ALL))

    assert result.status == "error" and result.effects == "unknown", result
    assert receipts[-1].reference.invocation_id == context.invocation_id
    assert receipts[-1].state is ReceiptState.UNKNOWN
    assert context.invocation_id in approval_lifecycle.active_transitions(FilePlan(), home)
    assert "mcp__brain__artefact_new" not in json.loads((home / ".claude/settings.json").read_text())["permissions"]["allow"]


def test_doctor_inspection_reports_an_absent_approval_target_as_unreachable(configured, monkeypatch):
    """An approval target whose folder is absent is reported, never blocked, and Doctor does not count it (DD-083)."""
    from _bootstrap.approval_clients import config_root

    invocation, home, _vault = configured
    gone = (home.parent / "unplugged-workspace").resolve()
    record = {"client": "claude", "scope": "project", "surface": "mcp", "target": str(gone),
              "root": str(config_root("claude", "project", home, gone)),
              "executable": str(invocation._context.cli_binary), "server": "brain", "owned": True}
    monkeypatch.setattr(manager, "read_records", lambda _plan, _home: {"unplugged": record})

    statuses = manager.inspect_registered(invocation._context)

    assert [item.state for item in statuses] == ["unreachable"]
    assert statuses[0].path.startswith(str(gone))
    assert str(gone) in statuses[0].activation


def test_doctor_inspection_reports_a_target_of_an_unplugged_brain_as_unreachable(configured):
    """With a contributing Brain unplugged, inspection cannot judge the target: unreachable, never blocked."""
    import shutil

    invocation, _home, _vault = configured
    other = invocation._context.home_dir.parent / "other"
    (other / ".brain-core").mkdir(parents=True)
    (other / ".brain-core/VERSION").write_text("0.70.3")
    (other / ".brain-core/approval-contract.json").write_text(json.dumps(snapshot((
        CommandFact("artefact.list", 1, "application", "observation", "artefact_list", ("artefact", "list")),
    ))))
    vault_registry.register(other, "other")
    assert invocation.invoke(request()).status == "ok"
    shutil.rmtree(other)

    states = {item.state for item in manager.inspect_registered(invocation._context)}

    assert states <= {"current", "unreachable"} and "unreachable" in states
    assert "blocked" not in states


def _drifted_project_approvals(configured, monkeypatch, *, integrations=False):
    """A project approval owned by the vault, then the vault moved with a symlink left at its old path."""
    from _bootstrap import mcp_registration

    invocation, home, vault = configured
    # As in production, the launcher's home is the process home, so Core reads the same approval ledger.
    monkeypatch.setenv("HOME", str(home))
    project = vault.parent / "project"
    project.mkdir()
    (vault / ".brain/local").mkdir(parents=True)
    (vault / ".brain/local/workspaces.json").write_text(json.dumps({"workspaces": {"project": {"path": str(project)}}}))
    if integrations:
        record = mcp_registration._record_for(mcp_registration.McpClient.CLAUDE, mcp_registration.McpScope.PROJECT,
                                              project, project / ".mcp.json", {"command": "brain", "args": ["mcp", "serve"]})
        (vault / ".brain/local/init-state.json").write_text(json.dumps({"version": 2, "records": [record]}))
    context = replace(invocation._context, workspace_dir=project)
    req = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.PROJECT, (ApprovalSurface.MCP,))
    assert manager.manage(context, req).complete
    moved = vault.with_name("moved-vault")
    vault.rename(moved)
    vault.symlink_to(moved)
    return replace(context, current_vault=None), home, vault, moved.resolve(), project


def test_remove_stale_refuses_a_drifted_row_while_approvals_hold_records(configured, monkeypatch):
    """The strict approval inventory refuses a drifted row before any change, and names manual recovery."""
    from _launcher.approval_lifecycle import invoke, transition_path
    from _launcher.registry import RegistryRemoveStaleRequest, execute_remove_stale

    context, home, old, moved, project = _drifted_project_approvals(configured, monkeypatch)
    settings = (project / ".claude/settings.json").read_text()
    records = manager.read_records(manager.FilePlan(), home)
    [row] = vault_registry.list_entries()

    result = invoke(context, RegistryRemoveStaleRequest(), "prune", execute_remove_stale)

    assert row["stale_guidance"] is None, "remove-stale is never named where it would be refused"
    assert "managed client approvals are recorded" in row["stale_explanation"]
    assert result.status == "error" and result.effects == "none", result
    assert vault_registry.MANUAL_RECOVERY in result.error.message
    assert str(old) in result.error.message and str(moved) in result.error.message
    assert (project / ".claude/settings.json").read_text() == settings
    assert manager.read_records(manager.FilePlan(), home) == records
    assert not transition_path(home).exists()
    assert vault_registry.resolve("vault") == str(old)


def test_remove_stale_through_approvals_names_the_integrations_when_both_block(configured, monkeypatch):
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import RegistryRemoveStaleRequest, execute_remove_stale

    context, _home, _old, _moved, _project = _drifted_project_approvals(configured, monkeypatch, integrations=True)

    result = invoke(context, RegistryRemoveStaleRequest(), "prune", execute_remove_stale)

    assert result.status == "error" and result.effects == "none", result
    assert vault_registry.MANUAL_RECOVERY in result.error.message


def test_recovery_refuses_while_a_row_is_drifted_and_keeps_the_transition(configured, monkeypatch):
    from _launcher.approval_lifecycle import active_transitions, recover_transitions, transition_path

    context, home, _old, _moved, _project = _drifted_project_approvals(configured, monkeypatch)
    transition_path(home).write_text(json.dumps({"schema": "brain.approval-transitions/1", "active": {"gone": 999999}}))

    with pytest.raises(ValueError, match="manual recovery"):
        recover_transitions(context)

    assert active_transitions(manager.FilePlan(), home) == {"gone": 999999}


def test_doctor_reports_approvals_of_a_drifted_brain_as_unreachable(configured, monkeypatch):
    """A drifted row is never followed; Doctor reports its approvals as unreachable and stays healthy for them."""
    context, _home, _old, _moved, _project = _drifted_project_approvals(configured, monkeypatch)

    states = {status.state for status in manager.inspect_registered(context)}

    assert states == {"unreachable"}


def _drift_without_approvals(configured, monkeypatch):
    """The configured vault, moved with a symlink left at its old path, and no approval records."""
    invocation, home, vault = configured
    monkeypatch.setenv("HOME", str(home))
    moved = vault.with_name("moved-vault")
    vault.rename(moved)
    vault.symlink_to(moved)
    return replace(invocation._context, current_vault=None), home, vault, moved.resolve()


def _write_ledger(home, content):
    ledger = manager.ledger_path(home)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(content)
    return ledger


def test_an_empty_approval_ledger_does_not_block_removing_a_drifted_row(configured, monkeypatch):
    """After the last detach the ledger stays with no records; the writer then reads no inventory."""
    from _bootstrap import machine_cli
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import RegistryRemoveStaleRequest, execute_remove_stale

    context, home, _old, _moved = _drift_without_approvals(configured, monkeypatch)
    _write_ledger(home, json.dumps({"schema": manager.LEDGER_SCHEMA, "records": {}}))
    [row] = vault_registry.list_entries()

    result = invoke(context, RegistryRemoveStaleRequest(), "prune", execute_remove_stale)

    assert machine_cli.approvals_present(), "the ledger file exists, so changes take the managed route"
    assert row["stale_guidance"] == "brain registry remove-stale"
    assert result.status == "ok", result
    assert result.result.removed_brain_ids == ("vault",)
    assert vault_registry.list_entries() == []


@pytest.mark.parametrize("ledger", ["unreadable", "unparseable", "foreign-schema", "pending-journal"])
def test_unusable_approval_state_blocks_every_row_and_never_fails_the_listing(configured, monkeypatch, ledger):
    """An approval state the writer refuses blocks remove-stale for every row; listing, discovery and Doctor's
    machine summary still report the rows instead of failing for the machine."""
    import os
    import shutil
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import RegistryRemoveStaleRequest, execute_remove_stale
    from _machine.discovery import discover_brains
    from _machine.maintenance import collect_machine_summary

    context, home, _old, _moved = _drift_without_approvals(configured, monkeypatch)
    vault_registry._save_registry_entries({**vault_registry.load_registry_entries(), "gone": (
        vault_registry.RegistryEntry("gone", vault_registry.TYPE_LOCAL, str(home.parent / "Gone")))})
    content = {"unparseable": "not json", "foreign-schema": json.dumps({"schema": "other", "records": {}})}.get(
        ledger, json.dumps({"schema": manager.LEDGER_SCHEMA, "records": {}}))
    path = _write_ledger(home, content)
    if ledger == "pending-journal":
        manager.journal_path(home).write_text("{}")
    elif ledger == "unreadable":
        if sys.platform == "win32" or os.geteuid() == 0:
            pytest.skip("POSIX permission bits that bind the test user")
        path.chmod(0)
    try:
        rows = {row["alias"]: row for row in vault_registry.list_entries()}
        stale = {item["alias"]: item for item in discover_brains()["stale_registry_entries"]}
        summary = collect_machine_summary(current_vault=None, launcher_python=sys.executable)
    finally:
        path.chmod(0o644)

    assert set(rows) == set(stale) == {"vault", "gone"}
    assert {row["stale_guidance"] for row in rows.values()} == {None}
    assert all("brain approvals inspect --json" in row["stale_explanation"] for row in rows.values())
    assert {item["alias"] for item in summary["stale_registry_entries"]} == {"vault", "gone"}
    if ledger != "unreadable":
        result = invoke(context, RegistryRemoveStaleRequest(), "prune", execute_remove_stale)
        assert result.status == "error" and result.effects == "none", result
        assert set(vault_registry.load_registry_entries()) == {"vault", "gone"}, "nothing was removed"


@pytest.mark.parametrize("records", [False, True])
def test_a_row_blocked_by_another_is_named_for_unregister_only_where_it_succeeds(configured, monkeypatch, records):
    """While another row blocks remove-stale, a canonical row is named for brain unregister without approval
    records, which removes it; with records the strict inventory refuses, so no command is named."""
    import shlex
    from _bootstrap import mcp_registration
    from _launcher.approval_lifecycle import invoke
    from _launcher.registry import BrainUnregisterRequest, execute_unregister

    invocation, home, vault = configured
    monkeypatch.setenv("HOME", str(home))
    project = vault.parent / "project"
    project.mkdir()
    (vault / ".brain/local").mkdir(parents=True)
    (vault / ".brain/local/workspaces.json").write_text(json.dumps({"workspaces": {"project": {"path": str(project)}}}))
    record = mcp_registration._record_for(mcp_registration.McpClient.CLAUDE, mcp_registration.McpScope.PROJECT,
                                          project, project / ".mcp.json", {"command": "brain", "args": ["mcp", "serve"]})
    (vault / ".brain/local/init-state.json").write_text(json.dumps({"version": 2, "records": [record]}))
    context = replace(invocation._context, workspace_dir=project)
    if records:
        req = ApprovalsConfigureRequest(ApprovalClient.CLAUDE, ApprovalScope.PROJECT, (ApprovalSurface.MCP,))
        assert manager.manage(context, req).complete
    (vault / ".brain-core/VERSION").unlink()  # the blocker: a stale row whose integrations survive
    missing = vault.parent / "Missing"
    vault_registry._save_registry_entries({**vault_registry.load_registry_entries(), "missing": (
        vault_registry.RegistryEntry("missing", vault_registry.TYPE_LOCAL, str(missing)))})
    rows = {row["alias"]: row for row in vault_registry.list_entries()}

    assert "while the stale row 'vault' remains" in rows["missing"]["stale_explanation"]
    if not records:
        guidance = rows["missing"]["stale_guidance"]
        assert guidance == vault_registry.unregister_guidance(missing)
        request = json.loads(shlex.split(guidance)[3])
        result = invoke(replace(context, current_vault=None), BrainUnregisterRequest(Path(request["vault_root"])),
                        "remove", execute_unregister)
        assert result.status == "ok", result
        assert set(vault_registry.load_registry_entries()) == {"vault"}
    else:
        assert rows["missing"]["stale_guidance"] is None
        result = invoke(replace(context, current_vault=None), BrainUnregisterRequest(missing), "remove",
                        execute_unregister)
        assert result.status == "error" and result.effects == "none", result
        assert set(vault_registry.load_registry_entries()) == {"vault", "missing"}
