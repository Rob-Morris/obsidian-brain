"""Behavioural tests for launcher-owned Brain lifecycle commands."""

from __future__ import annotations

from datetime import datetime
import json
import shlex
from pathlib import Path
import stat
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = REPO_ROOT / "cli"
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from launcher_catalogue import LAUNCHER_CATALOGUE
from _launcher import lifecycle
from _launcher.context import LauncherContext, ProviderBindings
from _launcher.contracts import CommittedEffect, ErrorCode, ReceiptState, WarningCode
from _launcher.contracts import RecoveryRequiredDetails
from _launcher.invocation import LauncherInvocation
from _launcher.lifecycle import (
    BrainInstallRequest,
    BrainUninstallRequest,
    BrainUpgradeRequest,
    InstallClient,
    InstallMcpScope,
    InstallMode,
    LifecycleStatus,
    UpgradePolicy,
)
from _launcher.owners import LAUNCHER_OWNERS
from _launcher.adapter import project_launcher_result


NOW = datetime.fromisoformat("2026-08-10T08:00:00+10:00")
CORE_VERSION = (REPO_ROOT / "src" / "brain-core" / "VERSION").read_text().strip()


class _Authority:
    def allows(self, **_kwargs):
        return True


class _CallerFilesystem:
    provider_id = "caller_filesystem"
    available = True


class _Receipts:
    def __init__(self):
        self.values = []

    def write(self, receipt):
        self.values.append(receipt)


class _Clock:
    def now(self):
        return NOW


def _vault(tmp_path, version="0.54.41"):
    vault = (tmp_path / "Brain").resolve()
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core" / "VERSION").write_text(version + "\n")
    (vault / ".brain" / "local").mkdir(parents=True)
    return vault


def _register(monkeypatch, tmp_path, vault):
    config = tmp_path / "config"
    registry = config / "brain" / "vaults"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(f"# brain registry v2\nselected\tlocal\t{vault}\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))


def _invocation(
    tmp_path,
    *,
    vault=None,
    distribution=REPO_ROOT,
    dry_run=False,
    receipts=None,
):
    context = LauncherContext(
        profile="operator",
        authority=_Authority(),
        providers=ProviderBindings((_CallerFilesystem(),)),
        correlation_id="corr-lifecycle",
        invocation_id="inv-lifecycle",
        receipt_writer=receipts or _Receipts(),
        clock=_Clock(),
        caller_dir=tmp_path.resolve(),
        home_dir=(tmp_path / "home").resolve(),
        cli_version="2.0.0",
        cli_binary=(tmp_path / "bin" / "brain").resolve(),
        launcher_python=Path(sys.executable).resolve(),
        current_vault=vault,
        distribution_root=distribution.resolve() if distribution is not None else None,
        dry_run=dry_run,
    )
    return LauncherInvocation(context, LAUNCHER_CATALOGUE, LAUNCHER_OWNERS)


def _installed_cli(core=CORE_VERSION, *, floor="0.76.0"):
    import _distribution

    return _distribution.InstalledCli(_distribution.CliState.HEALTHY, "6.3.0", core, floor)


def _probe_reports(monkeypatch, installed=None):
    """The installed CLI reports ``installed``; by default it bundles the source's Core, so it is current."""
    import _distribution

    monkeypatch.setattr(_distribution, "probe_cli", lambda _binary: installed or _installed_cli())


def _emulated(upgrader):
    """A fake upgrader honouring the real one's preparation hook, which runs only for a run that applies.

    The commit step prepares on first use, as the real upgrader prepares before
    committing; a fake result that applies without committing (a dry run) is
    prepared afterwards. A skipped or Core-skipped result never prepares. A
    refused preparation becomes the real upgrader's no-effect refusal.
    """
    fake = upgrader.upgrade

    def refusal(exc):
        return {"status": "error", "reason": "cutover_preflight", "rollback_verified": True,
                "message": f"Upgrade refused — {exc}"}

    def upgrade(*args, **kwargs):
        prepare = kwargs.get("prepare_cutover")
        if prepare is None:
            return fake(*args, **kwargs)
        prepared = []

        def commit(result):
            if not prepared:
                prepared.append(prepare())
            return prepared[0](result)

        try:
            result = fake(*args, **{**kwargs, "commit_callback": None if kwargs["dry_run"] else commit})
            applies = result.get("status") in {"ok", "partial"} and not result.get("core_skipped")
            if applies and not prepared:
                prepared.append(prepare())
        except (OSError, ValueError) as exc:
            return refusal(exc)
        return result

    return type("Upgrade", (), {"upgrade": staticmethod(upgrade)})


def _raw_install(target, *, error=False):
    steps = [
        {"name": "vault_scaffold", "status": "changed", "message": "installed"},
        {"name": "vault_registry", "status": "changed", "message": "registered"},
    ]
    if error:
        steps.append({"name": "managed_runtime", "status": "error", "message": "pip failed"})
    return {"status": "error" if error else "ok", "vault_root": str(target), "steps": steps}


def test_lifecycle_owners_match_launcher_catalogue():
    entries = {
        entry.command_id: entry
        for entry in LAUNCHER_CATALOGUE.entries
        if entry.command_id in {"brain.install", "brain.uninstall", "brain.upgrade"}
    }
    owners = {
        owner.command_id: owner
        for owner in LAUNCHER_OWNERS.entries
        if owner.command_id in entries
    }

    assert tuple(entries) == ("brain.install", "brain.uninstall", "brain.upgrade")
    assert (
        entries["brain.install"].owner_ref
        == owners["brain.install"].owner_ref
        == "_launcher.lifecycle:install"
    )
    assert (
        entries["brain.uninstall"].owner_ref
        == owners["brain.uninstall"].owner_ref
        == "_launcher.lifecycle:uninstall"
    )
    assert (
        entries["brain.upgrade"].owner_ref
        == owners["brain.upgrade"].owner_ref
        == "_launcher.lifecycle:upgrade"
    )
    assert all(entry.required_providers == ("caller_filesystem",) for entry in entries.values())


def test_lifecycle_request_grammar_is_closed(tmp_path):
    target = (tmp_path / "target").resolve()
    invalid = (
        lambda: BrainInstallRequest(target, "Not Valid"),
        lambda: BrainInstallRequest(target, "valid", mcp_scope="project"),
        lambda: BrainInstallRequest(target, "valid", client="all"),
        lambda: BrainUpgradeRequest(force="yes"),
        lambda: BrainUpgradeRequest(definition_sync="auto"),
    )
    for build in invalid:
        try:
            build()
        except ValueError:
            pass
        else:
            raise AssertionError("lifecycle request unexpectedly accepted an open value")


def test_install_requires_trusted_complete_distribution(tmp_path):
    request = BrainInstallRequest((tmp_path / "new").resolve(), "new-brain", client=InstallClient.ALL)

    result = _invocation(tmp_path, distribution=None).invoke(request)

    assert result.error.code is ErrorCode.CAPABILITY_UNAVAILABLE
    assert result.effects == "none"


def test_install_dry_run_validates_registry_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    target = (tmp_path / "new-brain").resolve()

    result = _invocation(tmp_path, dry_run=True).invoke(
        BrainInstallRequest(
            target,
            "new-brain",
            mcp_scope=InstallMcpScope.SKIP,
            client=InstallClient.CLAUDE,
        )
    )

    assert result.result.status is LifecycleStatus.PLANNED
    assert result.result.mode is InstallMode.FRESH
    assert result.result.brain_core_version == CORE_VERSION
    steps = {step.name: step.status for step in result.result.steps}
    assert steps["managed_runtime"] is LifecycleStatus.PLANNED, "skip skips MCP registration only"
    assert steps["mcp_transport"] is LifecycleStatus.NOOP, "the preview lists the step execute reports"
    assert result.committed_effects == ()
    assert not target.exists()
    assert not (tmp_path / "config").exists()


def test_install_maps_changed_steps_and_preserves_preinstall_mode(tmp_path, monkeypatch):
    import install
    _probe_reports(monkeypatch)

    target = (tmp_path / "existing").resolve()
    target.mkdir()
    (target / "note.md").write_text("preserve\n")
    monkeypatch.setattr(install, "install_vault_action", lambda *_args, **_kwargs: _raw_install(target))
    receipts = _Receipts()

    result = _invocation(tmp_path, receipts=receipts).invoke(
        BrainInstallRequest(target, "existing", client=InstallClient.ALL)
    )

    assert result.result.status is LifecycleStatus.CHANGED
    assert result.result.mode is InstallMode.EXISTING_VAULT
    assert len(result.committed_effects) == 2
    assert receipts.values[-1].state is ReceiptState.COMMITTED


def test_install_retains_known_partial_steps(tmp_path, monkeypatch):
    import install
    _probe_reports(monkeypatch)

    target = (tmp_path / "partial").resolve()
    monkeypatch.setattr(
        install,
        "install_vault_action",
        lambda *_args, **_kwargs: _raw_install(target, error=True),
    )

    result = _invocation(tmp_path).invoke(BrainInstallRequest(target, "partial", client=InstallClient.ALL))

    assert result.status == "partial"
    assert len(result.committed_effects) == 2
    assert "pip failed" in result.error.message


def test_uninstall_dry_run_preserves_system_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    vault = _vault(tmp_path)
    (vault / ".venv").mkdir()

    result = _invocation(tmp_path, vault=vault, dry_run=True).invoke(
        BrainUninstallRequest()
    )

    assert result.result.status is LifecycleStatus.PLANNED
    assert len(result.result.removed_paths) == 3
    assert (vault / ".brain-core").is_dir()
    assert (vault / ".brain").is_dir()
    assert (vault / ".venv").is_dir()


def test_uninstall_removes_only_system_paths_and_preserves_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    vault = _vault(tmp_path)
    (vault / ".venv").mkdir()
    note = vault / "note.md"
    note.write_text("preserve\n")
    server = {"command": "/managed/python", "args": [], "env": {}}
    config_path = vault / ".mcp.json"
    config_path.write_text(json.dumps({"mcpServers": {"brain": server}}))
    (vault / ".brain" / "local" / "init-state.json").write_text(
        json.dumps(
            {
                "version": 2,
                "records": [
                    {
                        "schema": "brain.mcp-registration/2",
                        "client": "claude",
                        "scope": "project",
                        "target_path": str(vault),
                        "config_path": str(config_path),
                        "server_config": server,
                    }
                ],
            }
        )
    )

    result = _invocation(tmp_path, vault=vault).invoke(BrainUninstallRequest())

    assert result.result.status is LifecycleStatus.CHANGED
    assert note.read_text() == "preserve\n"
    assert not (vault / ".brain-core").exists()
    assert not (vault / ".brain").exists()
    assert not (vault / ".venv").exists()
    assert not config_path.exists()
    assert any(effect.subject == f"file:{config_path}" for effect in result.committed_effects)


def test_uninstall_removes_every_brain_bootstrap_line_and_keeps_the_prose(tmp_path, monkeypatch):
    from _bootstrap.mcp_state import CLAUDE_MD_BOOTSTRAP_VAULT

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    vault = _vault(tmp_path)
    retired = "ALWAYS DO FIRST: Call MCP `session.start`, else read `.brain-core/index.md` if it exists."
    claude_md = vault / "CLAUDE.md"
    claude_md.write_bytes(f"# Notes\r\nKeep this.\r\n\r\n{retired}\r\n{CLAUDE_MD_BOOTSTRAP_VAULT}\n".encode())

    result = _invocation(tmp_path, vault=vault).invoke(BrainUninstallRequest())

    assert result.result.status is LifecycleStatus.CHANGED
    assert claude_md.read_bytes() == b"# Notes\r\nKeep this.\r\n"


def test_uninstall_refuses_symlinked_system_state_before_mutation(tmp_path):
    vault = _vault(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    (vault / ".brain").rename(vault / ".brain-real")
    (vault / ".brain").symlink_to(external, target_is_directory=True)

    result = _invocation(tmp_path, vault=vault).invoke(BrainUninstallRequest())

    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert external.is_dir()
    assert (vault / ".brain-core").is_dir()


def test_uninstall_recursive_failure_is_outcome_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    vault = _vault(tmp_path)
    monkeypatch.setattr(lifecycle.shutil, "rmtree", lambda _path: (_ for _ in ()).throw(OSError("busy")))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUninstallRequest())

    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert result.effects == "unknown"
    assert result.retryable is False
    assert result.error.details.recovery_paths
    assert "partially deleted" in result.error.message


def test_uninstall_refuses_unowned_native_transport_before_any_deletion(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    vault = _vault(tmp_path)
    config = vault / ".mcp.json"
    config.write_text(json.dumps({"mcpServers": {"brain": {"command": "/legacy/python"}}}))
    before = config.read_bytes()
    result = _invocation(tmp_path, vault=vault).invoke(BrainUninstallRequest())
    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert config.read_bytes() == before
    assert (vault / ".brain-core").is_dir()


def test_upgrade_projects_dry_run_and_closed_policies(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    calls = []
    followup = {
        "id": "configure_managed_approvals",
        "reason": "managed_approvals_available",
        "message": "Optional: inspect managed approvals before choosing configuration.",
        "command": ["brain", "approvals", "inspect", "--json"],
    }

    def fake_upgrade(*args, **kwargs):
        calls.append((args, kwargs))
        return {
            "status": "ok",
            "old_version": "0.54.41",
            "new_version": CORE_VERSION,
            "files_added": ["one"],
            "files_modified": ["two", "three"],
            "files_removed": [],
            "precompile_patch_migrations_preview": [
                {"version": "0.62.2", "target": "pre_compile_patch"}
            ],
            "migrations_preview": [
                {"version": "0.55.0", "target": "post_compile"}
            ],
            "followups": [followup],
        }

    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type("Upgrade", (), {"upgrade": staticmethod(fake_upgrade)})),
    )
    result = _invocation(tmp_path, vault=vault, dry_run=True).invoke(
        BrainUpgradeRequest(
            definition_sync=UpgradePolicy.DISABLE,
            dependency_sync=UpgradePolicy.ENABLE,
        )
    )

    assert result.result.status is LifecycleStatus.PLANNED
    assert (result.result.files_added, result.result.files_modified) == (1, 2)
    assert result.result.migrations == (
        "0.62.2@pre_compile_patch",
        "0.55.0",
    )
    assert result.committed_effects == ()
    assert calls[0][1]["sync"] is False
    assert calls[0][1]["sync_deps"] is True
    assert calls[0][1]["dry_run"] is True
    projection = project_launcher_result(result)
    assert projection.structured_content["result"]["followups"] == [followup]
    assert followup["message"] in projection.concise_text
    assert "Run: brain approvals inspect --json" in projection.concise_text


def test_upgrade_success_receipts_core_and_error_is_unknown(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    cli_binary = tmp_path / "bin" / "brain"
    cli_binary.parent.mkdir()
    cli_binary.write_text("old cli\n")
    cli_binary.chmod(0o755)
    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type(
            "Upgrade",
            (),
            {
                "upgrade": staticmethod(
                    lambda *_args, **kwargs: {
                        "status": "ok",
                        "old_version": "0.54.41",
                        "new_version": CORE_VERSION,
                        "files_added": [],
                        "files_modified": ["VERSION"],
                        "files_removed": [],
                        "cutover_commit": kwargs["commit_callback"]({}),
                    }
                )
            },
        )),
    )
    success = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(replace_cli=True))
    assert success.status == "ok", success
    assert success.result.status is LifecycleStatus.CHANGED
    assert success.committed_effects[0].subject == f"upgrade:{vault}"
    assert f'BRAIN_INSTALL_REF="v{CORE_VERSION}"' in cli_binary.read_text()
    assert stat.S_IMODE(cli_binary.stat().st_mode) == 0o755
    assert success.committed_effects[1].subject == f"file:{cli_binary}"

    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type(
            "Upgrade",
            (),
            {
                "upgrade": staticmethod(
                    lambda *_args, **_kwargs: {
                        "status": "error",
                        "message": "rollback uncertain",
                        "rollback_verified": False,
                    }
                )
            },
        )),
    )
    failed = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert failed.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert failed.effects == "unknown"


def test_upgrade_fails_closed_when_external_rollback_is_not_proven(
    tmp_path, monkeypatch
):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    recovery = str((tmp_path / "machine" / "old-cli.backup").resolve())
    receipts = _Receipts()
    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type(
            "Upgrade",
            (),
            {
                "upgrade": staticmethod(
                    lambda *_args, **_kwargs: {
                        "status": "error",
                        "message": "CLI rollback could not be verified",
                        "rollback_verified": True,
                        "recovery_paths": [recovery],
                        "cutover_commit": {
                            "status": "error",
                            "external_rollback_verified": None,
                            "recovery_paths": [recovery],
                        },
                    }
                )
            },
        )),
    )

    result = _invocation(
        tmp_path,
        vault=vault,
        receipts=receipts,
    ).invoke(BrainUpgradeRequest())

    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert result.effects == "unknown"
    assert result.error.details.recovery_paths == (recovery,)
    assert receipts.values[-1].recovery_paths == (recovery,)
    projected = project_launcher_result(result)
    assert projected.structured_content["error"]["details"][
        "recovery_paths"
    ] == [recovery]


def test_verified_upgrade_rollback_with_residual_staging_is_known_partial(
    tmp_path,
    monkeypatch,
):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    recovery = str((tmp_path / "machine" / ".cli.stage").resolve())
    receipts = _Receipts()
    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type(
            "Upgrade",
            (),
            {
                "upgrade": staticmethod(
                    lambda *_args, **_kwargs: {
                        "status": "error",
                        "message": "Upgrade rolled back; staging cleanup failed.",
                        "rollback_verified": True,
                        "recovery_paths": [recovery],
                        "cutover_commit": {
                            "status": "error",
                            "external_rollback_verified": True,
                            "recovery_paths": [recovery],
                        },
                    }
                )
            },
        )),
    )

    result = _invocation(
        tmp_path,
        vault=vault,
        receipts=receipts,
    ).invoke(BrainUpgradeRequest())

    assert result.status == "partial"
    assert result.error.details.recovery_paths == (recovery,)
    assert tuple(effect.subject for effect in result.committed_effects) == (
        f"recovery:{recovery}",
    )
    assert receipts.values[-1].state is ReceiptState.KNOWN_PARTIAL
    assert receipts.values[-1].recovery_paths == (recovery,)
    projected = project_launcher_result(result)
    assert projected.structured_content["error"]["details"][
        "recovery_paths"
    ] == [recovery]


def test_upgrade_completion_projects_readiness_failure_and_orphan_follow_up():
    result = {
        "mcp_registration_repair": {
            "outcome": "error",
            "message": "MCP registration repair failed",
        },
        "runtime_readiness": {
            "outcome": "error",
            "message": "warm-up failed",
        },
        "runtime_orphans": {
            "outcome": "follow_up",
            "message": "one orphan is a safe cleanup candidate",
        },
    }

    steps = {
        step.name: step for step in lifecycle._reconciliation_steps(result)
    }

    assert lifecycle._reconciliation_failed(result) is True
    assert steps["mcp_registration"].status is LifecycleStatus.CHANGED
    assert steps["runtime_readiness"].status is LifecycleStatus.CHANGED
    assert steps["runtime_orphans"].status is LifecycleStatus.PLANNED


def test_upgrade_completion_projects_committed_cli_cleanup_recovery():
    recovery = "/machine/lib/brain-cli/.old.backup"
    result = {
        "cutover_commit": {
            "cleanup_recovery_paths": [recovery],
        }
    }

    steps = lifecycle._reconciliation_steps(result)

    assert lifecycle._reconciliation_failed(result) is True
    assert len(steps) == 1
    assert steps[0].name == "cli_backup_cleanup"
    assert recovery in steps[0].message
    assert lifecycle._reconciliation_recovery_paths(result) == (recovery,)


def test_upgrade_partial_carries_typed_cli_cleanup_recovery_paths(
    tmp_path, monkeypatch
):
    import _distribution

    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    recovery = (tmp_path / "prefix" / "old.backup").resolve()
    installed = _distribution.InstalledDistribution(
        (tmp_path / "bin" / "brain").resolve(),
        (tmp_path / "lib" / "brain-cli" / _distribution.source_versions(REPO_ROOT).cli_version).resolve(),
        _distribution.source_versions(REPO_ROOT).cli_version,
        CORE_VERSION,
        "sha256:abc",
        (recovery,),
    )
    monkeypatch.setattr(_distribution, "install_from_source", lambda *_args, **_kwargs: installed)

    def fake_upgrade(*_args, **kwargs):
        return {
            "status": "ok",
            "old_version": "0.54.41",
            "new_version": CORE_VERSION,
            "files_added": [],
            "files_modified": ["VERSION"],
            "files_removed": [],
            "cutover_commit": kwargs["commit_callback"]({}),
        }

    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type("Upgrade", (), {"upgrade": staticmethod(fake_upgrade)})),
    )

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(replace_cli=True))

    assert result.status == "partial"
    assert isinstance(result.error.details, RecoveryRequiredDetails)
    assert result.error.details.recovery_paths == (str(recovery),)
    projected = project_launcher_result(result)
    assert projected.structured_content["error"]["details"][
        "recovery_paths"
    ] == [str(recovery)]


def test_a_skip_install_whose_runtime_fails_reports_core_notes(tmp_path, monkeypatch):
    """On the launcher route (approvals present), the runtime remedy reaches the person."""
    import install

    target = (tmp_path / "skip").resolve()
    raw = {"status": "partial", "steps": [
        {"name": "vault_scaffold", "status": "changed", "message": "Created Brain vault scaffold.", "path": str(target)},
        {"name": "managed_runtime", "status": "error", "message": "Could not provision managed runtime: no 3.12"},
        {"name": "mcp_transport", "status": "noop", "message": "MCP registration skipped."},
    ], "notes": ["Vault scaffold is present, but the managed runtime is not: run brain runtime repair."]}
    monkeypatch.setattr(install, "install_vault_action", lambda *_args, **_kwargs: raw)

    result = _invocation(tmp_path).invoke(BrainInstallRequest(target, "skip", mcp_scope=InstallMcpScope.SKIP))

    assert result.status == "partial", result
    assert "no 3.12" in result.error.message and "brain runtime repair" in result.error.message


def test_a_clean_install_carries_core_notes_as_follow_ups(tmp_path, monkeypatch):
    import install

    target = (tmp_path / "skip").resolve()
    raw = {"status": "ok", "steps": [
        {"name": "vault_scaffold", "status": "changed", "message": "Created Brain vault scaffold.", "path": str(target)},
    ], "notes": ["Register MCP later with brain mcp configure."]}
    monkeypatch.setattr(install, "install_vault_action", lambda *_args, **_kwargs: raw)

    result = _invocation(tmp_path).invoke(BrainInstallRequest(target, "skip", mcp_scope=InstallMcpScope.SKIP))

    assert result.status == "ok", result
    assert [warning.message for warning in result.warnings] == ["Register MCP later with brain mcp configure."]


def _fake_upgrader(monkeypatch, result_factory):
    calls = []

    def fake_upgrade(*args, **kwargs):
        calls.append((args, kwargs))
        return result_factory(kwargs)

    monkeypatch.setattr(
        lifecycle,
        "_load_upgrade",
        lambda _core: _emulated(type("Upgrade", (), {"upgrade": staticmethod(fake_upgrade)})),
    )
    return calls


def test_skipped_core_failure_after_reconciliation_is_not_reported_as_no_effect(tmp_path, monkeypatch):
    vault = _vault(tmp_path, CORE_VERSION)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, lambda kwargs: {
        "status": "partial", "core_skipped": True,
        "old_version": CORE_VERSION, "new_version": CORE_VERSION,
        "router_compile": {"outcome": "ok"},
        "workspace_upgrade": {"outcome": "error", "message": "Child admission failed"},
    })
    receipts = _Receipts()
    result = _invocation(tmp_path, vault=vault, receipts=receipts).invoke(BrainUpgradeRequest())
    assert result.status == "error", result
    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert result.effects == "unknown"
    assert receipts.values[-1].state is ReceiptState.UNKNOWN


def test_upgrade_content_ahead_refusal_is_a_no_effect_conflict(tmp_path, monkeypatch):
    """A source older than the recorded content is refused like the preflight's own downgrade refusal (DD-084)."""
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    message = (
        "Upgrade refused — this source is 0.54.41 but the Brain's content is at 0.60.0 "
        "(the migration ledger records 0.60.0 above this source). Migrations only run forward."
    )
    receipts = _Receipts()
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error",
        "old_version": "0.54.41",
        "new_version": CORE_VERSION,
        "reason": "content_ahead",
        "rollback_verified": True,
        "message": message,
    })

    result = _invocation(tmp_path, vault=vault, receipts=receipts).invoke(BrainUpgradeRequest(force=True))

    assert result.status == "error"
    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert result.error.message == message
    assert receipts.values[-1].state is ReceiptState.NONE


def test_upgrade_downgrade_is_refused_by_the_cli_preflight_with_no_effect(tmp_path, monkeypatch):
    vault = _vault(tmp_path, version="9.9.9")
    _register(monkeypatch, tmp_path, vault)
    _probe_reports(monkeypatch)
    _fake_upgrader(monkeypatch, lambda _kwargs: {"status": "ok"})

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(force=True))

    assert result.error.code is ErrorCode.CONFLICT and result.effects == "none"
    assert "newer than this CLI distribution" in result.error.message


def test_upgrade_force_on_a_same_version_vault_projects_no_migrations(tmp_path, monkeypatch):
    vault = _vault(tmp_path, version=CORE_VERSION)
    _register(monkeypatch, tmp_path, vault)
    calls = _fake_upgrader(monkeypatch, lambda kwargs: {
        "status": "ok",
        "old_version": CORE_VERSION,
        "new_version": CORE_VERSION,
        "files_added": [],
        "files_modified": [],
        "files_removed": [],
        "router_compile": {"outcome": "ok"},
        "cutover_commit": kwargs["commit_callback"]({}),
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(force=True))

    assert result.status == "ok"
    assert result.result.migrations == ()
    assert calls[0][1]["force"] is True


def _partial_after_commit(extra):
    def factory(kwargs):
        return {
            "status": "partial",
            "old_version": "0.54.41",
            "new_version": CORE_VERSION,
            "files_added": [],
            "files_modified": ["scripts/upgrade.py"],
            "files_removed": [],
            "cutover_commit": kwargs["commit_callback"]({}),
            **extra,
        }
    return factory


def test_upgrade_version_commit_failure_is_partial_with_a_rerun_next_action(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, _partial_after_commit({
        "version_commit": {"outcome": "error", "message": "could not write .brain-core/VERSION: disk full"},
    }))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "partial"
    assert result.error.code is ErrorCode.CONFLICT
    assert result.error.next_action.instruction.startswith("Rerun the same upgrade")
    assert result.committed_effects[0].subject == f"upgrade:{vault}"
    projected = project_launcher_result(result)
    assert "Rerun the same upgrade" in projected.structured_content["error"]["next_action"]["instruction"]


def test_upgrade_router_compile_failure_is_partial_with_refresh_router_next_action(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, _partial_after_commit({
        "router_compile": {"outcome": "error", "message": "Router recompilation failed after the commit: boom"},
    }))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "partial"
    assert "runtime.refresh-router" in result.error.next_action.instruction


def test_upgrade_completion_projects_version_commit_and_router_compile_steps():
    result = {
        "version_commit": {"outcome": "error", "message": "could not write VERSION"},
        "router_compile": {"outcome": "error", "message": "router boom"},
    }

    steps = {step.name: step for step in lifecycle._reconciliation_steps(result)}

    assert lifecycle._reconciliation_failed(result) is True
    assert steps["version_commit"].status is LifecycleStatus.CHANGED
    assert steps["version_commit"].message == "could not write VERSION"
    assert steps["router_compile"].status is LifecycleStatus.CHANGED
    assert lifecycle._reconciliation_failed({"router_compile": {"outcome": "ok"}}) is False


def test_upgrade_version_unreadable_refusal_is_a_no_effect_conflict(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    message = f"Upgrade refused — {vault}/.brain-core/VERSION holds '01.0.0', not a version of the form X.Y.Z"
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error",
        "old_version": "01.0.0",
        "new_version": CORE_VERSION,
        "reason": "version_unreadable",
        "rollback_verified": True,
        "message": message,
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert result.error.message == message


def test_upgrade_ledger_unreadable_refusal_is_a_no_effect_conflict(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    message = f"Upgrade refused — the migration ledger cannot be read ({vault}/.brain/local/migrations.json: ...)"
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error",
        "old_version": "0.54.41",
        "new_version": CORE_VERSION,
        "reason": "ledger_unreadable",
        "rollback_verified": True,
        "message": message,
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert result.error.message == message


def _ok_result(kwargs, **extra):
    return {
        "status": "ok",
        "old_version": "0.54.41",
        "new_version": CORE_VERSION,
        "files_added": [],
        "files_modified": ["scripts/upgrade.py"],
        "files_removed": [],
        "router_compile": {"outcome": "ok"},
        "cutover_commit": kwargs["commit_callback"]({}),
        **extra,
    }


def test_upgrade_warnings_reach_the_launcher_result_on_ok(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, lambda kwargs: _ok_result(kwargs, warnings=[
        {"stage": "version_guard", "code": "core_mismatch", "message": "The installed Brain Core differs; re-applying it."},
        {"stage": "upgrade_start", "code": "interrupted_previous_upgrade", "message": "A previous upgrade was interrupted."},
        {"stage": "post_compile_snapshot_seed", "code": "post_compile_snapshot_seed_unavailable", "message": "no router"},
    ]))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "ok"
    assert [(w.code, w.message) for w in result.warnings] == [
        (WarningCode.FOLLOW_UP_REQUIRED, "core_mismatch: The installed Brain Core differs; re-applying it."),
        (WarningCode.FOLLOW_UP_REQUIRED, "interrupted_previous_upgrade: A previous upgrade was interrupted."),
        (WarningCode.DEGRADED_CAPABILITY, "post_compile_snapshot_seed_unavailable: no router"),
    ]
    projected = project_launcher_result(result)
    assert projected.structured_content["warnings"][0]["code"] == "follow_up_required"


def test_upgrade_warnings_reach_the_launcher_result_on_noop_and_partial(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    interrupted = {"code": "interrupted_previous_upgrade", "message": "interrupted during dependency_sync"}
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "skipped",
        "old_version": CORE_VERSION,
        "new_version": CORE_VERSION,
        "message": f"Already at {CORE_VERSION}.",
        "warnings": [interrupted],
    })
    skipped = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert skipped.result.status is LifecycleStatus.NOOP
    assert [w.code for w in skipped.warnings] == [WarningCode.FOLLOW_UP_REQUIRED]

    not_durable = {"code": "version_commit_not_durable", "message": "VERSION is written but not fsynced"}
    _fake_upgrader(monkeypatch, _partial_after_commit({
        "router_compile": {"outcome": "error", "message": "boom"},
        "warnings": [not_durable],
    }))
    partial = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert partial.status == "partial"
    assert [(w.code, w.message) for w in partial.warnings] == [
        (WarningCode.DEGRADED_CAPABILITY, "version_commit_not_durable: VERSION is written but not fsynced"),
    ]


def test_upgrade_force_on_a_same_version_vault_runs_the_real_core_and_no_migration(tmp_path, monkeypatch, fake_home):
    """Through the launcher and the real distribution core: force re-applies, migrations are seeded, none run."""
    import shutil

    from test_upgrade import _make_minimal_upgrade_vault

    vault = _make_minimal_upgrade_vault(tmp_path, version=CORE_VERSION).resolve()
    shutil.rmtree(vault / ".brain-core")
    shutil.copytree(
        REPO_ROOT / "src" / "brain-core", vault / ".brain-core",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    _register(monkeypatch, tmp_path, vault)
    (tmp_path / "bin").mkdir()

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(
        force=True, definition_sync=UpgradePolicy.DISABLE, dependency_sync=UpgradePolicy.DISABLE,
    ))

    assert result.status == "ok", getattr(result, "error", None)
    assert result.result.status is LifecycleStatus.CHANGED
    assert result.result.old_version == result.result.new_version == CORE_VERSION
    assert result.result.migrations == ()
    assert (vault / ".brain-core" / "VERSION").read_text().strip() == CORE_VERSION
    ledger = json.loads((vault / ".brain" / "local" / "migrations.json").read_text())["migrations"]
    assert ledger, "every migration at or below VERSION is seeded"
    assert {entry["status"] for entry in ledger.values()} == {"backfilled"}
    assert {entry["recorded_from"] for entry in ledger.values()} == {f"installed-version:{CORE_VERSION}"}


def test_upgrade_journal_unreadable_refusal_is_a_no_effect_conflict(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    message = "Upgrade refused — the rollback journal of an interrupted upgrade cannot be read (...)"
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error",
        "old_version": "0.54.41",
        "new_version": CORE_VERSION,
        "reason": "journal_unreadable",
        "rollback_verified": True,
        "message": message,
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.error.code is ErrorCode.CONFLICT
    assert result.effects == "none"
    assert result.error.message == message


_RECOVERED = {"stage": "upgrade_start", "code": "recovered_interrupted_upgrade", "message": "A previous upgrade was rolled back from its journal."}
_RECOVERY = {"action": "restored", "journal": "/state/brain/upgrade-journals/abc", "restored_paths": 3, "preserved_paths": 0, "recovery_directory": None}


def test_upgrade_recovery_warning_requires_follow_up_and_the_recovery_is_an_effect(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, lambda kwargs: _ok_result(kwargs, warnings=[_RECOVERED], recovery=_RECOVERY))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "ok"
    assert [(w.code, w.message) for w in result.warnings] == [
        (WarningCode.FOLLOW_UP_REQUIRED, "recovered_interrupted_upgrade: A previous upgrade was rolled back from its journal."),
    ]
    assert result.committed_effects[0] == CommittedEffect(BrainUpgradeRequest.COMMAND_ID, "upgrade-recovery:/state/brain/upgrade-journals/abc")
    assert len(result.committed_effects) == 2


def test_a_refusal_after_a_recovery_is_partial_with_the_recovery_as_its_effect(tmp_path, monkeypatch):
    """A refused run that restored a journal did something; it is never reported as a no-effect error."""
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    message = "Upgrade refused — this source is 0.9.0 but the Brain's content is at 1.0.0."
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error", "old_version": "1.0.0", "new_version": "0.9.0", "reason": "content_ahead",
        "rollback_verified": True, "message": message, "warnings": [_RECOVERED], "recovery": _RECOVERY,
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "partial"
    assert result.error.code is ErrorCode.CONFLICT and result.error.message == message
    assert result.committed_effects == (CommittedEffect(BrainUpgradeRequest.COMMAND_ID, "upgrade-recovery:/state/brain/upgrade-journals/abc"),)
    assert [w.code for w in result.warnings] == [WarningCode.FOLLOW_UP_REQUIRED]


def test_a_skip_after_a_recovery_carries_the_recovery_effect(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "skipped", "old_version": CORE_VERSION, "new_version": CORE_VERSION,
        "message": f"Already at {CORE_VERSION}.", "warnings": [_RECOVERED], "recovery": _RECOVERY,
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "ok" and result.result.status is LifecycleStatus.NOOP
    assert result.committed_effects == (CommittedEffect(BrainUpgradeRequest.COMMAND_ID, "upgrade-recovery:/state/brain/upgrade-journals/abc"),)


def test_a_next_run_restore_that_does_not_verify_is_an_unknown_outcome(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    journal = "/state/brain/upgrade-journals/abc"
    _fake_upgrader(monkeypatch, lambda _kwargs: {
        "status": "error", "old_version": "1.0.0", "new_version": CORE_VERSION,
        "message": "Upgrade stopped — the interrupted upgrade 1.0.0 → 2.0.0 could not be rolled back.",
        "rollback_verified": False, "recovery_paths": [journal, "/vault/.brain/notes.txt"],
        "rollback": {"vault_state": "unverified", "errors": ["x"], "recovery_paths": [journal]},
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "error" and result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert result.effects == "unknown"
    assert result.error.details.recovery_paths == ("/state/brain/upgrade-journals/abc", "/vault/.brain/notes.txt")


def test_outer_upgrade_partial_keeps_folder_followup_and_verified_durable_pointer(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    phase = {'outcome': 'partial', 'message': 'blocked-folder: Ownership rule workspace_parent; review root and default_parent.',
             'result': {'status': 'partial', 'error': {'details': {'progress': {'folders': [
                 {'path': '/changed-folder', 'status': 'changed'},
                 {'path': '/blocked-folder', 'status': 'blocked', 'message': 'workspace_parent'},
             ]}}}, 'result': {'committed_effects': [{'subject': 'file:/changed-folder/.brain/local/workspace.yaml'}]}}}
    raw = _partial_after_commit({'workspace_upgrade': phase})
    def committed(kwargs):
        result = raw(kwargs)
        import upgrade
        upgrade._write_upgrade_log(str(vault), result)
        return result
    _fake_upgrader(monkeypatch, committed)
    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert result.status == 'partial', result
    projected = project_launcher_result(result).structured_content
    assert 'blocked-folder' in projected['error']['message']
    assert 'workspace_parent' in projected['error']['message']
    log = vault / '.brain/local/last-upgrade.json'
    assert str(log) in projected['error']['message']
    assert 'workspace_upgrade.result' in projected['error']['message']
    assert json.loads(log.read_text())['workspace_upgrade'] == phase
    assert 'default_parent' in result.error.next_action.instruction
    assert 'rerun brain upgrade' in result.error.next_action.instruction
    assert any(e.subject == 'file:/changed-folder/.brain/local/workspace.yaml' for e in result.committed_effects)


def test_outer_upgrade_does_not_point_to_stale_upgrade_log(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    (vault / '.brain/local/last-upgrade.json').write_text('{"workspace_upgrade":{"outcome":"ok"}}')
    _fake_upgrader(monkeypatch, _partial_after_commit({
        'workspace_upgrade': {'outcome': 'partial', 'message': 'blocked-folder: review root metadata'},
    }))
    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert result.status == 'partial', result
    assert 'blocked-folder' in result.error.message
    assert 'Folder outcomes:' not in result.error.message


def test_upgrade_preserves_a_current_shared_cli_and_unrelated_newer_brain(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    other = tmp_path / "other"
    (other / ".brain-core").mkdir(parents=True)
    (other / ".brain-core/VERSION").write_text("99.0.0\n")
    registry = tmp_path / "config/brain/vaults"
    registry.write_text(registry.read_text() + f"other\tlocal\t{other}\n")
    binary = tmp_path / "bin/brain"
    binary.parent.mkdir()
    binary.write_bytes(b"healthy shared CLI fixture")
    _probe_reports(monkeypatch)
    calls = _record_cli_install(monkeypatch, tmp_path)
    _fake_upgrader(monkeypatch, lambda kwargs: _ok_result(kwargs))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    assert binary.read_bytes() == b"healthy shared CLI fixture"
    assert (other / ".brain-core/VERSION").read_text() == "99.0.0\n"
    assert result.result.preflight.registry_complete is False
    assert result.result.preflight.affected_brain_ids == ()
    assert result.result.cli_distribution_fingerprint is None
    assert [effect.subject for effect in result.committed_effects] == [f"upgrade:{vault}"]
    assert calls == [] and result.warnings == ()
    assert result.result.post_commit_reconciliation[-1] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.NOOP, "The shared Brain CLI is current and was preserved.")


def test_upgrade_requires_preservation_callback_before_reporting_commit(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, lambda kwargs: {"status": "ok", "new_version": CORE_VERSION})
    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())
    assert result.status == "error"
    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN


def test_explicit_skip_never_bootstraps_a_missing_cli(tmp_path, monkeypatch):
    import install
    def forbidden(*args, **kwargs):
        pytest.fail('explicit skip attempted global CLI bootstrap')
    monkeypatch.setattr('_distribution.install_from_source', forbidden)
    target = (tmp_path / 'skipped').resolve()
    monkeypatch.setattr(install, 'install_vault_action', lambda *_a, **_k: _raw_install(target))
    invocation = _invocation(tmp_path)
    assert not invocation._context.cli_binary.exists()
    result = invocation.invoke(BrainInstallRequest(target, 'skipped', mcp_scope=InstallMcpScope.SKIP, skip_cli=True))
    assert result.status == 'ok'
    assert not invocation._context.cli_binary.exists()


def test_skip_and_replace_are_conflicting_intents(tmp_path):
    with pytest.raises(ValueError, match='cannot be combined'):
        BrainInstallRequest(tmp_path / 'vault', 'example', mcp_scope=InstallMcpScope.SKIP,
                            skip_cli=True, replace_cli=True)


# ---------------------------------------------------------------------------
# brain.install refreshes the shared CLI through the one refresh decision
# ---------------------------------------------------------------------------

def _registry_rows(monkeypatch, tmp_path, *rows):
    config = tmp_path / "config"
    registry = config / "brain" / "vaults"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("# brain registry v2\n" + "".join(f"{brain_id}\tlocal\t{path}\n" for brain_id, path in rows))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _record_cli_install(monkeypatch, tmp_path):
    import _distribution

    calls = []

    def install(source_root, binary, *, bootstrap_python=None):
        calls.append((source_root, binary))
        return _distribution.InstalledDistribution(
            binary, (tmp_path / "lib" / "brain-cli" / "new").resolve(), "6.3.2", CORE_VERSION, "sha256:abc")

    monkeypatch.setattr(_distribution, "install_from_source", install)
    return calls


def test_install_refuses_a_floor_raising_refresh_before_any_change(tmp_path, monkeypatch):
    old = _vault(tmp_path, "0.70.0")
    _registry_rows(monkeypatch, tmp_path, ("old", old))
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    target = (tmp_path / "new-brain").resolve()
    request = BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP)

    for dry_run in (True, False):
        result = _invocation(tmp_path, dry_run=dry_run).invoke(request)
        assert result.status == "error" and result.effects == "none", result
        assert "brain upgrade --brain old" in result.error.message
        assert "recovery-only" in result.error.message
    assert calls == [] and not target.exists()

    preview = _invocation(tmp_path, dry_run=True).invoke(
        BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP, acknowledge_global_cli_cutover=True))
    assert preview.result.steps[0].name == "shared_cli"
    assert preview.result.steps[0].status is LifecycleStatus.PLANNED
    assert "refresh" in preview.result.steps[0].message
    assert calls == []


def test_install_refreshes_an_older_cli_and_warns_of_stale_rows(tmp_path, monkeypatch):
    import install

    gone = (tmp_path / "gone").resolve()
    _registry_rows(monkeypatch, tmp_path, ("gone", gone))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    target = (tmp_path / "new-brain").resolve()
    monkeypatch.setattr(install, "install_vault_action", lambda *_a, **_k: _raw_install(target))
    invocation = _invocation(tmp_path)

    result = invocation.invoke(BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP))

    assert result.status == "ok"
    assert calls == [(REPO_ROOT.resolve(), invocation._context.cli_binary)]
    assert CommittedEffect("brain.install", f"file:{invocation._context.cli_binary}") in result.committed_effects
    assert (result.result.steps[0].name, result.result.steps[0].status) == ("shared_cli", LifecycleStatus.CHANGED)
    stale = [warning for warning in result.warnings if warning.message.startswith("Registry entry gone:")]
    assert len(stale) == 1 and stale[0].code is WarningCode.FOLLOW_UP_REQUIRED


def test_install_preserves_a_current_cli_without_a_preflight(tmp_path, monkeypatch):
    import install

    # A stale row that would block a floor-raising refresh is irrelevant when nothing is refreshed.
    _registry_rows(monkeypatch, tmp_path, ("gone", (tmp_path / "gone").resolve()))
    _probe_reports(monkeypatch)
    calls = _record_cli_install(monkeypatch, tmp_path)
    target = (tmp_path / "new-brain").resolve()
    monkeypatch.setattr(install, "install_vault_action", lambda *_a, **_k: _raw_install(target))

    result = _invocation(tmp_path).invoke(BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP))

    assert result.status == "ok" and calls == [] and result.warnings == ()
    assert (result.result.steps[0].name, result.result.steps[0].status) == ("shared_cli", LifecycleStatus.NOOP)


def test_install_with_skip_reports_the_older_cli_it_leaves(tmp_path, monkeypatch):
    import install

    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    target = (tmp_path / "new-brain").resolve()
    monkeypatch.setattr(install, "install_vault_action", lambda *_a, **_k: _raw_install(target))

    result = _invocation(tmp_path).invoke(
        BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP, skip_cli=True))

    assert result.status == "ok" and calls == []
    assert any("was not refreshed" in warning.message and "0.76.0" in warning.message for warning in result.warnings)


def test_install_consent_fields_are_closed():
    with pytest.raises(ValueError, match="sorted and unique"):
        BrainInstallRequest(Path("/tmp/vault"), "example", mcp_scope=InstallMcpScope.SKIP,
                            excluded_stale_brain_ids=("b", "a"))
    with pytest.raises(ValueError, match="boolean"):
        BrainInstallRequest(Path("/tmp/vault"), "example", mcp_scope=InstallMcpScope.SKIP,
                            acknowledge_global_cli_cutover="yes")


def test_an_acknowledged_install_refreshes_and_reports_the_below_floor_brain(tmp_path, monkeypatch):
    import install

    old = _vault(tmp_path, "0.70.0")
    _registry_rows(monkeypatch, tmp_path, ("old", old))
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    target = (tmp_path / "new-brain").resolve()
    monkeypatch.setattr(install, "install_vault_action", lambda *_a, **_k: _raw_install(target))
    invocation = _invocation(tmp_path)

    result = invocation.invoke(BrainInstallRequest(target, "new-brain", mcp_scope=InstallMcpScope.SKIP,
                                                   acknowledge_global_cli_cutover=True))

    assert result.status == "ok"
    assert calls == [(REPO_ROOT.resolve(), invocation._context.cli_binary)]
    assert result.result.steps[0].message == "Did refresh the shared Brain CLI, which bundles an older Brain Core."


def test_upgrade_replacement_warns_of_a_stale_row_when_the_floor_does_not_rise(tmp_path, monkeypatch):
    vault = _vault(tmp_path, CORE_VERSION)
    gone = (tmp_path / "gone").resolve()
    _registry_rows(monkeypatch, tmp_path, ("selected", vault), ("gone", gone))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _fake_upgrader(monkeypatch, lambda kwargs: (
        kwargs["commit_callback"]({}) and {"status": "ok", "old_version": CORE_VERSION, "new_version": CORE_VERSION}))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(replace_cli=True))

    assert result.status == "ok", result
    assert len(calls) == 1
    preflight = result.result.preflight
    assert preflight.floor_raised is False and preflight.registry_complete is True
    assert preflight.previous_full_support_core_version == preflight.full_support_core_version == "0.76.0"
    stale = [warning for warning in result.warnings if warning.message.startswith("Registry entry gone:")]
    assert len(stale) == 1 and "brain registry remove-stale" in stale[0].message


def test_upgrade_with_skip_cli_only_probes_keeps_an_older_cli_and_reports_it(tmp_path, monkeypatch):
    vault = _vault(tmp_path, CORE_VERSION)
    # No row for the selected vault: a skipped CLI runs no preflight that could refuse it.
    _registry_rows(monkeypatch, tmp_path, ("gone", (tmp_path / "gone").resolve()))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _fake_upgrader(monkeypatch, lambda kwargs: (
        kwargs["commit_callback"]({}) and {"status": "ok", "old_version": CORE_VERSION, "new_version": CORE_VERSION}))

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(skip_cli=True))

    assert result.status == "ok", result
    assert calls == []
    assert result.result.cli_distribution_fingerprint is None
    assert result.result.preflight.registry_complete is False
    assert result.result.preflight.selected_brain_ids == () and result.result.preflight.registry_warnings == ()
    behind = [warning for warning in result.warnings if "bundles Brain Core 0.76.0" in warning.message]
    assert len(behind) == 1 and behind[0].code is WarningCode.FOLLOW_UP_REQUIRED
    assert result.result.post_commit_reconciliation[-1] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.NOOP, "Shared Brain CLI refresh skipped (skip_cli).")


def test_upgrade_skip_and_replace_are_conflicting_intents():
    with pytest.raises(ValueError, match="cannot be combined"):
        BrainUpgradeRequest(skip_cli=True, replace_cli=True)
    with pytest.raises(ValueError, match="boolean"):
        BrainUpgradeRequest(skip_cli="yes")


# ---------------------------------------------------------------------------
# brain.upgrade refreshes the shared CLI when needed, inside the Core transaction
# ---------------------------------------------------------------------------

def _transaction_recorder(monkeypatch, *, old_version="0.76.0"):
    """A Core upgrade that runs the coordinated commit callback, recording what it saw."""
    seen = []

    def upgrade(kwargs):
        seen.append(kwargs)
        if kwargs["dry_run"]:
            return {"status": "ok", "old_version": old_version, "new_version": CORE_VERSION}
        return {"status": "ok", "old_version": old_version, "new_version": CORE_VERSION,
                "files_modified": ["VERSION"], "cutover_commit": kwargs["commit_callback"]({})}

    _fake_upgrader(monkeypatch, upgrade)
    return seen


def test_upgrade_refreshes_an_older_cli_through_the_registry_preflight_inside_the_transaction(tmp_path, monkeypatch):
    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    seen = _transaction_recorder(monkeypatch)
    invocation = _invocation(tmp_path, vault=vault)

    result = invocation.invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    assert calls == [(REPO_ROOT.resolve(), invocation._context.cli_binary)]
    assert seen[0]["commit_callback"] is not None, "the refresh is installed by the Core transaction's commit step"
    assert result.result.preflight.registry_complete is True
    assert result.result.preflight.new_cli_version != result.result.preflight.old_cli_version
    assert result.result.cli_distribution_fingerprint == "sha256:abc"
    assert [effect.subject for effect in result.committed_effects] == [
        f"upgrade:{vault}", f"file:{invocation._context.cli_binary}", f"directory:{(tmp_path / 'lib/brain-cli/new').resolve()}"]
    assert result.result.post_commit_reconciliation[-1] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.CHANGED, "Did refresh the shared Brain CLI, which bundles an older Brain Core.")
    assert result.warnings == ()


def test_the_refreshed_cli_is_the_source_distribution_and_reports_the_target_core(tmp_path, monkeypatch):
    import os
    import subprocess

    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    _transaction_recorder(monkeypatch)
    invocation = _invocation(tmp_path, vault=vault)
    binary = invocation._context.cli_binary

    result = invocation.invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    report = subprocess.run([str(binary), "version", "--json"], capture_output=True, text=True, timeout=60,
                            env={**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]})
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout)["result"]["distributed_with_core_version"] == CORE_VERSION
    assert result.result.cli_distribution_fingerprint.startswith("sha256:")


def test_upgrade_dry_run_plans_the_refresh_and_changes_nothing(tmp_path, monkeypatch):
    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _transaction_recorder(monkeypatch)

    result = _invocation(tmp_path, vault=vault, dry_run=True).invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    assert calls == [] and result.committed_effects == ()
    assert result.result.preflight.registry_complete is True
    assert result.result.post_commit_reconciliation[-1] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.PLANNED, "Would refresh the shared Brain CLI, which bundles an older Brain Core.")


def test_upgrade_never_installs_a_missing_cli_unless_asked(tmp_path, monkeypatch):
    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _transaction_recorder(monkeypatch)
    invocation = _invocation(tmp_path, vault=vault)
    assert not invocation._context.cli_binary.exists()

    result = invocation.invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    assert calls == []
    assert result.result.preflight.new_cli_version == "uninstalled"
    assert result.result.post_commit_reconciliation[-1].message == (
        "No shared Brain CLI is installed; an upgrade installs one only with replace_cli.")


def test_an_unreadable_cli_refuses_the_upgrade_before_any_change_unless_skipped(tmp_path, monkeypatch):
    import _distribution

    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))

    def unreadable(_binary):
        raise ValueError("version --json exited 1")

    monkeypatch.setattr(_distribution, "probe_cli", unreadable)
    calls = _record_cli_install(monkeypatch, tmp_path)
    _transaction_recorder(monkeypatch)

    refused = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert refused.status == "error" and refused.effects == "none", refused
    assert "replace_cli" in refused.error.message and "skip_cli" in refused.error.message
    assert calls == [], "a refusal installs nothing"

    skipped = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(skip_cli=True))

    assert skipped.status == "ok", skipped
    assert calls == []
    assert any("could not be checked: version --json exited 1" in warning.message for warning in skipped.warnings)


def test_upgrade_refuses_a_floor_raising_refresh_before_any_change_until_acknowledged(tmp_path, monkeypatch):
    vault = _vault(tmp_path, "0.76.0")
    old = (tmp_path / "old").resolve()
    (old / ".brain-core").mkdir(parents=True)
    (old / ".brain-core/VERSION").write_text("0.75.0\n")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault), ("old", old))
    # A CLI from before enforcement reports its floor as advisory, so it counts as the 0.55.0 boundary.
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _transaction_recorder(monkeypatch)

    for dry_run in (True, False):
        refused = _invocation(tmp_path, vault=vault, dry_run=dry_run).invoke(BrainUpgradeRequest())
        assert refused.status == "error" and refused.effects == "none", refused
        assert "raises the full-support floor" in refused.error.message
        assert "old (Core 0.75.0): brain upgrade --brain old" in refused.error.message
    assert calls == [], "a refusal installs nothing"
    assert (vault / ".brain-core/VERSION").read_text() == "0.76.0\n"

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(acknowledge_global_cli_cutover=True))

    assert result.status == "ok", result
    assert len(calls) == 1
    assert result.result.preflight.floor_raised is True
    assert result.result.preflight.affected_brain_ids == ("old",)
    assert (old / ".brain-core/VERSION").read_text() == "0.75.0\n", "an acknowledged Brain is left recovery-only"


def test_a_failed_cli_install_rolls_the_core_back(tmp_path, monkeypatch, fake_home):
    """Through the real Core: the CLI install is the transaction's commit step, so its failure restores the Core."""
    import shutil

    import _distribution
    from test_upgrade import _make_minimal_upgrade_vault

    vault = _make_minimal_upgrade_vault(tmp_path, version="0.76.0").resolve()
    shutil.rmtree(vault / ".brain-core")
    shutil.copytree(REPO_ROOT / "src" / "brain-core", vault / ".brain-core",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (vault / ".brain-core" / "VERSION").write_text("0.76.0\n")
    _register(monkeypatch, tmp_path, vault)
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    before = {path.relative_to(vault).as_posix(): path.read_bytes()
              for path in sorted((vault / ".brain-core").rglob("*")) if path.is_file()}

    def failed_install(*_args, **_kwargs):
        raise _distribution.DistributionInstallError("CLI distribution install failed: disk full", rollback_verified=True)

    monkeypatch.setattr(_distribution, "install_from_source", failed_install)

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(
        definition_sync=UpgradePolicy.DISABLE, dependency_sync=UpgradePolicy.DISABLE))

    assert result.status == "error", result
    assert result.effects == "none" and result.error.code is ErrorCode.CONFLICT
    assert "coordinated cutover commit failed" in result.error.message and "disk full" in result.error.message
    after = {path.relative_to(vault).as_posix(): path.read_bytes()
             for path in sorted((vault / ".brain-core").rglob("*")) if path.is_file()}
    assert after == before


def test_a_current_core_never_refuses_over_a_refresh_it_cannot_install_and_its_fix_refreshes(
    tmp_path, monkeypatch, fake_home,
):
    """Through the real Core: an already-current run only decides and reports; its fix re-applies with the CLI."""
    import shlex
    import shutil

    from test_upgrade import _make_minimal_upgrade_vault

    vault = _make_minimal_upgrade_vault(tmp_path, version=CORE_VERSION).resolve()
    shutil.rmtree(vault / ".brain-core")
    shutil.copytree(REPO_ROOT / "src" / "brain-core", vault / ".brain-core",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    old = (tmp_path / "old").resolve()
    (old / ".brain-core").mkdir(parents=True)
    (old / ".brain-core/VERSION").write_text("0.75.0\n")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault), ("old", old))
    # A CLI from before enforcement bundling an older Core: its refresh raises the floor over "old".
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    policies = dict(definition_sync=UpgradePolicy.DISABLE, dependency_sync=UpgradePolicy.DISABLE)

    current = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(source_root=REPO_ROOT, **policies))

    assert current.status == "ok", current
    assert calls == []
    assert current.result.post_commit_reconciliation[-1] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.NOOP, "Brain Core is already current, so the shared Brain CLI was not refreshed.")
    assert current.result.preflight.registry_complete is False and current.result.preflight.affected_brain_ids == ()
    (warning,) = [warning for warning in current.warnings if "needs a refresh (refresh)" in warning.message]
    argv = shlex.split(warning.message.rsplit("together with: ", 1)[1])
    assert argv[:4] == ["brain", "upgrade", "--vault", str(vault)]
    fix = json.loads(argv[argv.index("--request-json") + 1])
    assert fix == {"force": True, "source_root": str(REPO_ROOT)}, "the fix selects the same source again"

    fixed = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(
        force=fix["force"], source_root=Path(fix["source_root"]), acknowledge_global_cli_cutover=True, **policies))

    assert fixed.status == "ok", fixed
    assert len(calls) == 1
    assert fixed.result.post_commit_reconciliation[-1].status is LifecycleStatus.CHANGED
    assert fixed.result.preflight.affected_brain_ids == ("old",)


def test_an_acquired_release_is_selected_again_by_its_version():
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory)
        (source / ".brain-source-receipt.json").write_text(json.dumps({"version": "0.77.0"}))
        assert lifecycle._source_reselection(source) == {"version": "0.77.0"}
        (source / ".brain-source-receipt.json").unlink()
        assert lifecycle._source_reselection(source) == {"source_root": str(source)}


def test_every_shared_cli_decision_has_its_wording():
    import _distribution

    assert set(lifecycle._shared_cli_actions()) == set(_distribution.RefreshDecision)


def test_a_refused_commit_after_the_cli_installed_is_an_unknown_outcome_naming_the_cli(tmp_path, monkeypatch):
    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    binary = str(tmp_path / "bin/brain")
    distribution = str(tmp_path / "lib/brain-cli/new")
    _fake_upgrader(monkeypatch, lambda kwargs: {
        "status": "error", "reason": "branch_changed", "rollback_verified": False,
        "message": "Vault branch guard refused the protected mutation (branch_changed).",
        "cutover_commit": {"status": "committed", "cli_binary": binary, "distribution_root": distribution},
        "recovery_paths": [str(tmp_path / "journal"), binary, distribution],
    })

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest())

    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN and result.effects == "unknown"
    assert {binary, distribution} <= set(result.error.details.recovery_paths)



def test_a_brain_upgraded_after_a_refresh_of_its_own_carries_no_cli_part(tmp_path, monkeypatch):
    """The per-Brain transaction a multi-Brain upgrade runs once its single CLI refresh has committed."""
    from _distribution import CliState, InstalledCli, unchecked_report

    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    commits = []
    _fake_upgrader(monkeypatch, lambda kwargs: {
        "status": "ok", "old_version": "0.76.0", "new_version": CORE_VERSION, "files_modified": ["VERSION"],
        "cutover_commit": commits.append(kwargs["commit_callback"]({})) or commits[-1]})
    report = unchecked_report(REPO_ROOT, InstalledCli(CliState.HEALTHY, "6.3.2", CORE_VERSION, "0.76.0"))
    context = _invocation(tmp_path, vault=vault)._context

    result = lifecycle._upgrade_selected_brain(
        context, BrainUpgradeRequest(), vault=vault, core=REPO_ROOT / "src" / "brain-core", cli=None, preflight=report)

    assert result.status == "ok", result
    assert commits == [{"status": "preserved", "message": "The shared Brain CLI was preserved."}]
    assert result.result.preflight is report
    assert all(step.name != "shared_cli" for step in result.result.post_commit_reconciliation)
    assert [effect.subject for effect in result.committed_effects] == [f"upgrade:{vault}"]


def test_a_refresh_beside_another_installed_cli_is_refused_but_a_skip_is_not(tmp_path, monkeypatch):
    from _bootstrap import machine_cli

    vault = _vault(tmp_path, "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _transaction_recorder(monkeypatch)
    invocation = _invocation(tmp_path, vault=vault)
    other = tmp_path / "system/bin/brain"
    monkeypatch.setattr(machine_cli, "cli_installations", lambda: (invocation._context.cli_binary, other))

    refused = invocation.invoke(BrainUpgradeRequest())

    assert refused.status == "error" and refused.effects == "none", refused
    assert "multiple global Brain CLI installations exist" in refused.error.message
    assert str(other) in refused.error.message and "skip_cli" in refused.error.message
    assert calls == []

    skipped = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(skip_cli=True))

    assert skipped.status == "ok", skipped
    assert calls == []


def test_a_skipped_cli_behind_a_current_core_is_reported_with_the_one_fix(tmp_path, monkeypatch):
    import shlex

    vault = _vault(tmp_path, CORE_VERSION)
    _registry_rows(monkeypatch, tmp_path, ("selected", vault))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    _fake_upgrader(monkeypatch, lambda _kwargs: {"status": "skipped", "old_version": CORE_VERSION,
                                                 "new_version": CORE_VERSION, "message": "Already current."})

    result = _invocation(tmp_path, vault=vault).invoke(BrainUpgradeRequest(skip_cli=True, source_root=REPO_ROOT))

    assert result.status == "ok", result
    (warning,) = result.warnings
    assert "skip_cli" not in warning.message, "rerunning without skip_cli would only reach the same current Core"
    argv = shlex.split(warning.message.rsplit("together with: ", 1)[1])
    assert json.loads(argv[argv.index("--request-json") + 1]) == {"force": True, "source_root": str(REPO_ROOT)}



def _previewed(phase):
    def factory(kwargs):
        return {"status": "ok", "old_version": "0.54.41", "new_version": CORE_VERSION,
                "files_added": [], "files_modified": ["scripts/upgrade.py"], "files_removed": [],
                "workspace_upgrade": phase}
    return factory


_REFUSED = {"path": "/blocked-folder", "guidance": "hub_missing: create the workspace hub", "reason": "hub_missing",
            "command": "brain workspace create --brain selected --request-json '{\"key\":\"shared\"}'"}


def _parsed(argv):
    """A follow-up command as the CLI reads it: the rendered text splits back to it and the real parser accepts it."""
    from _bootstrap.recovery_commands import join_argv
    from _local_cli.main import _parse_common

    assert shlex.split(join_argv(list(argv))) == list(argv)
    assert argv[0] == "brain"
    common, words = _parse_common(list(argv[1:]))
    if common.request_json is not None:
        json.loads(common.request_json)
    return common, words


def test_dry_run_reports_previewed_folder_refusals_as_the_plan_with_each_folders_fix(tmp_path, monkeypatch):
    """The real run commits Core and returns partial with this follow-up, so the preview returns its plan."""
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    phase = {"outcome": "partial", "message": "Workspace metadata needs follow-up.",
             "refused": [_REFUSED], "refused_count": 1, "coverage": []}
    _fake_upgrader(monkeypatch, _previewed(phase))
    receipts = _Receipts()

    result = _invocation(tmp_path, vault=vault, dry_run=True, receipts=receipts).invoke(BrainUpgradeRequest())

    assert result.status == "ok", result
    assert result.result.status is LifecycleStatus.PLANNED and result.committed_effects == ()
    assert receipts.values[-1].state is ReceiptState.NONE
    (warning,) = [item for item in result.warnings if "Upgrade preview" in item.message]
    assert "/blocked-folder: hub_missing: create the workspace hub" in warning.message
    assert "Nothing was changed" in warning.message
    assert "already current" not in warning.message and "reconciliation" not in warning.message
    followups = {item.id: item for item in result.result.followups}
    folder, rerun = followups["workspace_folder:1"], followups["rerun_upgrade_preview"]
    assert folder.message == "/blocked-folder: hub_missing: create the workspace hub"
    assert _parsed(folder.command)[1] == ["workspace", "create"]
    common, words = _parsed(rerun.command)
    assert (words, common.dry_run, common.vault) == (["upgrade"], True, str(vault))
    assert json.loads(common.request_json) == {"source_root": str(REPO_ROOT)}
    (step,) = [item for item in result.result.post_commit_reconciliation if item.name == "workspace_upgrade"]
    assert step.status is LifecycleStatus.PLANNED


def test_dry_run_reports_a_previewed_phase_without_folder_rows_by_its_own_message(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    _register(monkeypatch, tmp_path, vault)
    _fake_upgrader(monkeypatch, _previewed({"outcome": "error", "message": "Child admission failed"}))

    result = _invocation(tmp_path, vault=vault, dry_run=True).invoke(BrainUpgradeRequest())

    assert (result.status, result.committed_effects) == ("ok", ())
    phase = {item.id: item for item in result.result.followups}["previewed_phase:workspace_upgrade"]
    assert phase.message == "Child admission failed"
    assert _parsed(phase.command)[0].dry_run
    assert any("workspace_upgrade: Child admission failed" in item.message for item in result.warnings)
