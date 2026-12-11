"""Typed machine-global Brain install, uninstall and upgrade owners."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import json
import os
from pathlib import Path
import re
import shutil
from typing import TYPE_CHECKING, ClassVar

from _bootstrap import branch_guard

from .context import LauncherContext

if TYPE_CHECKING:
    from _distribution import CliRefreshPlan, CliRefreshRequest, RefreshDecision
from .approvals import ApprovalClient, ApprovalScope, ApprovalSurface
from .cutover import CutoverBrain, CutoverPreflight
from .contracts import (
    CapabilityUnavailableDetails,
    CommandError,
    CommandWarning,
    CommittedEffect,
    Error,
    ErrorCode,
    InstructionNextAction,
    Ok,
    OutcomeReference,
    OutcomeUnknownDetails,
    Partial,
    RecoveryRequiredDetails,
    RequestErrorDetails,
    WarningCode,
    no_effect_error,
)


_BRAIN_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class LifecycleStatus(str, Enum):
    NOOP = "noop"
    PLANNED = "planned"
    CHANGED = "changed"


class InstallMode(str, Enum):
    FRESH = "fresh"
    EXISTING_VAULT = "existing_vault"


class InstallMcpScope(str, Enum):
    PROJECT = "project"
    USER = "user"
    SKIP = "skip"


class InstallClient(str, Enum):
    CLAUDE = "claude"
    CODEX = "codex"
    GROK = "grok"
    ALL = "all"


class UpgradePolicy(str, Enum):
    AUTO = "auto"
    ENABLE = "enable"
    DISABLE = "disable"


class BrainUpgradeScope(str, Enum):
    """Which Brains an upgrade acts on."""

    SELECTED = "selected"  # the selected Brain
    ALL = "all"            # every registered local Brain below the target Core


@dataclass(frozen=True, slots=True)
class LifecycleStep:
    name: str
    status: LifecycleStatus
    message: str

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.message.strip():
            raise ValueError("lifecycle steps require a name and message")
        if not isinstance(self.status, LifecycleStatus):
            raise ValueError("lifecycle step status must be closed and typed")


@dataclass(frozen=True, slots=True)
class BrainInstallPayload:
    status: LifecycleStatus
    vault_root: str
    brain_id: str
    brain_core_version: str
    mode: InstallMode
    steps: tuple[LifecycleStep, ...]

    def __post_init__(self) -> None:
        _absolute_result_path(self.vault_root, "install vault_root")
        _brain_id(self.brain_id)
        if not self.brain_core_version.strip():
            raise ValueError("install result requires a Brain Core version")
        if not isinstance(self.mode, InstallMode):
            raise ValueError("install mode must be closed and typed")
        _steps(self.steps)


@dataclass(frozen=True, slots=True)
class BrainUninstallPayload:
    status: LifecycleStatus
    vault_root: str
    removed_paths: tuple[str, ...]
    removed_brain_ids: tuple[str, ...]
    steps: tuple[LifecycleStep, ...]

    def __post_init__(self) -> None:
        _absolute_result_path(self.vault_root, "uninstall vault_root")
        if any(not Path(path).is_absolute() for path in self.removed_paths):
            raise ValueError("uninstall removed paths must be absolute")
        if self.removed_paths != tuple(sorted(set(self.removed_paths))):
            raise ValueError("uninstall removed paths must be ordered and unique")
        for brain_id in self.removed_brain_ids:
            _brain_id(brain_id)
        if self.removed_brain_ids != tuple(sorted(set(self.removed_brain_ids))):
            raise ValueError("uninstall Brain IDs must be ordered and unique")
        _steps(self.steps)


@dataclass(frozen=True, slots=True)
class UpgradeFollowup:
    id: str
    reason: str
    message: str
    command: tuple[str, ...]

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value.strip() for value in (
            self.id, self.reason, self.message, *self.command,
        )) or not self.command:
            raise ValueError("upgrade follow-ups require identity, guidance and command")


@dataclass(frozen=True, slots=True)
class BrainUpgradePayload:
    """An upgrade's result.

    For the selected Brain, the fields describe that Brain. An upgrade of
    every registered Brain below the target has a null ``vault_root`` and no
    Brain-level counts or migrations: its ``preflight`` and CLI fingerprint
    describe the run's one CLI refresh, ``post_commit_reconciliation`` holds
    the ``shared_cli`` step and then one ``brain_upgrade:ID`` step per Brain,
    followed by that Brain's own steps as ``ID:step``, and ``followups`` holds
    each Brain's follow-ups as ``ID:followup`` and, for a Brain that did not
    upgrade, ``reconcile_upgrade:ID`` or ``retry_upgrade:ID``.
    """

    status: LifecycleStatus
    vault_root: str | None
    old_version: str | None
    new_version: str
    files_added: int
    files_modified: int
    files_removed: int
    migrations: tuple[str, ...]
    preflight: CutoverPreflight
    cli_distribution_fingerprint: str | None
    post_commit_reconciliation: tuple[LifecycleStep, ...]
    followups: tuple[UpgradeFollowup, ...] = ()

    def __post_init__(self) -> None:
        if self.vault_root is not None:
            _absolute_result_path(self.vault_root, "upgrade vault_root")
        if self.old_version is not None and not self.old_version.strip():
            raise ValueError("upgrade old_version must be non-empty or null")
        if not self.new_version.strip():
            raise ValueError("upgrade new_version must be non-empty")
        if any(value < 0 for value in (self.files_added, self.files_modified, self.files_removed)):
            raise ValueError("upgrade file counts cannot be negative")
        if any(not item.strip() for item in self.migrations):
            raise ValueError("upgrade migration identifiers must be non-empty")
        if not isinstance(self.preflight, CutoverPreflight):
            raise ValueError("upgrade result requires a checked cutover preflight")
        if (
            self.cli_distribution_fingerprint is not None
            and not self.cli_distribution_fingerprint.startswith("sha256:")
        ):
            raise ValueError("upgrade CLI distribution fingerprint is invalid")
        _steps(self.post_commit_reconciliation)


@dataclass(frozen=True, slots=True)
class BrainInstallRequest:
    COMMAND_ID: ClassVar[str] = "brain.install"
    # 6: explicit release/source selection; shared CLI preservation is the default.
    # 7: the shared CLI is refreshed when it bundles an older Brain Core than the source, through the
    #    whole-registry preflight; a floor-raising refresh takes acknowledge_global_cli_cutover and
    #    excluded_stale_brain_ids, and the result reports the shared_cli step.
    COMMAND_VERSION: ClassVar[int] = 7
    RESULT_TYPE: ClassVar[type] = BrainInstallPayload

    vault_root: Path
    brain_id: str
    mcp_scope: InstallMcpScope = InstallMcpScope.PROJECT
    client: InstallClient | None = field(default=None, metadata={"example": InstallClient.CLAUDE})
    approval_client: ApprovalClient | None = None
    approval_scope: ApprovalScope | None = None
    approval_surfaces: tuple[ApprovalSurface, ...] = ()
    skip_cli: bool = False
    replace_cli: bool = False
    acknowledge_global_cli_cutover: bool = False
    excluded_stale_brain_ids: tuple[str, ...] = ()
    version: str | None = None
    source_root: Path | None = None

    def __post_init__(self) -> None:
        _source_selection(self.version, self.source_root, self.replace_cli)
        _shared_cli_choice(self.skip_cli, self.replace_cli)
        _cutover_consent(self.acknowledge_global_cli_cutover, self.excluded_stale_brain_ids)
        _absolute_request_path(self.vault_root, "vault_root")
        _brain_id(self.brain_id)
        if not isinstance(self.mcp_scope, InstallMcpScope):
            raise ValueError("install MCP scope must be closed and typed")
        if self.client is None and self.mcp_scope is not InstallMcpScope.SKIP:
            raise ValueError("Select an explicit MCP client or all supported clients")
        if self.client is not None and not isinstance(self.client, InstallClient):
            raise ValueError("install client must be closed and typed")
        if self.approval_client is not None or self.approval_scope is not None or self.approval_surfaces:
            from .approvals import _validate
            _validate(self.approval_client, self.approval_scope, self.approval_surfaces)


@dataclass(frozen=True, slots=True)
class BrainUninstallRequest:
    COMMAND_ID: ClassVar[str] = "brain.uninstall"
    # 3: every bootstrap line Brain has written is removed, not only the current one.
    COMMAND_VERSION: ClassVar[int] = 3
    RESULT_TYPE: ClassVar[type] = BrainUninstallPayload


@dataclass(frozen=True, slots=True)
class BrainUpgradeRequest:
    COMMAND_ID: ClassVar[str] = "brain.upgrade"
    # 4: explicit release/source selection and opt-in shared CLI replacement.
    # A registry row that is no longer its own canonical path is stale (exclude it), not an unsafe-path refusal.
    #    VERSION is written last as the commit witness; force re-applies only a matching same-version core
    #    and never replays migrations; a mismatched same-version core re-applies without force; a source
    #    older than the recorded content is a no-effect conflict; version_commit and router_compile
    #    failures are partial with their own next actions.
    # 5: the preflight takes the installed CLI's enforced floor and the source's. Only a rising floor needs
    #    acknowledgement of other below-floor Brains and exclusion of stale or unreadable rows; otherwise those
    #    rows are warnings. The preflight reports both floors, floor_raised and registry_warnings, and CLI 2
    #    cutover surfaces only when the installed CLI predates 2.0.0. A kept CLI that is behind is a warning.
    # 6: without replace_cli the shared CLI is refreshed when it bundles an older Brain Core than the source,
    #    through the whole-registry preflight, and installed inside the Core transaction (a failed install rolls
    #    the Core back). skip_cli opts out and reports the CLI it leaves. An absent CLI is not installed. The
    #    post_commit_reconciliation shared_cli step reports the decision for every outcome.
    #    scope all upgrades every registered local Brain below the source: one CLI refresh committed on its own,
    #    then one transaction per Brain; the result has a null vault_root and reports each Brain as a step.
    COMMAND_VERSION: ClassVar[int] = 6
    RESULT_TYPE: ClassVar[type] = BrainUpgradePayload

    force: bool = False
    definition_sync: UpgradePolicy = UpgradePolicy.AUTO
    dependency_sync: UpgradePolicy = UpgradePolicy.AUTO
    acknowledge_global_cli_cutover: bool = False
    excluded_stale_brain_ids: tuple[str, ...] = ()
    skip_cli: bool = False
    replace_cli: bool = False
    version: str | None = None
    source_root: Path | None = None
    scope: BrainUpgradeScope = BrainUpgradeScope.SELECTED

    def __post_init__(self) -> None:
        _source_selection(self.version, self.source_root, self.replace_cli)
        _shared_cli_choice(self.skip_cli, self.replace_cli)
        if not isinstance(self.scope, BrainUpgradeScope):
            raise ValueError("upgrade scope must be selected or all")
        if not isinstance(self.force, bool):
            raise ValueError("upgrade force must be boolean")
        if not isinstance(self.definition_sync, UpgradePolicy):
            raise ValueError("definition sync policy must be closed and typed")
        if not isinstance(self.dependency_sync, UpgradePolicy):
            raise ValueError("dependency sync policy must be closed and typed")
        _cutover_consent(self.acknowledge_global_cli_cutover, self.excluded_stale_brain_ids)


class BrainRunOutcome(str, Enum):
    """How one Brain of an upgrade of every Brain ended."""

    UPGRADED = "upgraded"
    PLANNED = "planned"    # a dry run would upgrade it
    CURRENT = "current"    # its Core was already at the source when its turn came
    PARTIAL = "partial"    # known effects with follow-up: committed with reconciliation left, or rolled back with residue
    FAILED = "failed"      # rolled back or refused, with no effect
    UNKNOWN = "unknown"    # may have changed the Brain; its own receipt records it


@dataclass(frozen=True, slots=True)
class BrainRunRecord:
    """One Brain's typed outcome in an upgrade of every Brain.

    ``recovery_only`` marks a Brain left below the full-support floor the
    shared CLI enforces.
    """

    brain_id: str
    outcome: BrainRunOutcome
    recovery_only: bool = False


@dataclass(frozen=True, slots=True)
class BrainUpgradeProgress(RequestErrorDetails):
    """Every Brain's outcome, on the known partial or no-effect result of an upgrade of every Brain."""

    progress: BrainUpgradePayload
    recovery_paths: tuple[str, ...] = ()
    brains: tuple[BrainRunRecord, ...] = ()


def _shared_cli_choice(skip_cli, replace_cli):
    if not isinstance(skip_cli, bool) or (skip_cli and replace_cli):
        raise ValueError("skip_cli must be boolean and cannot be combined with replace_cli")


def _cutover_consent(acknowledge_global_cli_cutover, excluded_stale_brain_ids):
    if not isinstance(acknowledge_global_cli_cutover, bool):
        raise ValueError("global CLI cutover acknowledgement must be boolean")
    if excluded_stale_brain_ids != tuple(sorted(set(excluded_stale_brain_ids))):
        raise ValueError("stale Brain exclusions must be sorted and unique")
    for brain_id in excluded_stale_brain_ids:
        _brain_id(brain_id)


def _source_selection(version, source_root, replace_cli):
    if not isinstance(replace_cli, bool):
        raise ValueError("replace_cli must be boolean")
    if version is not None and (not isinstance(version, str) or not re.fullmatch(r"latest|(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version)):
        raise ValueError("version must be latest or a Core version X.Y.Z")
    if source_root is not None:
        _absolute_request_path(source_root, "source_root")
        if version is not None:
            raise ValueError("select version or source_root, not both")


def _absolute_request_path(value: object, field: str) -> None:
    if not isinstance(value, Path) or not value.is_absolute():
        raise ValueError(f"{field} must be an absolute Path")


def _absolute_result_path(value: object, field: str) -> None:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f"{field} must be absolute")


def _brain_id(value: object) -> None:
    if not isinstance(value, str) or not _BRAIN_ID.fullmatch(value):
        raise ValueError("brain_id must be a canonical lower-case slug")


def _steps(value: object) -> None:
    if not isinstance(value, tuple) or any(not isinstance(step, LifecycleStep) for step in value):
        raise ValueError("lifecycle result steps must be typed")


def _source(context: LauncherContext, request=None) -> tuple[Path, Path] | None:
    root = getattr(request, "source_root", None) or context.distribution_root
    if root is None:
        return None
    core = root / "src" / "brain-core"
    template = root / "template-vault"
    if not (core / "VERSION").is_file() or not template.is_dir():
        return None
    return root, core


def _source_version(core: Path) -> str:
    version = (core / "VERSION").read_text(encoding="utf-8").strip()
    if not version:
        raise ValueError("launcher distribution has an empty Brain Core version")
    return version


def _install_mode(vault: Path) -> InstallMode:
    return InstallMode.EXISTING_VAULT if vault.is_dir() and any(vault.iterdir()) else InstallMode.FRESH


def _raw_steps(raw_steps: list[dict]) -> tuple[LifecycleStep, ...]:
    status_map = {
        "noop": LifecycleStatus.NOOP,
        "planned": LifecycleStatus.PLANNED,
        "changed": LifecycleStatus.CHANGED,
    }
    return tuple(
        LifecycleStep(step["name"], status_map.get(step["status"], LifecycleStatus.NOOP), step["message"])
        for step in raw_steps
        if step.get("status") != "error"
    )


def _install_effects(request: BrainInstallRequest, raw_steps: list[dict]) -> tuple[CommittedEffect, ...]:
    effects = []
    for step in raw_steps:
        if "committed_effects" in step:
            effects.extend(CommittedEffect(request.COMMAND_ID, effect["subject"]) for effect in step["committed_effects"])
            continue
        if step.get("status") != "changed":
            continue
        subject = step.get("venv_dir") or step.get("path") or request.vault_root
        effects.append(CommittedEffect(request.COMMAND_ID, f"{step['name']}:{subject}"))
    return tuple(effects)


def _install_preview(context: LauncherContext, request: BrainInstallRequest, source_root: Path, core: Path):
    from install import _destination_error
    import vault_registry

    vault = request.vault_root
    error = _destination_error(vault, source_root)
    if error is not None:
        return no_effect_error(type(request), ErrorCode.INVALID_REQUEST, error, "vault_root")
    if (vault / ".brain-core").exists():
        return no_effect_error(
            type(request),
            ErrorCode.CONFLICT,
            "Brain is already installed at this path; use brain.upgrade.",
            "vault_root",
        )
    try:
        registration = vault_registry.preview_register_action(
            vault,
            brain_id=request.brain_id,
            installing=True,
        )
    except (
        vault_registry.RegistryReadError,
        vault_registry.RegistryConflictError,
        ValueError,
    ) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
    steps = [
        LifecycleStep(
            "vault_scaffold",
            LifecycleStatus.PLANNED,
            "Would install the Brain vault scaffold.",
        ),
        LifecycleStep(
            "machine_resolution_runtime",
            LifecycleStatus.PLANNED,
            "Would install the machine resolution runtime.",
        ),
        LifecycleStep(
            "vault_registry",
            LifecycleStatus.PLANNED if registration.changed else LifecycleStatus.NOOP,
            (
                f"Would register local Brain '{registration.brain_id}'."
                if registration.changed
                else "Brain registry entry already matches."
            ),
        ),
        LifecycleStep(
            "git_ignore",
            LifecycleStatus.PLANNED,
            "Would converge Brain-managed ignore rules.",
        ),
    ]
    # The runtime is provisioned whatever the MCP scope; skip skips MCP registration only.
    steps.append(LifecycleStep("managed_runtime", LifecycleStatus.PLANNED, "Would provision the managed runtime."))
    if request.mcp_scope is not InstallMcpScope.SKIP:
        steps.append(LifecycleStep("mcp_transport", LifecycleStatus.PLANNED, "Would configure the requested MCP clients."))
    else:
        # The same step execute reports, so a preview and the install list the same steps.
        steps.append(LifecycleStep("mcp_transport", LifecycleStatus.NOOP, "MCP registration skipped."))
    return Ok(
        request.COMMAND_ID,
        request.COMMAND_VERSION,
        BrainInstallPayload(
            LifecycleStatus.PLANNED,
            str(vault),
            request.brain_id,
            _source_version(core),
            _install_mode(vault),
            tuple(steps),
        ),
    )


def execute_install(context: LauncherContext, request: BrainInstallRequest):
    with branch_guard.operation(request.vault_root):
        return _execute_install(context, request)


def _execute_install(context: LauncherContext, request: BrainInstallRequest):
    source = _source(context, request)
    if source is None:
        return _distribution_unavailable(type(request))
    source_root, core = source
    try:
        preview = _install_preview(context, request, source_root, core)
    except (OSError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
    if preview.status != "ok":
        return preview
    from _distribution import CliPolicy, prepare_cli_refresh

    try:
        cli_plan = prepare_cli_refresh(
            source_root, context.cli_binary,
            policy=CliPolicy.from_flags(skip=request.skip_cli, replace=request.replace_cli),
            acknowledge_global_cli_cutover=request.acknowledge_global_cli_cutover,
            excluded_stale_brain_ids=request.excluded_stale_brain_ids,
        )
    except (OSError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
    cli_warnings = tuple(CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, warning) for warning in cli_plan.warnings)
    if context.dry_run:
        return replace(
            preview,
            result=replace(preview.result, steps=(_shared_cli_step(cli_plan, planned=True), *preview.result.steps)),
            warnings=preview.warnings + cli_warnings,
        )
    from install import install_vault_action

    applied = _apply_shared_cli(context, request, cli_plan)
    if not isinstance(applied, tuple):
        return replace(applied, warnings=applied.warnings + cli_warnings)
    cli_effects, cli_recovery_paths, _installed = applied

    mode = _install_mode(request.vault_root)
    result = install_vault_action(
        request.vault_root,
        source_root=source_root,
        launcher=context.launcher_python,
        mcp_scope=request.mcp_scope.value,
        client=request.client.value if request.client is not None else None,
        brain_id=request.brain_id,
    )
    raw_steps = list(result.get("steps", []))
    effects = cli_effects + _install_effects(request, raw_steps)
    if cli_recovery_paths:
        message = "Installation committed; shared CLI backup cleanup requires recovery: " + ", ".join(cli_recovery_paths)
        return Partial(request.COMMAND_ID, request.COMMAND_VERSION,
                       CommandError(ErrorCode.CONFLICT, message, RecoveryRequiredDetails(cli_recovery_paths, message)), effects,
                       cli_warnings)
    errors = [step for step in raw_steps if step.get("status") == "error"]
    # Core's notes carry the remedy (runtime repair, MCP later); every route reaches the person with them.
    notes = tuple(note for note in result.get("notes", []) if isinstance(note, str) and note)
    if errors:
        message = " ".join((errors[-1].get("message") or "Brain installation did not complete.", *notes))
        error = CommandError(ErrorCode.CONFLICT, message, RequestErrorDetails(None, message))
        if effects:
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION, error, effects, cli_warnings)
        return Error(request.COMMAND_ID, request.COMMAND_VERSION, error, warnings=cli_warnings)
    status = LifecycleStatus.CHANGED if effects else LifecycleStatus.NOOP
    return Ok(
        request.COMMAND_ID,
        request.COMMAND_VERSION,
        BrainInstallPayload(
            status,
            str(request.vault_root),
            request.brain_id,
            _source_version(core),
            mode,
            (_shared_cli_step(cli_plan, planned=False), *_raw_steps(raw_steps)),
        ),
        effects,
        cli_warnings + tuple(CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, note) for note in notes),
    )


def _apply_shared_cli(context: LauncherContext, request: BrainInstallRequest | BrainUpgradeRequest,
                      plan: CliRefreshPlan):
    """Apply the planned refresh as a step of its own.

    Returns its effects, its cleanup recovery paths and the installed
    distribution (None when the plan keeps the CLI), or the error that ends
    the run.
    """
    from _distribution import DistributionInstallError, apply_cli_refresh

    try:
        installed = apply_cli_refresh(plan)
    except DistributionInstallError as exc:
        paths = tuple(str(path) for path in exc.recovery_paths)
        if exc.rollback_verified and not paths:
            return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
        reference = OutcomeReference(context.invocation_id)
        return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                     CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN, str(exc), OutcomeUnknownDetails(reference, paths)),
                     effects="unknown", outcome_reference=reference)
    except (OSError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
    if installed is None:
        return (), (), None
    effects = (
        CommittedEffect(request.COMMAND_ID, f"file:{context.cli_binary}"),
        CommittedEffect(request.COMMAND_ID, f"directory:{installed.distribution_root}"),
    )
    return effects, tuple(str(path) for path in installed.cleanup_recovery_paths), installed


def _shared_cli_actions() -> dict[RefreshDecision, str]:
    """How a result names each shared-CLI decision: an action for a change, a sentence for a kept CLI."""
    from _distribution import RefreshDecision

    return {
        RefreshDecision.INSTALL: "install the shared Brain CLI",
        RefreshDecision.REPAIR: "repair the damaged shared Brain CLI",
        RefreshDecision.REFRESH: "refresh the shared Brain CLI, which bundles an older Brain Core",
        RefreshDecision.REPLACE: "replace the shared Brain CLI from the selected source",
        RefreshDecision.CURRENT: "The shared Brain CLI is current and was preserved.",
        RefreshDecision.SKIPPED: "Shared Brain CLI refresh skipped (skip_cli).",
        RefreshDecision.NOT_INSTALLED: "No shared Brain CLI is installed; an upgrade installs one only with replace_cli.",
    }


def _shared_cli_step(plan: CliRefreshPlan, *, planned: bool) -> LifecycleStep:
    """The shared CLI's part of an install or upgrade, reported the same way by a preview and a run."""
    phrase = _shared_cli_actions()[plan.decision]
    if not plan.changes_cli:
        return LifecycleStep("shared_cli", LifecycleStatus.NOOP, phrase)
    if planned:
        return LifecycleStep("shared_cli", LifecycleStatus.PLANNED, f"Would {phrase}.")
    return LifecycleStep("shared_cli", LifecycleStatus.CHANGED, f"Did {phrase}.")


def _system_paths(vault: Path) -> tuple[Path, ...]:
    return tuple(
        path
        for path in (vault / ".brain-core", vault / ".venv", vault / ".brain")
        if path.exists() or path.is_symlink()
    )


def _preflight_uninstall(vault: Path) -> str | None:
    if not (vault / ".brain-core" / "VERSION").is_file():
        return "The selected path is not an installed Brain."
    for path in _system_paths(vault):
        if path.is_symlink():
            return f"Refusing to uninstall symlinked Brain system state: {path}"
        if not path.is_dir():
            return f"Brain system path is not a directory: {path}"
    return None


def _removal_requests():
    from . import mcp

    return (
        mcp.McpConfigureRequest(
            client=mcp.McpClient.ALL,
            scope=mcp.McpScope.PROJECT,
            action=mcp.McpConfigureAction.REMOVE,
        ),
        mcp.McpConfigureRequest(
            client=mcp.McpClient.CLAUDE,
            scope=mcp.McpScope.LOCAL,
            action=mcp.McpConfigureAction.REMOVE,
        ),
    )


def _mcp_cleanup(context: LauncherContext):
    from . import mcp
    from _bootstrap import mcp_inventory, mcp_registration as registration
    from _bootstrap.file_transaction import FilePlan
    from contextlib import nullcontext

    assert context.current_vault is not None
    request = mcp.McpConfigureRequest(client=mcp.McpClient.ALL, action=mcp.McpConfigureAction.REMOVE)
    try:
        with nullcontext() if context.dry_run else registration.registration_lock(context.home_dir):
            plan = FilePlan()
            for client in registration._clients(registration.McpClient.ALL, registration.McpScope.USER):
                path = registration._config_path(client, registration.McpScope.USER, None, context.home_dir)
                current = registration.observed_server(plan, client, path)
                env = (current or {}).get("env", {})
                if env.get("BRAIN_VAULT_ROOT") == str(context.current_vault) or str(context.current_vault / ".brain-core") in env.get("PYTHONPATH", "").split(os.pathsep):
                    raise ValueError(f"User MCP still depends on this Brain: {path}; migrate or explicitly remove it before uninstall")
            targets = mcp_inventory.brain_targets(plan, context.current_vault, context.home_dir)
            mcp_inventory.require_owned_native_slots(plan, context.current_vault, context.home_dir, targets)
            for target in targets:
                registration._remove_plan(target.vault, context.home_dir, target.target, target.scope, target.clients,
                                          plan=plan, preserve_shared_routes=False)
            from _bootstrap.mcp_state import CLAUDE_MD_FILE

            registration._remove_bootstrap(plan, context.current_vault / CLAUDE_MD_FILE)
            return (mcp._apply(request, context, mcp.McpOperation.REMOVE, mcp.McpScope.PROJECT,
                               context.current_vault, mcp._clients(mcp.McpClient.ALL, mcp.McpScope.PROJECT), plan),), plan
    except (OSError, RuntimeError, ValueError) as exc:
        return (no_effect_error(type(request), ErrorCode.CONFLICT, str(exc)),), None


def _map_effects(command_id: str, results) -> list[CommittedEffect]:
    effects: list[CommittedEffect] = []
    for result in results:
        for effect in getattr(result, "committed_effects", ()):
            effects.append(CommittedEffect(command_id, effect.subject))
    return effects


def execute_uninstall(context: LauncherContext, request: BrainUninstallRequest):
    effects = []
    with branch_guard.operation(context.current_vault or context.caller_dir):
        try:
            return _execute_uninstall(context, request, effects)
        except branch_guard.BranchGuardError as exc:
            error = CommandError(ErrorCode.CONFLICT, str(exc), RequestErrorDetails(None, exc.reason),
                                 InstructionNextAction("Inspect the current checkout and recorded effects before retrying uninstall."))
            if effects:
                return Partial(request.COMMAND_ID, request.COMMAND_VERSION, error, tuple(effects))
            return Error(request.COMMAND_ID, request.COMMAND_VERSION, error)


def _execute_uninstall(context: LauncherContext, request: BrainUninstallRequest, effects):
    vault = context.current_vault
    if vault is None:
        return no_effect_error(type(request), ErrorCode.NOT_FOUND, "No current Brain is selected.", "current_vault")
    error = _preflight_uninstall(vault)
    if error is not None:
        return no_effect_error(type(request), ErrorCode.CONFLICT, error)

    from .registry import BrainUnregisterRequest, execute_unregister

    paths = _system_paths(vault)
    if not context.dry_run:
        branch_guard.checkpoint(vault)
    cleanup_results, cleanup_plan = _mcp_cleanup(context)
    effects.extend(_map_effects(request.COMMAND_ID, cleanup_results))
    failed_cleanup = next((result for result in cleanup_results if isinstance(result, (Error, Partial))), None)
    if failed_cleanup is not None:
        if effects:
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION, failed_cleanup.error, tuple(effects))
        return Error(request.COMMAND_ID, request.COMMAND_VERSION, failed_cleanup.error)

    if not context.dry_run:
        branch_guard.checkpoint(vault)
    registry_result = execute_unregister(context, BrainUnregisterRequest(vault),
                                         registration_plan=cleanup_plan if context.dry_run else None)
    effects.extend(_map_effects(request.COMMAND_ID, (registry_result,)))
    if isinstance(registry_result, (Error, Partial)):
        if effects:
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION, registry_result.error, tuple(effects))
        return Error(request.COMMAND_ID, request.COMMAND_VERSION, registry_result.error)

    planned_paths = tuple(sorted(str(path) for path in paths))
    removed_ids = registry_result.result.removed_brain_ids
    if context.dry_run:
        steps = tuple(
            LifecycleStep("system_path", LifecycleStatus.PLANNED, f"Would remove {path}.")
            for path in planned_paths
        )
        return Ok(
            request.COMMAND_ID,
            request.COMMAND_VERSION,
            BrainUninstallPayload(
                LifecycleStatus.PLANNED,
                str(vault),
                planned_paths,
                removed_ids,
                steps,
            ),
        )

    removed: list[str] = []
    for path in paths:
        branch_guard.checkpoint(vault)
        try:
            shutil.rmtree(path)
        except OSError as exc:
            reference = OutcomeReference(context.invocation_id)
            recovery_paths = tuple(sorted({str(path), *removed, *(
                effect.subject.split(":", 1)[1] for effect in effects
                if effect.subject.startswith(("file:", "directory:"))
            )}))
            return Error(
                request.COMMAND_ID, request.COMMAND_VERSION,
                CommandError(
                    ErrorCode.COMMAND_OUTCOME_UNKNOWN,
                    f"Uninstall stopped while deleting {path}: {exc}. "
                    f"Earlier committed steps: {', '.join(effect.subject for effect in effects) or 'none'}. "
                    "The failed directory may be partially deleted.",
                    OutcomeUnknownDetails(reference, recovery_paths),
                    InstructionNextAction("Inspect the recorded recovery paths and restore/recover the Brain before retrying uninstall."),
                ),
                effects="unknown", outcome_reference=reference,
            )
        removed.append(str(path))
        effects.append(CommittedEffect(request.COMMAND_ID, f"directory:{path}"))
    status = LifecycleStatus.CHANGED if effects else LifecycleStatus.NOOP
    steps = tuple(
        LifecycleStep("system_path", LifecycleStatus.CHANGED, f"Removed {path}.")
        for path in sorted(removed)
    )
    return Ok(
        request.COMMAND_ID,
        request.COMMAND_VERSION,
        BrainUninstallPayload(status, str(vault), tuple(sorted(removed)), removed_ids, steps),
        tuple(effects),
    )


def _policy(value: UpgradePolicy) -> bool | None:
    return {
        UpgradePolicy.AUTO: None,
        UpgradePolicy.ENABLE: True,
        UpgradePolicy.DISABLE: False,
    }[value]


def _distribution_unavailable(request_type):
    return Error(
        request_type.COMMAND_ID,
        request_type.COMMAND_VERSION,
        CommandError(
            ErrorCode.CAPABILITY_UNAVAILABLE,
            "The launcher has no complete trusted Brain distribution.",
            CapabilityUnavailableDetails(
                "machine_local", ("launcher_distribution",), True
            ),
        ),
    )


def _migration_ids(result: dict) -> tuple[str, ...]:
    values = []
    for key in (
        "precompile_patch_migrations",
        "precompile_patch_migrations_preview",
        "migrations",
        "migrations_preview",
    ):
        for item in result.get(key, []):
            if isinstance(item, dict):
                value = item.get("id") or item.get("version") or item.get("name")
                target = item.get("target")
            else:
                value = item
                target = None
            if value is not None:
                identifier = str(value)
                if target not in (None, "post_compile"):
                    identifier = f"{identifier}@{target}"
                values.append(identifier)
    return tuple(values)


def _load_upgrade(core: Path):
    import importlib.util

    path = core / "scripts" / "upgrade.py"
    spec = importlib.util.spec_from_file_location("_brain_launcher_upgrade", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load trusted Brain upgrader: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _cli_refresh(context: LauncherContext, request: BrainUpgradeRequest, *, vault: Path | None,
                 source_root: Path) -> CliRefreshRequest:
    """What the upgrade asks of the shared CLI: refreshed when needed, replaced on request, or skipped.

    ``vault`` is the selected Brain, and None when the request's scope is every registered Brain below the source.
    """
    from _distribution import CliPolicy, CliRefreshRequest

    return CliRefreshRequest(
        source_root, context.cli_binary,
        CliPolicy.from_flags(skip=request.skip_cli, replace=request.replace_cli),
        selected_vault=vault,
        acknowledge_global_cli_cutover=request.acknowledge_global_cli_cutover,
        excluded_stale_brain_ids=request.excluded_stale_brain_ids,
        install_missing=False,
        select_below_source=request.scope is BrainUpgradeScope.ALL,
    )


# (step name, upgrader result key, next action when its outcome is an error).
# ``runtime_orphans`` is read-only inspection with its own outcome vocabulary
# and is handled explicitly below.
_RECONCILIATION_TABLE: tuple[tuple[str, str, str | None], ...] = (
    (
        "version_commit",
        "version_commit",
        "Rerun the same upgrade: the core and cutover are applied, and the rerun "
        "writes VERSION and finishes the post-commit stages.",
    ),
    (
        "router_compile",
        "router_compile",
        "Run runtime.refresh-router, then retry only after the router compiles.",
    ),
    ("managed_runtime", "central_runtime", None),
    ("workspace_upgrade", "workspace_upgrade", "Review the workspace upgrade refusal details or last-upgrade.json workspace_upgrade.result; explicitly correct the canonical metadata/root/default_parent as appropriate, then retry the pinned workspace upgrade command and rerun brain upgrade. Core remains committed."),
    ("mcp_registration", "mcp_registration_repair", None),
    ("machine_resolution_runtime", "machine_resolution_runtime", None),
    ("retrieval_assets", "retrieval_asset_repair", None),
    ("runtime_readiness", "runtime_readiness", None),
)
_FAILED_OUTCOMES = frozenset({"error", "partial", "unknown"})
_UPGRADE_WARNING_CODES = {
    "interrupted_previous_upgrade": WarningCode.FOLLOW_UP_REQUIRED,
    "recovered_interrupted_upgrade": WarningCode.FOLLOW_UP_REQUIRED,
    "core_mismatch": WarningCode.FOLLOW_UP_REQUIRED,
    "version_commit_not_durable": WarningCode.DEGRADED_CAPABILITY,
}


def _outcome(result: dict, key: str) -> str | None:
    value = result.get(key)
    return value.get("outcome") if isinstance(value, dict) else None


def _upgrade_warnings(result: dict) -> tuple[CommandWarning, ...]:
    """Carry every upgrader warning to the launcher result, keyed by its own code."""
    warnings = []
    for item in result.get("warnings", ()):
        if not isinstance(item, dict) or not isinstance(item.get("message"), str):
            continue
        code = item.get("code")
        warnings.append(
            CommandWarning(
                _UPGRADE_WARNING_CODES.get(code, WarningCode.DEGRADED_CAPABILITY),
                f"{code}: {item['message']}" if isinstance(code, str) else item["message"],
            )
        )
    return tuple(warnings)


def _reconciliation_steps(result: dict, *, planned: bool = False) -> tuple[LifecycleStep, ...]:
    """The post-commit steps; in a dry run (``planned``) a phase the real run would leave for follow-up is planned."""
    steps = []
    cutover = result.get("cutover_commit")
    if isinstance(cutover, dict) and cutover.get("cleanup_recovery_paths"):
        rendered = ", ".join(cutover["cleanup_recovery_paths"])
        steps.append(
            LifecycleStep(
                "cli_backup_cleanup",
                LifecycleStatus.CHANGED,
                "The Brain/CLI cutover committed, but old CLI backup material "
                f"could not be removed: {rendered}",
            )
        )
    for item in result.get("skill_reconciliation", ()):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        steps.append(
            LifecycleStep(
                f"skill_override:{item['name']}",
                LifecycleStatus.CHANGED,
                f"Collapsed the clean tracked user override for {item['name']} "
                "to the matching upgraded core skill.",
            )
        )
    if isinstance(result.get("sync_error"), str):
        steps.append(
            LifecycleStep(
                "definition_sync",
                LifecycleStatus.CHANGED,
                result["sync_error"],
            )
        )
    for name, key, _next_action in _RECONCILIATION_TABLE:
        value = result.get(key)
        if value is None:
            continue
        outcome = _outcome(result, key)
        if outcome in _FAILED_OUTCOMES:
            status = LifecycleStatus.PLANNED if planned else LifecycleStatus.CHANGED
            message = value.get("message") or f"{name} reconciliation requires recovery."
        else:
            status = LifecycleStatus.CHANGED if outcome in {"updated", "changed", "ok"} else LifecycleStatus.NOOP
            message = (
                value.get("message")
                if isinstance(value, dict) and isinstance(value.get("message"), str)
                else f"{name} reconciliation completed."
            )
        steps.append(LifecycleStep(name, status, message))
    orphan_state = result.get("runtime_orphans")
    if isinstance(orphan_state, dict):
        outcome = orphan_state.get("outcome")
        status = (
            LifecycleStatus.PLANNED
            if outcome == "follow_up"
            else LifecycleStatus.NOOP
            if outcome == "ok"
            else LifecycleStatus.CHANGED
        )
        steps.append(
            LifecycleStep(
                "runtime_orphans",
                status,
                orphan_state.get("message")
                or "Shared-runtime tidiness inspection requires recovery.",
            )
        )
    return tuple(steps)


def _reconciliation_failed(result: dict) -> bool:
    cutover = result.get("cutover_commit")
    return (
        isinstance(cutover, dict)
        and bool(cutover.get("cleanup_recovery_paths"))
    ) or isinstance(result.get("sync_error"), str) or any(
        _outcome(result, key) in _FAILED_OUTCOMES
        for _name, key, _next_action in _RECONCILIATION_TABLE
    ) or _outcome(result, "runtime_orphans") in _FAILED_OUTCOMES or _outcome(result, "workspace_upgrade") == "deferred"


_PREVIEW_FOLLOWUP_REASON = "previewed_follow_up"


def _previewed_phases(result: dict) -> list[tuple[str, str]]:
    """Each previewed phase the real run would leave for follow-up, by step name, with that phase's own message."""
    failed = [(name, result.get(key)) for name, key, _next_action in _RECONCILIATION_TABLE
              if _outcome(result, key) in _FAILED_OUTCOMES]
    if _outcome(result, "runtime_orphans") in _FAILED_OUTCOMES:
        failed.append(("runtime_orphans", result.get("runtime_orphans")))
    if _outcome(result, "workspace_upgrade") == "deferred":
        failed.append(("workspace_upgrade", result.get("workspace_upgrade")))
    return [(name, value["message"] if isinstance(value, dict) and isinstance(value.get("message"), str)
             and value["message"].strip() else f"{name} would not complete; inspect its previewed outcome.")
            for name, value in failed]


def _previewed_follow_ups(result: dict, rerun: tuple[str, ...]) -> tuple[tuple[UpgradeFollowup, ...], str]:
    """What a dry run's previewed phases would leave: follow-ups with each cause's own fix, and their summary.

    A refused folder names its own command; every other cause, and the
    preview's own rerun, name ``rerun``, the same upgrade's dry run.
    """
    import shlex

    from .workspace import refused_summary

    phase = result.get("workspace_upgrade") if isinstance(result.get("workspace_upgrade"), dict) else {}
    refused = [row for row in phase.get("refused", ()) if isinstance(row, dict)]
    followups = []
    for index, row in enumerate(refused, start=1):
        command = tuple(shlex.split(row["command"])) if isinstance(row.get("command"), str) else rerun
        followups.append(UpgradeFollowup(f"workspace_folder:{index}", _PREVIEW_FOLLOWUP_REASON,
                                         f"{row['path']}: {row['guidance']}", command))
    if refused or phase.get("coverage"):
        summary = ("the workspace phase would leave registered folders for follow-up: "
                   + refused_summary(refused, phase.get("coverage", ()),
                                     total=phase.get("refused_count", len(refused))))
        if phase.get("coverage"):
            followups.append(UpgradeFollowup("workspace_coverage", _PREVIEW_FOLLOWUP_REASON,
                                             refused_summary((), phase["coverage"]), rerun))
    else:
        phases = _previewed_phases(result)
        summary = "; ".join(f"{name}: {message}" for name, message in phases)
        followups.extend(UpgradeFollowup(f"previewed_phase:{name}", _PREVIEW_FOLLOWUP_REASON, message, rerun)
                         for name, message in phases)
    followups.append(UpgradeFollowup("rerun_upgrade_preview", _PREVIEW_FOLLOWUP_REASON,
                                     "After resolving the previewed causes, preview the upgrade again.", rerun))
    return tuple(followups), summary


def _previewed_plan(request, payload: "BrainUpgradePayload", result: dict, warnings, rerun) -> Ok:
    """A dry run whose previewed phases would leave follow-up: the plan, with each cause and its fix.

    The real run commits Core and returns a partial result carrying the same
    follow-up, so the preview returns its plan rather than an error: nothing
    was changed and its outcome is known.
    """
    followups, summary = _previewed_follow_ups(result, rerun)
    message = f"Upgrade preview: the upgrade would commit, then leave follow-up — {summary}. Nothing was changed."
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION,
              replace(payload, followups=payload.followups + followups), (),
              tuple(warnings) + (CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, message),))


def _reconciliation_next_action(result: dict) -> InstructionNextAction | None:
    for _name, key, instruction in _RECONCILIATION_TABLE:
        if instruction is not None and (
            _outcome(result, key) == "error"
            or key == "workspace_upgrade" and _outcome(result, key) in _FAILED_OUTCOMES
        ):
            return InstructionNextAction(instruction)
    return None


def _recovery_effects(result: dict, request) -> tuple[CommittedEffect, ...]:
    """The restore or discard of a leftover rollback journal is an effect of its own, whatever the run then did."""
    recovery = result.get("recovery")
    if not isinstance(recovery, dict) or not isinstance(recovery.get("journal"), str):
        return ()
    return (CommittedEffect(request.COMMAND_ID, f"upgrade-recovery:{recovery['journal']}"),)


def _reconciliation_recovery_paths(result: dict) -> tuple[str, ...]:
    direct_paths = result.get("recovery_paths")
    raw_paths = list(direct_paths) if isinstance(direct_paths, (list, tuple)) else []
    cutover = result.get("cutover_commit")
    if isinstance(cutover, dict):
        for key in ("cleanup_recovery_paths", "recovery_paths"):
            values = cutover.get(key)
            if isinstance(values, (list, tuple)):
                raw_paths.extend(values)
    return tuple(
        sorted(
            {
                path
                for path in raw_paths
                if isinstance(path, str) and Path(path).is_absolute()
            }
        )
    )


def _source_reselection(source_root: Path) -> dict:
    """The request fields that select this run's source again: an acquired release by version, else its path."""
    from _acquisition import acquired_version

    version = acquired_version(source_root)
    return {"version": version} if version is not None else {"source_root": str(source_root)}


def _kept_cli(cli: CliRefreshRequest, selector: dict | None, *, dry_run: bool):
    """For a run whose Core is already current: decide without a preflight and report what is left.

    No transaction runs, so a needed refresh is not installed; the warning
    names the run that installs it with Core, from the same source, for the
    Brain ``selector`` names (``vault`` or ``brain``), or no run when there is
    no Brain to name. Returns the report, the shared_cli step and the warnings.
    """
    from _bootstrap.recovery_commands import refresh_with_core_command
    from _distribution import CliState, InstalledCli, kept_cli, unchecked_report

    left, unreadable = kept_cli(cli)
    if left is None:
        report = unchecked_report(cli.source_root, InstalledCli(CliState.UNREADABLE, reason=unreadable))
        return (report, LifecycleStep("shared_cli", LifecycleStatus.NOOP,
                                      "Brain Core is already current; the shared Brain CLI could not be checked."),
                _follow_ups((f"The shared Brain CLI could not be checked: {unreadable}",)))
    if not left.changes_cli:
        return left.report(), _shared_cli_step(left, planned=dry_run), _follow_ups(left.warnings)
    outcome = "would not be" if dry_run else "was not"
    fix = ("Install a Brain to refresh it." if selector is None else "Re-apply Core and refresh the CLI together with: "
           + refresh_with_core_command(selector, _source_reselection(cli.source_root)))
    return (left.report(),
            LifecycleStep("shared_cli", LifecycleStatus.NOOP,
                          f"Brain Core is already current, so the shared Brain CLI {outcome} refreshed."),
            _follow_ups((f"The shared Brain CLI at {left.cli_binary} needs a refresh ({left.decision.value}), but "
                         f"Brain Core is already current, so no upgrade transaction installs it. {fix}",)))


def _follow_ups(messages) -> tuple[CommandWarning, ...]:
    return tuple(CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, message) for message in messages)


def execute_upgrade(context: LauncherContext, request: BrainUpgradeRequest):
    source = _source(context, request)
    if source is None:
        return _distribution_unavailable(type(request))
    if request.scope is BrainUpgradeScope.ALL:
        source_root, core = source
        return _upgrade_all(context, request, source_root=source_root, core=core)
    vault = context.current_vault
    if vault is None:
        return no_effect_error(type(request), ErrorCode.NOT_FOUND, "No installed current Brain is selected.",
                               "current_vault")
    source_root, core = source
    return _upgrade_selected_brain(context, request, vault=vault, core=core,
                                   cli=_cli_refresh(context, request, vault=vault, source_root=source_root))


def _upgrade_selected_brain(context: LauncherContext, request: BrainUpgradeRequest, *, vault: Path, core: Path,
                            cli: CliRefreshRequest | None, preflight: CutoverPreflight | None = None,
                            selector: dict | None = None):
    """One Brain's checked upgrade transaction, under that Brain's branch guard.

    With ``cli``, the shared CLI's refresh rides this transaction: it is
    decided and preflighted through the upgrader's preparation hook, only for a
    run that applies, and installed by the commit step, so a failed install
    rolls the Core back. A run whose Core is already current only decides, and
    reports a refresh it could not install. Without ``cli`` (the refresh was
    committed on its own beforehand), ``preflight`` is this Brain's report. A
    caller upgrading several Brains gives each its own invocation ID in
    ``context``.
    """
    if (cli is None) == (preflight is None):
        raise ValueError("an upgrade either carries the CLI refresh or this Brain's preflight report")
    if not (vault / ".brain-core" / "VERSION").is_file():
        return no_effect_error(type(request), ErrorCode.NOT_FOUND, "No installed current Brain is selected.",
                               "current_vault")
    context = replace(context, current_vault=vault)
    with branch_guard.operation(vault):
        return _upgrade_transaction(context, request, vault, core, cli, preflight, selector)


def _upgrade_transaction(context: LauncherContext, request: BrainUpgradeRequest, vault: Path, core: Path,
                         cli: CliRefreshRequest | None, preflight: CutoverPreflight | None,
                         selector: dict | None = None):
    try:
        upgrade_script = _load_upgrade(core)
    except (OSError, RuntimeError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))

    plan = None
    installed_distribution = None
    cutover_completed = False

    def commit_cutover(_upgrade_result):
        nonlocal installed_distribution, cutover_completed
        from _distribution import apply_cli_refresh, distribution_cutover_commit

        installed_distribution = apply_cli_refresh(plan) if plan is not None else None
        cutover_completed = True
        return distribution_cutover_commit(installed_distribution)

    def prepare_cutover():
        from _distribution import refuse_ambiguous_refresh

        nonlocal plan
        prepared = cli.prepare()
        refuse_ambiguous_refresh(prepared)
        plan = prepared
        return None if context.dry_run else commit_cutover

    def workspace_phase(*, dry_run=False, source_core=None):
        from .workspace import invoke_upgrade_phase
        return invoke_upgrade_phase(context, dry_run=dry_run, source_core=source_core)

    result = upgrade_script.upgrade(
        str(vault),
        str(core),
        force=request.force,
        dry_run=context.dry_run,
        sync=_policy(request.definition_sync),
        sync_deps=_policy(request.dependency_sync),
        commit_callback=None if context.dry_run or cli is not None else commit_cutover,
        prepare_cutover=prepare_cutover if cli is not None else None,
        workspace_callback=workspace_phase,
    )
    status = result.get("status")
    cli_warnings = _follow_ups(plan.warnings) if plan is not None else ()
    if status == "error":
        commit = result.get("cutover_commit")
        recovery_paths = _reconciliation_recovery_paths(result)
        if result.get("rollback_verified") is False or (
            isinstance(commit, dict)
            and commit.get("status") == "error"
            and commit.get("external_rollback_verified") is not True
        ):
            message = (
                result.get("message")
                or "Brain/CLI cutover rollback could not be proven."
            )
            reference = OutcomeReference(context.invocation_id)
            recovery_paths = _reconciliation_recovery_paths(result)
            return Error(
                request.COMMAND_ID,
                request.COMMAND_VERSION,
                CommandError(
                    ErrorCode.COMMAND_OUTCOME_UNKNOWN,
                    message,
                    OutcomeUnknownDetails(reference, recovery_paths),
                    InstructionNextAction(
                        "Inspect the recorded launcher outcome and every recovery "
                        "path before attempting the upgrade again."
                    ),
                ),
                effects="unknown",
                outcome_reference=reference,
            )
        if recovery_paths:
            message = (
                result.get("message")
                or "The Brain/CLI upgrade was rolled back, but recovery material remains."
            )
            return Partial(
                request.COMMAND_ID,
                request.COMMAND_VERSION,
                CommandError(
                    ErrorCode.CONFLICT,
                    message,
                    RecoveryRequiredDetails(recovery_paths, message),
                ),
                tuple(
                    CommittedEffect(request.COMMAND_ID, f"recovery:{path}")
                    for path in recovery_paths
                ),
            )
        message = result.get("message") or "Brain upgrade was rolled back."
        recovered = _recovery_effects(result, request)
        if recovered:
            return Partial(
                request.COMMAND_ID,
                request.COMMAND_VERSION,
                CommandError(ErrorCode.CONFLICT, message, RequestErrorDetails(None, message)),
                recovered,
                _upgrade_warnings(result) + cli_warnings,
            )
        return replace(
            no_effect_error(type(request), ErrorCode.CONFLICT, message),
            warnings=_upgrade_warnings(result) + cli_warnings,
        )
    if status not in {"ok", "partial", "skipped"}:
        raise RuntimeError(f"Brain upgrader returned an unknown status: {status!r}")
    core_skipped = status == "skipped" or bool(result.get("core_skipped"))
    cli_step = None
    if plan is not None:
        preflight, cli_step = plan.report(), _shared_cli_step(plan, planned=context.dry_run)
    elif cli is not None:
        if not core_skipped:
            raise RuntimeError("Brain upgrader did not prepare the coordinated cutover")
        preflight, cli_step, kept_warnings = _kept_cli(cli, {"vault": vault}, dry_run=context.dry_run)
        cli_warnings += kept_warnings
    if result.get("new_version") != preflight.source_brain_core_version:
        raise RuntimeError(
            "Brain upgrader returned a version that does not match cutover preflight"
        )
    if not context.dry_run and not core_skipped and not cutover_completed:
        raise RuntimeError(
            "Brain upgrader did not execute the coordinated cutover commit callback"
        )
    lifecycle_status = (
        LifecycleStatus.PLANNED
        if context.dry_run and status == "ok"
        else LifecycleStatus.NOOP
        if status == "skipped"
        else LifecycleStatus.CHANGED
    )
    payload = BrainUpgradePayload(
        lifecycle_status,
        str(vault),
        result.get("old_version"),
        result.get("new_version") or _source_version(core),
        len(result.get("files_added", [])),
        len(result.get("files_modified", [])),
        len(result.get("files_removed", [])),
        _migration_ids(result),
        preflight,
        (
            installed_distribution.manifest_fingerprint
            if installed_distribution is not None
            else None
        ),
        _reconciliation_steps(result, planned=context.dry_run) + ((cli_step,) if cli_step is not None else ()),
        tuple(
            UpgradeFollowup(item["id"], item["reason"], item["message"], tuple(item["command"]))
            for item in result.get("followups", [])
        ),
    )
    effects = _recovery_effects(result, request)
    if not context.dry_run and not core_skipped:
        effects += (
            CommittedEffect(request.COMMAND_ID, f"upgrade:{vault}"),
        )
        if installed_distribution is not None:
            effects += (CommittedEffect(request.COMMAND_ID, f"file:{context.cli_binary}"),
            CommittedEffect(
                request.COMMAND_ID,
                f"directory:{installed_distribution.distribution_root}",
            ),
        )
    workspace_phase = result.get("workspace_upgrade", {})
    workspace_envelope = workspace_phase.get("result", {}) if isinstance(workspace_phase, dict) else {}
    workspace_effects = workspace_envelope.get("committed_effects", ())
    if workspace_envelope.get("status") == "partial":
        workspace_effects = workspace_envelope.get("result", {}).get("committed_effects", ())
    if not context.dry_run:
        effects += tuple(CommittedEffect(request.COMMAND_ID, item["subject"]) for item in workspace_effects)
    if context.dry_run and _reconciliation_failed(result):
        rerun = _upgrade_argv(selector or {"vault": str(vault)}, request, core.parents[1], dry_run=True)
        return _previewed_plan(request, payload, result, _upgrade_warnings(result) + cli_warnings, rerun)
    if _reconciliation_failed(result):
        message = "The Brain/CLI cutover committed, but post-commit reconciliation requires recovery."
        if _outcome(result, "workspace_upgrade") in _FAILED_OUTCOMES:
            message += " " + workspace_phase.get("message", "Workspace metadata needs follow-up.")
            log_path = vault / ".brain/local/last-upgrade.json"
            try:
                logged = json.loads(log_path.read_text(encoding="utf-8"))
                logged_phase = logged.get("workspace_upgrade") if isinstance(logged, dict) else None
            except (OSError, ValueError):
                logged_phase = None
            if logged_phase == workspace_phase:
                message += f" Folder outcomes: {log_path} at workspace_upgrade.result."
        recovery_paths = _reconciliation_recovery_paths(result)
        details = (
            RecoveryRequiredDetails(recovery_paths, message)
            if recovery_paths
            else RequestErrorDetails(None, message)
        )
        if not effects:
            reference = OutcomeReference(context.invocation_id)
            return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN,
                    "Core is already current, but post-commit reconciliation may have changed local state. "
                    + workspace_phase.get("message", "Inspect the child workspace upgrade receipt."),
                    OutcomeUnknownDetails(reference, recovery_paths),
                    InstructionNextAction("Inspect the parent and workspace upgrade child receipts before retrying.")),
                effects="unknown", outcome_reference=reference)
        return Partial(
            request.COMMAND_ID,
            request.COMMAND_VERSION,
            CommandError(
                ErrorCode.CONFLICT,
                message,
                details,
                _reconciliation_next_action(result),
            ),
            effects,
            _upgrade_warnings(result) + cli_warnings,
        )
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, effects, _upgrade_warnings(result) + cli_warnings)


def _upgrade_all(context: LauncherContext, request: BrainUpgradeRequest, *, source_root: Path, core: Path):
    """Upgrade every registered local Brain below the source Core.

    One shared CLI refresh is committed as a step of its own, through the
    whole-registry preflight, then each Brain runs its own checked transaction.
    The refresh is tied to no Brain: a Brain that rolls back leaves it in
    place, since a forward refresh cannot leave the CLI older than a Brain and
    the preflight covered the floor. A refresh that is refused or fails
    upgrades no Brain. The Brains in the run need no acknowledgement for
    falling below a rising floor, because the run upgrades them. A Brain that
    fails does not stop the others; the result then lists every outcome. The
    refresh and each Brain record their own receipts, so a Brain whose outcome
    is unknown makes the run's outcome unknown without hiding what is known.
    With no Brain below the source, the run is already current: as for one
    Brain, it only probes the CLI and reports a refresh it did not install.
    """
    from _distribution import CliPolicy, enforced_floor, refuse_ambiguous_refresh

    cli = _cli_refresh(context, request, vault=None, source_root=source_root)
    try:
        # Classify the registry with the CLI left as it is: it refuses nothing for the CLI's sake.
        inventory = replace(cli, policy=CliPolicy.SKIP).prepare().report()
        if not inventory.selected_brain_ids:
            return _upgrade_all_current(context, request, cli, inventory)
        plan = cli.prepare()
        refuse_ambiguous_refresh(plan)
    except (OSError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, f"Upgrade refused — {exc}")
    warnings = _follow_ups(plan.warnings)
    steps = [_shared_cli_step(plan, planned=context.dry_run)]
    effects: tuple[CommittedEffect, ...] = ()
    cleanup_paths: tuple[str, ...] = ()
    installed = None
    refresh_receipt = None
    if not context.dry_run:
        applied = _apply_shared_cli(context, request, plan)
        if not isinstance(applied, tuple):
            return _refresh_failed(applied, warnings)
        effects, cleanup_paths, installed = applied
        if cleanup_paths:
            steps.append(LifecycleStep(
                "cli_backup_cleanup", LifecycleStatus.CHANGED,
                "The shared Brain CLI was refreshed, but old CLI backup material could not be removed: "
                + ", ".join(cleanup_paths)))
        if effects:
            refresh_receipt = _record_refresh(context, request, effects, cleanup_paths)
    floor = enforced_floor(plan)
    target = plan.report().source_brain_core_version
    turns = []
    for brain in (item for item in plan.report().classified_brains if item.selected):
        result, receipt = _upgrade_run_brain(context, request, brain, core=core, plan=plan)
        turns.append(_brain_turn(brain, result, request, source_root=source_root, floor=floor, target=target,
                                 receipt=receipt))
        effects += getattr(result, "committed_effects", ())
        warnings += tuple(CommandWarning(warning.code, f"{brain.brain_id}: {warning.message}")
                          for warning in result.warnings)
    payload = BrainUpgradePayload(
        LifecycleStatus.PLANNED if context.dry_run else LifecycleStatus.CHANGED if effects else LifecycleStatus.NOOP,
        None, None, target, 0, 0, 0, (), plan.report(),
        installed.manifest_fingerprint if installed is not None else None,
        tuple(steps) + tuple(step for turn in turns for step in turn.steps),
        tuple(followup for turn in turns for followup in turn.followups),
    )
    if any(turn.record.outcome is BrainRunOutcome.UNKNOWN for turn in turns):
        return _run_unknown(context, request, turns, refresh_receipt, cleanup_paths, warnings)
    if all(turn.upgraded for turn in turns) and not cleanup_paths:
        return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, effects, warnings)
    return _run_shortfall(context, request, payload, turns, effects, warnings, cleanup_paths)


def _upgrade_all_current(context: LauncherContext, request: BrainUpgradeRequest, cli: CliRefreshRequest,
                         inventory: CutoverPreflight):
    """No registered Brain is below the source: report the CLI as an already-current single upgrade does.

    The fix for a CLI that needs a refresh re-applies Core to a Brain already at the source.
    """
    current = next((brain.brain_id for brain in inventory.classified_brains
                    if brain.brain_core_version == inventory.source_brain_core_version), None)
    preflight, step, warnings = _kept_cli(cli, {"brain": current} if current else None, dry_run=context.dry_run)
    payload = BrainUpgradePayload(LifecycleStatus.NOOP, None, None, preflight.source_brain_core_version,
                                  0, 0, 0, (), inventory, None, (step,))
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, (),
              _follow_ups(inventory.registry_warnings) + warnings)


def _refresh_failed(result: Error, warnings: tuple[CommandWarning, ...]) -> Error:
    """A failed refresh ends the run before any Brain: say so, keeping the failure's own outcome."""
    message = f"The shared Brain CLI refresh failed, so no Brain was upgraded: {result.error.message}"
    return replace(result, error=replace(result.error, message=message), warnings=result.warnings + warnings)


def _record(context: LauncherContext, request: BrainUpgradeRequest, result) -> str | None:
    """Record ``result`` under ``context``'s own invocation; the invocation ID, or None when no receipt was written."""
    from launcher_catalogue import LAUNCHER_CATALOGUE

    from .context import report_failure_safely
    from .invocation import record_outcome

    entry = next(item for item in LAUNCHER_CATALOGUE.entries if item.command_id == request.COMMAND_ID)
    try:
        record_outcome(context, entry, result)
    except Exception as exc:  # noqa: BLE001 - the run's own receipt still records the outcome
        report_failure_safely(context, phase="receipt.finalise", command_id=request.COMMAND_ID, error=exc)
        return None
    return context.invocation_id


def _record_refresh(context: LauncherContext, request: BrainUpgradeRequest, effects: tuple[CommittedEffect, ...],
                    cleanup_paths: tuple[str, ...]) -> str | None:
    """Record the committed refresh under its own invocation, so its known effects survive an unknown run."""
    child = replace(context, invocation_id=f"{context.invocation_id}-cli-refresh")
    if cleanup_paths:
        message = "The shared Brain CLI was refreshed; old CLI backup cleanup requires recovery."
        result = Partial(request.COMMAND_ID, request.COMMAND_VERSION, CommandError(
            ErrorCode.CONFLICT, message, RecoveryRequiredDetails(cleanup_paths, message)), effects)
    else:
        result = Ok(request.COMMAND_ID, request.COMMAND_VERSION, None, effects)
    return _record(child, request, result)


def _upgrade_run_brain(context: LauncherContext, request: BrainUpgradeRequest, brain: CutoverBrain, *,
                       core: Path, plan: CliRefreshPlan):
    """One Brain's transaction in the run, under its own invocation identity and receipt.

    Its context targets that Brain, as a nested launcher invocation's does, so
    post-commit phases act on that Brain and not the caller's folder. Any
    failure ends only this Brain's turn. Returns the result and the
    invocation whose receipt records it, or None when no receipt was written.
    """
    import hashlib

    from _distribution import run_brain_preflight
    from .context import report_failure_safely
    from .nested_invocation import nested_context

    root = Path(brain.vault_root)
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    child = nested_context(context, root, f"{context.invocation_id}-upgrade-{digest}")
    try:
        report = run_brain_preflight(plan, root)
    except (OSError, ValueError) as exc:
        result = no_effect_error(type(request), ErrorCode.CONFLICT, f"Upgrade refused — {exc}")
    else:
        try:
            result = _upgrade_selected_brain(child, request, vault=root, core=core, cli=None, preflight=report,
                                             selector={"brain": brain.brain_id})
        except Exception as exc:  # noqa: BLE001 - one Brain's failure must not stop the others
            report_failure_safely(child, phase="execute", command_id=request.COMMAND_ID, error=exc)
            reference = OutcomeReference(child.invocation_id)
            result = Error(request.COMMAND_ID, request.COMMAND_VERSION, CommandError(
                ErrorCode.COMMAND_OUTCOME_UNKNOWN, f"The upgrade of this Brain stopped unexpectedly: {exc}",
                OutcomeUnknownDetails(reference),
                InstructionNextAction("Inspect the Brain and its recorded outcome before upgrading it again.")),
                effects="unknown", outcome_reference=reference)
    return result, _record(child, request, result)


@dataclass(frozen=True, slots=True)
class _BrainTurn:
    """How one Brain's transaction in an upgrade of every Brain ended, in the run's own result.

    ``steps`` is the Brain's ``brain_upgrade:ID`` step and its own steps;
    ``summary`` describes a Brain that did not upgrade, for the run's message;
    ``receipt`` is the invocation whose receipt records its outcome.
    """

    record: BrainRunRecord
    steps: tuple[LifecycleStep, ...]
    followups: tuple[UpgradeFollowup, ...]
    receipt: str | None
    recovery_paths: tuple[str, ...] = ()
    summary: str = ""

    @property
    def upgraded(self) -> bool:
        return self.record.outcome in {BrainRunOutcome.UPGRADED, BrainRunOutcome.PLANNED, BrainRunOutcome.CURRENT}


# A Brain's own steps and follow-ups are keyed "ID:name"; the run's keys use an underscore, which no Brain ID has.
_OUTCOME_STEP = "brain_upgrade:{}"
_RETRY_FOLLOWUP = "retry_upgrade:{}"
_RECONCILE_FOLLOWUP = "reconcile_upgrade:{}"


def _brain_turn(brain: CutoverBrain, result, request: BrainUpgradeRequest, *, source_root: Path, floor: str,
                target: str, receipt: str | None) -> _BrainTurn:
    """Report one Brain's transaction: its outcome, its own steps and follow-ups, and the next step if it did not upgrade.

    A Brain that committed its Core but left reconciliation names that
    reconciliation's own next step. Any other Brain that did not upgrade names
    the upgrade of that Brain alone, from the same source with the run's
    choices, and is recovery-only when its Core is still below the floor the
    shared CLI enforces, so nothing becomes recovery-only silently.
    """
    from _version_contract import version_tuple

    from .cutover import readable_core_version

    name = brain.brain_id
    if isinstance(result, Ok):
        payload = result.result
        outcome, message = {
            LifecycleStatus.CHANGED: (BrainRunOutcome.UPGRADED,
                                      f"upgraded from Brain Core {brain.brain_core_version} to {payload.new_version}."),
            LifecycleStatus.PLANNED: (BrainRunOutcome.PLANNED, f"would upgrade from Brain Core "
                                      f"{brain.brain_core_version} to {payload.new_version}."),
            LifecycleStatus.NOOP: (BrainRunOutcome.CURRENT, f"already current at Brain Core {payload.new_version}."),
        }[payload.status]
        own = tuple(LifecycleStep(f"{name}:{step.name}", step.status, step.message)
                    for step in payload.post_commit_reconciliation)
        followups = tuple(UpgradeFollowup(f"{name}:{item.id}", item.reason, f"{name}: {item.message}", item.command)
                          for item in payload.followups)
        return _BrainTurn(BrainRunRecord(name, outcome),
                          (LifecycleStep(_OUTCOME_STEP.format(name), payload.status, message), *own), followups,
                          receipt)
    unknown = isinstance(result, Error) and result.effects == "unknown"
    outcome = (BrainRunOutcome.UNKNOWN if unknown else BrainRunOutcome.PARTIAL if isinstance(result, Partial)
               else BrainRunOutcome.FAILED)
    error = result.error
    current = readable_core_version(Path(brain.vault_root))
    committed = outcome is BrainRunOutcome.PARTIAL and current == version_tuple(target)
    recovery_only = not committed and (current is None or current < version_tuple(floor))
    parts = [f"{outcome.value} — {error.message}"]
    if unknown:
        parts.append(f"Inspect its recorded outcome (invocation {receipt}) first." if receipt is not None
                     else "Inspect the Brain before upgrading it again; its outcome could not be recorded.")
    if error.next_action is not None:
        parts.append(error.next_action.instruction)
    if recovery_only:
        parts.append("It is recovery-only until upgraded.")
    if committed:
        argv = _reconciliation_argv(brain, error, request, source_root=source_root)
        key, reason, lead = _RECONCILE_FOLLOWUP, "needs_reconciliation", "Next"
    else:
        argv = _retry_argv(brain, request, source_root=source_root)
        key, reason, lead = _RETRY_FOLLOWUP, "recovery_only" if recovery_only else "not_upgraded", "Retry with"
    summary = " ".join(parts) + f" {lead}: {_rendered(argv)}"
    status = LifecycleStatus.NOOP if outcome is BrainRunOutcome.FAILED else LifecycleStatus.CHANGED
    followup = UpgradeFollowup(key.format(name), reason, f"{name}: " + " ".join(parts), argv)
    return _BrainTurn(BrainRunRecord(name, outcome, recovery_only),
                      (LifecycleStep(_OUTCOME_STEP.format(name), status, summary),), (followup,), receipt,
                      tuple(getattr(error.details, "recovery_paths", ())), f"{name}: {summary}")


def _reconciliation_argv(brain: CutoverBrain, error: CommandError, request: BrainUpgradeRequest, *,
                         source_root: Path) -> tuple[str, ...]:
    """The next step of a Brain whose Core committed but whose reconciliation did not finish.

    The reconciliation that failed is the one whose next action the Brain's
    result carries: a failed router compile names the router refresh, an
    unwritten VERSION names the same upgrade again, and anything else names
    Doctor, which reports each remaining problem with its fix.
    """
    from _bootstrap.recovery_commands import brain_argv

    instruction = error.next_action.instruction if error.next_action is not None else None
    step = next((name for name, _key, next_action in _RECONCILIATION_TABLE if next_action == instruction), None)
    if step == "router_compile":
        return tuple(brain_argv("runtime", "refresh-router", brain=brain.brain_id))
    if step == "version_commit":
        return _retry_argv(brain, request, source_root=source_root)
    return tuple(brain_argv("doctor", brain=brain.brain_id))


def _retry_argv(brain: CutoverBrain, request: BrainUpgradeRequest, *, source_root: Path) -> tuple[str, ...]:
    """The upgrade of this one Brain from the same source with the run's own choices.

    The run's acknowledgement and exclusions are not carried: with the CLI the
    run left, a single-Brain upgrade needs neither.
    """
    return _upgrade_argv({"brain": brain.brain_id}, request, source_root)


def _upgrade_argv(selector: dict, request: BrainUpgradeRequest, source_root: Path, *,
                  dry_run: bool = False) -> tuple[str, ...]:
    """The upgrade of the Brain ``selector`` names (``brain`` or ``vault``), from the same source with the run's choices."""
    from _bootstrap.recovery_commands import brain_argv

    retry: dict[str, object] = dict(_source_reselection(source_root))
    if request.force:
        retry["force"] = True
    if request.skip_cli:
        retry["skip_cli"] = True
    for name in ("definition_sync", "dependency_sync"):
        if getattr(request, name) is not UpgradePolicy.AUTO:
            retry[name] = getattr(request, name).value
    return tuple(brain_argv("upgrade", *(("--dry-run",) if dry_run else ()), **selector, request=retry))


def _rendered(argv: tuple[str, ...]) -> str:
    """Render a follow-up's argv as the one recovery-command renderer quotes it."""
    from _common._shell import join_argv

    return join_argv(list(argv))


def _run_unknown(context: LauncherContext, request: BrainUpgradeRequest, turns: list[_BrainTurn],
                 refresh_receipt: str | None, cleanup_paths: tuple[str, ...],
                 warnings: tuple[CommandWarning, ...]) -> Error:
    """A run in which a Brain's outcome is unknown: the run's own outcome is unknown.

    What is known stays recorded in the refresh's and each Brain's own
    receipts, which the message names alongside every Brain's outcome.
    """
    reference = OutcomeReference(context.invocation_id)
    by_outcome: dict[BrainRunOutcome, list[str]] = {}
    for turn in turns:
        by_outcome.setdefault(turn.record.outcome, []).append(turn.record.brain_id)
    parts = ["A Brain's upgrade has an unknown outcome, so this run's outcome is unknown"]
    parts += [f"{outcome.value}: {', '.join(names)}" for outcome, names in by_outcome.items()]
    if refresh_receipt is not None:
        parts.append(f"the shared Brain CLI refresh committed (receipt: invocation {refresh_receipt})")
    parts += [turn.summary for turn in turns if not turn.upgraded]
    receipts = [f"{turn.record.brain_id}: invocation {turn.receipt}" for turn in turns if turn.receipt is not None]
    if receipts:
        parts.append("each Brain's receipt: " + ", ".join(receipts))
    message = "; ".join(parts)
    recovery_paths = tuple(sorted({*cleanup_paths, *(path for turn in turns for path in turn.recovery_paths)}))
    return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                 CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN, message,
                              OutcomeUnknownDetails(reference, recovery_paths),
                              InstructionNextAction("Inspect each Brain whose outcome is unknown, and its receipt, "
                                                    "before following the other Brains' next steps.")),
                 effects="unknown", outcome_reference=reference, warnings=warnings)


def _run_shortfall(context: LauncherContext, request: BrainUpgradeRequest, payload: BrainUpgradePayload,
                   turns: list[_BrainTurn], effects: tuple[CommittedEffect, ...],
                   warnings: tuple[CommandWarning, ...], cleanup_paths: tuple[str, ...]):
    """The result of a run that left a Brain without its upgrade, or CLI backup material behind.

    Every outcome is known: the run is partial when anything was committed
    and a no-effect conflict otherwise, and lists every Brain's outcome.
    """
    missed = [turn for turn in turns if not turn.upgraded]
    parts = [f"{len(turns) - len(missed)} of {len(turns)} Brains below Brain Core {payload.new_version} "
             f"{'would upgrade' if context.dry_run else 'upgraded'}", *(turn.summary for turn in missed)]
    if cleanup_paths:
        parts.append("old shared CLI backup material could not be removed: " + ", ".join(cleanup_paths))
    message = "; ".join(parts)
    recovery_paths = tuple(sorted({*cleanup_paths, *(path for turn in missed for path in turn.recovery_paths)}))
    guidance = ["Follow each listed Brain's guidance, then run its named command."] if missed else []
    if cleanup_paths:
        guidance.append("Inspect and remove the old shared CLI backup material at the recovery paths.")
    details = BrainUpgradeProgress(None, message, payload, recovery_paths, tuple(turn.record for turn in turns))
    error = CommandError(ErrorCode.CONFLICT, message, details, InstructionNextAction(" ".join(guidance)))
    if effects:
        return Partial(request.COMMAND_ID, request.COMMAND_VERSION, error, effects, warnings)
    return Error(request.COMMAND_ID, request.COMMAND_VERSION, error, warnings=warnings)


def install_owner():
    from .owners import LauncherOwner

    return LauncherOwner(
        BrainInstallRequest,
        BrainInstallPayload,
        "_launcher.lifecycle:install",
        execute_install,
    )


def uninstall_owner():
    from .owners import LauncherOwner

    return LauncherOwner(
        BrainUninstallRequest,
        BrainUninstallPayload,
        "_launcher.lifecycle:uninstall",
        execute_uninstall,
    )


def upgrade_owner():
    from .owners import LauncherOwner

    return LauncherOwner(
        BrainUpgradeRequest,
        BrainUpgradePayload,
        "_launcher.lifecycle:upgrade",
        execute_upgrade,
    )
