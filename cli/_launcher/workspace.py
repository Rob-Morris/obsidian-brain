"""Caller-local workspace compatibility upgrades and bounded discovery.

Both commands judge folders with the shared workspace classifier from the CLI's
bundled Core: ``workspace upgrade`` reports each folder's verdict
before and after acting, and ``workspace discover`` reports each folder's
reason and the first command its builder names. Every command either names is
rendered by the Core command builder.
"""

from __future__ import annotations

import ast
import base64
from contextlib import ExitStack
from dataclasses import dataclass, field
from enum import Enum
import json
import hashlib
import os
from pathlib import Path
from typing import ClassVar

from .context import LauncherContext
from .contracts import (
    CommandError, CommandWarning, CommittedEffect, ErrorCode, Ok, Partial,
    RequestErrorDetails, WarningCode, WorkspaceBindingDetails, no_effect_error,
)


class UpgradeScope(str, Enum):
    FOLDER = "folder"
    BRAIN = "brain"
    MACHINE = "machine"


class RegistrationConflict(ValueError):
    """Known inventories make contradictory claims; never select a winner."""


class BrainContractRefused(ValueError):
    """This CLI writes none of a Brain's folder metadata; ``command`` fixes that, or is ``None`` when none does."""

    def __init__(self, message, command=None):
        super().__init__(message)
        self.command = command


@dataclass(frozen=True, slots=True)
class WorkspaceVerdict:
    """The shared classifier's verdict for one folder: its state, and its reason and details object when invalid."""

    state: str
    reason: str | None = None
    details: WorkspaceBindingDetails | None = None

    @classmethod
    def of(cls, verdict) -> "WorkspaceVerdict":
        """Project one ``workspace_validity.SelectedBinding``."""
        details = verdict.details
        if details is None:
            return cls(verdict.state.value)
        return cls(verdict.state.value, details.reason, WorkspaceBindingDetails.of(details))


@dataclass(frozen=True, slots=True)
class WorkspaceOutcome:
    """One folder's upgrade.

    ``before`` is the folder's verdict as composition would report it, and
    ``after`` its verdict once the upgrade has run (absent for a dry run or a
    blocked folder). ``reason`` is the reason code a blocked folder was refused
    on, and ``command`` the first command that fixes it.
    """

    path: str
    status: str
    brain: str | None = None
    slug: str | None = None
    source_version: int | None = None
    target_version: int = 1
    files: tuple[str, ...] = ()
    message: str = ""
    command: str | None = None
    guidance: str | None = None
    reason: str | None = None
    before: WorkspaceVerdict | None = None
    after: WorkspaceVerdict | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceUpgradePayload:
    scope: UpgradeScope
    complete: bool
    folders: tuple[WorkspaceOutcome, ...]
    coverage: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkspaceUpgradeProgress(RequestErrorDetails):
    """Keep typed folder outcomes and recovery evidence on partial results."""
    progress: WorkspaceUpgradePayload
    recovery_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DiscoveredWorkspace:
    """One discovered folder, judged against the Brain its manifest names.

    ``command`` is the first command the verdict's builder names, and
    ``verdict`` carries the reason and details object.
    """

    path: str
    registration: str
    brain: str | None
    slug: str | None
    source_version: int | None
    compatibility: str
    command: str | None
    message: str = ""
    verdict: WorkspaceVerdict | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceDiscoverPayload:
    roots: tuple[str, ...]
    complete: bool
    folders: tuple[DiscoveredWorkspace, ...]
    coverage: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkspaceUpgradeRequest:
    COMMAND_ID: ClassVar[str] = "workspace.upgrade"
    COMMAND_VERSION: ClassVar[int] = 2
    RESULT_TYPE: ClassVar[type] = WorkspaceUpgradePayload

    scope: UpgradeScope = UpgradeScope.FOLDER

    def __post_init__(self):
        if not isinstance(self.scope, UpgradeScope):
            raise ValueError("scope must be folder, brain or machine")


@dataclass(frozen=True, slots=True)
class WorkspaceDiscoverRequest:
    COMMAND_ID: ClassVar[str] = "workspace.discover"
    COMMAND_VERSION: ClassVar[int] = 2
    RESULT_TYPE: ClassVar[type] = WorkspaceDiscoverPayload

    roots: tuple[Path, ...] = field(metadata={"example": (Path(os.path.abspath(os.sep)) / "workspace-root",)})

    def __post_init__(self):
        if not self.roots or any(not isinstance(root, Path) or not root.is_absolute() for root in self.roots):
            raise ValueError("roots must contain explicit absolute local directories")


def _manifest(plan, folder):
    from _bootstrap.workspace_binding import manifest_path_for, legacy_manifest_path_for
    from _common._yaml import load_mapping_text

    current, legacy = manifest_path_for(folder), legacy_manifest_path_for(folder)
    current_text, legacy_text = plan.read_text(current), plan.read_text(legacy)
    if current_text is not None and legacy_text is not None and current_text != legacy_text:
        raise ValueError(f"Conflicting current and legacy workspace manifests: {folder}")
    source = current if current_text is not None else legacy if legacy_text is not None else None
    text = current_text if current_text is not None else legacy_text
    return source, current, legacy, load_mapping_text(text, source=str(source)) if text is not None else None


def _contract(plan, vault, override=None):
    """Require a Brain whose workspace schema this CLI writes: its contract matches, and it is at the floor.

    A Brain below the CLI's full-support floor is recovery-only, so its
    folders' metadata is not written until it is upgraded.
    """
    from _bootstrap.recovery_commands import brain_command
    from _bootstrap.workspace_schema import SCHEMA_VERSION
    from _version_contract import CLI_FULL_SUPPORT_CORE_VERSION, CoreSupport, core_support

    core = override or vault / ".brain-core"
    path = core / "scripts/_bootstrap/workspace_schema.py"
    text = plan.read_text(path)
    upgrade = brain_command("upgrade", vault=vault)
    if text is None:
        raise BrainContractRefused(f"Brain {vault} has no supported workspace schema contract; run {upgrade}",
                                   upgrade)
    tree = ast.parse(text, filename=str(path))
    versions = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "SCHEMA_VERSION" for target in node.targets)
                and isinstance(node.value, ast.Constant)]
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    if versions != [SCHEMA_VERSION] or "plan_workspace_migration" not in functions:
        raise BrainContractRefused(f"Brain {vault} requires a compatible CLI/runtime upgrade; "
                                   "workspace schema contract is unsupported")
    version = (plan.read_text(core / "VERSION") or "").strip() or None
    if core_support(version) is not CoreSupport.FULL:
        raise BrainContractRefused(f"Brain {vault} (Core {version or 'unknown'}) is below this CLI's full-support "
                                   f"floor (Core {CLI_FULL_SUPPORT_CORE_VERSION}) and is recovery-only until "
                                   f"upgraded; run {upgrade}", upgrade)


def _rows(plan, vault):
    import workspace_registry

    path = vault / ".brain/local/workspaces.json"
    raw = plan.read_bytes(path)
    rows = workspace_registry.decode_registry(raw) if raw is not None else {}
    if workspace_registry.canonical_path(vault) in rows:
        raise ValueError(f"Vault-self is not a workspace registration: {path}")
    return rows


def _inventory(plan, selected=None):
    from _bootstrap.mcp_inventory import local_brains

    unreachable = []
    roots = local_brains(plan, selected, unreachable=unreachable)
    coverage = [str(item) for item in unreachable]
    rows_by_brain, claims = {}, {}
    for vault in roots:
        rows = _rows(plan, vault)
        rows_by_brain[vault] = rows
        for path, row in rows.items():
            if path in claims and claims[path] != (vault, row["slug"]):
                raise RegistrationConflict(f"Conflicting workspace registration claims for {path}")
            claims[path] = (vault, row["slug"])
    return rows_by_brain, claims, coverage


# The reasons the upgrade acts on rather than refuses: it writes the row and the current schema
# together, so it fixes an unregistered folder and outdated metadata; claims it cannot check do not block it,
# and invalid local defaults are reported, not refused. Every other reason refuses.
_ACTS_ON = frozenset({"unregistered", "upgrade_required", "claims_incomplete", "local_defaults_invalid"})


class FolderRefused(ValueError):
    """The upgrade refuses one folder: on a reason's details, or on a valid binding it may not mutate."""

    def __init__(self, before, refusing=None, *, message=None, command=None):
        self.before = before
        self.details = refusing.details if refusing is not None else None
        self._command = command
        super().__init__(self.details.message if self.details is not None else message)

    @property
    def reason(self):
        return self.details.reason if self.details is not None else None

    @property
    def guidance(self):
        """Bounded guidance for the outer upgrade summary: the reason and its fix, never parser excerpts."""
        return f"{self.reason}: {self.details.fix}" if self.details is not None else str(self)

    @property
    def command(self):
        return (self.details.remediation_command or None) if self.details is not None else self._command


def _declared_slug(verdict):
    """The workspace key a linked folder's manifest declares, or ``None``."""
    classification = verdict.metadata.classification if verdict.metadata is not None else None
    return classification.slug if classification is not None and classification.linked else None


def _verdict(vault, folder, router=None, *, metadata=None):
    """The shared classifier's verdict for ``folder`` against the selected Brain at ``vault``."""
    from _bootstrap.workspace_validity import classify_selected_folder
    from _common._router import load_compiled_router

    router = load_compiled_router(vault) if router is None else router
    return classify_selected_folder(vault, folder, router, metadata=metadata)


def _judge(plan, vault, folder, router=None):
    """Classify ``folder``, recording the Brain registry, router and hub this plan's writes depend on.

    ``router`` is a preview's in-memory router; otherwise the Brain's compiled router is read.
    """
    import vault_registry
    from _common._router import COMPILED_ROUTER_REL, load_compiled_router

    plan.read_bytes(Path(vault_registry.registry_path()))
    if router is None:
        plan.read_bytes(vault / COMPILED_ROUTER_REL)
        router = load_compiled_router(vault)
    verdict = _verdict(vault, folder, router)
    entry = (router.get("artefact_index") or {}).get(verdict.reference) if verdict.reference else None
    if entry is not None:
        plan.read_bytes(vault / entry["path"])
    return verdict, router


def _without_local_defaults(metadata):
    """The same metadata read with its local defaults set aside; its schema verdict does not depend on them."""
    from dataclasses import replace

    data = {key: value for key, value in metadata.data.items() if key != "defaults"}
    return replace(metadata, observation=metadata.observation._replace(data=data))


def _admit(vault, folder, verdict, router, *, preview_router=False):
    """Refuse the folder unless the upgrade acts on its verdict.

    Invalid local defaults stop the classifier at check 4, before registration,
    so the upgrade looks past them to the checks it must still refuse on. A
    preview judged on the router the upgrade will compile does not require the
    Brain's current router to be fresh: the upgrade replaces it before this phase.
    """
    from _common._workspace import InvalidBindingCause

    deciding = verdict
    if verdict.cause is InvalidBindingCause.LOCAL_DEFAULTS_INVALID:
        deciding = _verdict(vault, folder, router, metadata=_without_local_defaults(verdict.metadata))
    if deciding.refuses and deciding.cause.value not in _ACTS_ON:
        raise FolderRefused(verdict, deciding)
    if not preview_router:
        _require_fresh_router(vault, verdict)


def _require_fresh_router(vault, verdict):
    """The upgrade is a fix: like every fix, it refuses a stale router and names its refresh."""
    from _bootstrap.recovery_commands import brain_command
    from _lifecycle.derived_cache_state import RouterCacheUnavailable, require_fresh_compiled_router

    try:
        require_fresh_compiled_router(vault)
    except RouterCacheUnavailable as exc:
        raise FolderRefused(verdict, message=str(exc),
                            command=brain_command("runtime", "refresh-router", vault=vault)) from exc


def _cross_brain_claims(plan, selected, folder, *, strict=False):
    """Observe other registries without freezing this operation's own row write."""
    from _bootstrap.workspace_claims import inspect_path_claims, WorkspaceClaimConflict

    inspection = inspect_path_claims(plan, selected, folder, require_complete=strict)
    try:
        inspection.require_unclaimed()
    except WorkspaceClaimConflict as exc:
        raise RegistrationConflict(str(exc)) from exc
    return inspection


class PreviewRouterUnavailable(ValueError):
    """The router an upgrade will compile could not be previewed; the Brain's folders are not judged."""


def _preview_router(vault, contract_core):
    """The router an upgrade will compile for ``vault``, compiled in memory; nothing is written.

    The compiler is this launcher's own Core. An upgrade runs the selected
    source's own launcher, so that Core is the one ``contract_core`` names; a
    preview for any other Core is refused rather than judged with the wrong
    compiler. It compiles the Brain's current sources, before the upgrade's
    pending migrations change them.
    """
    import compile_router
    from _bootstrap.recovery_commands import brain_command

    upgrade = brain_command("upgrade", "--dry-run", vault=vault)
    launcher_core = Path(compile_router.__file__).resolve().parents[1]
    if Path(contract_core).resolve() != launcher_core:
        raise PreviewRouterUnavailable(
            f"Brain {vault}: this launcher's Core ({launcher_core}) is not the upgrade's target Core "
            f"({contract_core}), so its folders cannot be previewed; run {upgrade} with the target's own CLI")
    try:
        return compile_router.compile(str(vault))
    except (OSError, ValueError, RuntimeError) as exc:
        raise PreviewRouterUnavailable(
            f"Brain {vault}: the router the upgrade will compile could not be previewed, so its folders "
            f"were not judged: {exc}. Fix the reported source, then rerun {upgrade}") from exc


def _stage_folder(plan, vault, folder, *, contract_override=None, router=None):
    import workspace_registry
    from _bootstrap.workspace_schema import plan_workspace_migration
    from _common._workspace import BindingState
    from _common._yaml import dump_mapping_text

    if folder == vault:
        return WorkspaceOutcome(str(folder), "noop", message="Vault-self has no workspace schema."), None
    if not folder.is_dir():
        raise ValueError(f"Registered workspace folder is unavailable: {folder}; reconnect it and rerun workspace upgrade")
    plan.observe_directory(folder)
    _contract(plan, vault, contract_override)
    preview_router = router is not None
    verdict, router = _judge(plan, vault, folder, router)
    _admit(vault, folder, verdict, router, preview_router=preview_router)
    source, current, legacy, data = _manifest(plan, folder)
    migration = plan_workspace_migration(data)
    state = migration.classification
    if state.linked:
        workspace_registry.stage_link_row(plan, vault, state.slug, folder)
    if migration.changed or source != current:
        plan.write_text(current, dump_mapping_text(migration.payload))
    if source == legacy or plan.read_bytes(legacy) is not None:
        plan.delete(legacy)
    files = tuple(str(change.path) for change in plan.changes())
    if files and verdict.state is BindingState.TERMINAL_INACTIVE:
        # The binding is valid, but changing an inactive workspace's metadata is a scoped mutation.
        raise FolderRefused(verdict, message=f"{verdict.guidance} Upgrading its folder metadata is a scoped mutation.")
    return WorkspaceOutcome(str(folder), "planned" if files else "noop", state.brain,
                            state.slug, state.source_version, files=files,
                            before=WorkspaceVerdict.of(verdict)), migration


def _apply_folder(context, vault, folder, *, contract_override=None, strict_inventory=False):
    from _bootstrap.file_transaction import FilePlan, FileTransactionError, apply_file_changes
    from _bootstrap.file_lock import vault_mutation_lock
    from _bootstrap.mcp_registration import registration_lock

    # Freeze exact files/directory identities before acquiring mutation locks.
    plan = FilePlan()
    result, _ = _stage_folder(plan, vault, folder, contract_override=contract_override)

    with ExitStack() as locks:
        locks.enter_context(registration_lock(context.home_dir))
        # Inventory can change after the outer breadth inspection. Re-read it
        # under the coordination lock and retain its observations in this plan.
        inventory = FilePlan()
        _cross_brain_claims(inventory, vault, folder, strict=strict_inventory)
        inventory.validate()
        plan.validate()
        locks.enter_context(vault_mutation_lock(vault))
        if folder != vault:
            locks.enter_context(vault_mutation_lock(folder))
        plan.validate()
        changes = plan.changes()
        if context.dry_run or not changes:
            return result, ()
        # Recovery material shares the existing bounded launcher-outcome store;
        # it is evidence, not another registration or transaction authority.
        from .context import launcher_state_home
        token = hashlib.sha256(str(folder).encode()).hexdigest()[:16]
        recovery = launcher_state_home() / "brain/command-outcomes" / f"{context.invocation_id}.workspace-{token}.json"
        backup = FilePlan()
        backup.write_text(recovery, json.dumps({"schema": "brain.workspace-upgrade-recovery/1",
            "invocation_id": context.invocation_id,
            "files": [{"path": str(change.path),
                       "before": base64.b64encode(change.before).decode() if change.before is not None else None,
                       "after_sha256": hashlib.sha256(change.after).hexdigest() if change.after is not None else None}
                      for change in changes]}, sort_keys=True) + "\n")
        def revalidate():
            inventory.validate()
            plan.validate_dependencies()
        apply_file_changes(backup.changes(), before_write=revalidate)
        try:
            apply_file_changes(changes, before_write=revalidate)
        except (OSError, ValueError, FileTransactionError) as exc:
            raise FileTransactionError(f"{exc}. Original bytes retained in {recovery}; inspect before retrying.",
                                       tuple({recovery, *getattr(exc, 'surviving_paths', ())})) from exc
        from dataclasses import replace
        return replace(result, status="changed"), tuple(
            CommittedEffect("workspace.upgrade", f"file:{path}") for path in [recovery, *(change.path for change in changes)])


def execute_upgrade(context: LauncherContext, request: WorkspaceUpgradeRequest, *, contract_override=None):
    from dataclasses import replace
    from _bootstrap.file_transaction import FilePlan, FileTransactionError
    from _bootstrap.file_lock import MutationLockError
    from _bootstrap.recovery_commands import brain_command

    vault = context.current_vault
    if request.scope is not UpgradeScope.MACHINE and vault is None:
        return no_effect_error(type(request), ErrorCode.INVALID_REQUEST, "Select an installed Brain for folder or Brain scope.")
    try:
        if request.scope is UpgradeScope.FOLDER:
            # The classifier reads this folder's registration and the claims on it; exact folder
            # recovery stays available with incomplete machine coverage, as ``claims_incomplete``.
            folder = (context.workspace_dir or context.caller_dir).resolve()
            candidates = [(vault, folder, None)]
            coverage = []
        else:
            inspection = FilePlan()
            if request.scope is UpgradeScope.MACHINE:
                by_brain, _, coverage = _inventory(inspection, vault)
            else:
                by_brain, coverage = {vault: _rows(inspection, vault)}, []
            # Inspect every registry before admitting any folder writes.
            candidates = [(brain, Path(row["path"]), row["slug"])
                          for brain, rows in by_brain.items() for row in rows.values()]
            for brain in by_brain:
                try:
                    _contract(inspection, brain, contract_override)
                except (OSError, ValueError) as exc:
                    coverage.append(str(exc))
            inspection.validate()
    except (OSError, ValueError) as exc:
        return no_effect_error(type(request), ErrorCode.CONFLICT, str(exc))
    outcomes, effects, recovery = [], [], []
    # An upgrade's preview (a target contract override) judges folders on the router the
    # upgrade will compile, once per Brain: the Brain's current router predates the target's Core.
    # A Brain whose router cannot be previewed is a coverage gap, and its folders are not judged.
    preview_routers = {}
    if context.dry_run and contract_override is not None:
        for brain in sorted({brain for brain, folder, _slug in candidates if folder != brain}, key=str):
            try:
                preview_routers[brain] = _preview_router(brain, contract_override)
            except PreviewRouterUnavailable as exc:
                coverage.append(str(exc))
        candidates = [row for row in candidates if row[1] == row[0] or row[0] in preview_routers]
    for brain, folder, slug in sorted(candidates, key=lambda item: (str(item[0]), str(item[1]))):
        try:
            if context.dry_run:
                preview = FilePlan()
                outcome, _ = _stage_folder(preview, brain, folder, contract_override=contract_override,
                                           router=preview_routers.get(brain))
                _cross_brain_claims(preview, brain, folder, strict=request.scope is UpgradeScope.MACHINE)
                preview.validate()
                committed = ()
            else:
                outcome, committed = _apply_folder(context, brain, folder,
                                                    contract_override=contract_override,
                                                    strict_inventory=request.scope is UpgradeScope.MACHINE)
                if outcome.before is not None:
                    outcome = replace(outcome, after=WorkspaceVerdict.of(_verdict(brain, folder)))
            outcomes.append(outcome)
            effects.extend(committed)
        except FolderRefused as exc:
            outcomes.append(WorkspaceOutcome(str(folder), "blocked", slug=slug or _declared_slug(exc.before),
                                             message=str(exc), command=exc.command, guidance=exc.guidance,
                                             reason=exc.reason, before=WorkspaceVerdict.of(exc.before)))
        except BrainContractRefused as exc:
            outcomes.append(WorkspaceOutcome(str(folder), "blocked", slug=slug, message=str(exc),
                                             command=exc.command, guidance=str(exc)))
        except (OSError, ValueError, RuntimeError, MutationLockError, FileTransactionError) as exc:
            surviving = tuple(str(path) for path in getattr(exc, "surviving_paths", ()))
            recovery.extend(surviving)
            effects.extend(CommittedEffect(request.COMMAND_ID, f"file:{path}") for path in surviving)
            outcomes.append(WorkspaceOutcome(str(folder), "blocked", slug=slug, message=str(exc),
                                             command=brain_command("workspace", "upgrade", vault=brain,
                                                                   workspace=folder)))
    complete = not coverage and all(row.status != "blocked" for row in outcomes)
    payload = WorkspaceUpgradePayload(request.scope, complete, tuple(outcomes), tuple(coverage))
    if not complete:
        message = "Workspace upgrade coverage is incomplete: " + "; ".join(
            [*coverage, *(row.message for row in outcomes if row.status == "blocked")])
        if effects:
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION,
                           CommandError(ErrorCode.CONFLICT, message,
                                        WorkspaceUpgradeProgress(None, message, payload, tuple(recovery))), tuple(effects))
        return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, warnings=(
            CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, message),))
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, tuple(effects))


_PRUNED = frozenset({".git", ".brain", ".brain-core", ".venv", "venvs", "node_modules", "__pycache__"})


def _discovered_verdict(metadata, entries, routers):
    """Judge one folder against the Brain its manifest names, or report why no Brain resolves.

    The folder is classified as if selected, so a manifest that states no link
    is ``unbound``. Each Brain's router is read once per discovery.
    """
    from _bootstrap.workspace_validity import classify_selected_folder, resolve_named_brain
    from _common._router import load_compiled_router

    named = resolve_named_brain(metadata, explicit=True, entries=entries)
    if named.root is None:
        return named.refusal, None
    if named.root not in routers:
        routers[named.root] = load_compiled_router(named.root)
    verdict = classify_selected_folder(named.root, metadata.folder, routers[named.root],
                                       entries=entries, metadata=metadata)
    return verdict, named.root


def _brain_entries():
    """One read of this machine's Brain registry, or ``None`` so each folder reports it unreadable."""
    import vault_registry

    try:
        return vault_registry.load_registry_entries()
    except vault_registry.RegistryReadError:
        return None


def execute_discover(context: LauncherContext, request: WorkspaceDiscoverRequest):
    from _bootstrap.file_transaction import FilePlan
    from _bootstrap.workspace_binding import read_workspace_metadata

    coverage, claims = [], {}
    try:
        _, claims, missing = _inventory(FilePlan(), context.current_vault)
        coverage.extend(missing)
    except (OSError, ValueError) as exc:
        coverage.append(str(exc))
    inventory_complete = not coverage
    entries, routers = _brain_entries(), {}
    found, visited = [], set()
    roots = tuple(sorted(set(request.roots), key=str))
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            coverage.append(f"Discovery root is not a readable non-symlink directory: {root}")
            continue
        def traversal_error(exc):
            coverage.append(f"Discovery could not inspect {exc.filename}: {exc.strerror}")
        if root in visited:
            continue
        for directory, dirs, _files in os.walk(root, topdown=True, followlinks=False, onerror=traversal_error):
            folder = Path(directory)
            if folder in visited:
                dirs[:] = []
                continue
            dirs[:] = sorted(name for name in dirs if name not in _PRUNED and not (folder / name).is_symlink())
            visited.add(folder)
            if (folder / ".brain-core/VERSION").is_file():
                dirs[:] = []
                continue
            try:
                metadata = read_workspace_metadata(folder)
                if metadata.source_path is None:
                    continue
                verdict, brain_root = _discovered_verdict(metadata, entries, routers)
                classification = metadata.classification
                linked = classification is not None and classification.linked
                claim = claims.get(str(folder.resolve()))
                status = "registered" if claim else "unregistered" if inventory_complete else "unknown"
                if claim and (brain_root is None or claim[0] != brain_root.resolve()
                              or not linked or claim[1] != classification.slug):
                    status = "conflict"
                details = verdict.details
                found.append(DiscoveredWorkspace(
                    str(folder), status, classification.brain if linked else None,
                    classification.slug if linked else None,
                    classification.source_version if classification is not None else None,
                    classification.compatibility.value if classification is not None else "unsupported",
                    (details.remediation_command or None) if details is not None else None,
                    details.message if details is not None else verdict.guidance or "",
                    WorkspaceVerdict.of(verdict)))
            except (OSError, ValueError, RuntimeError) as exc:
                coverage.append(f"Could not classify workspace at {folder}: {exc}")
                found.append(DiscoveredWorkspace(str(folder), "unknown", None, None, None,
                                                "unsupported", None, str(exc)))
    payload = WorkspaceDiscoverPayload(tuple(str(root) for root in roots), not coverage,
                                       tuple(sorted(found, key=lambda row: row.path)), tuple(coverage))
    warnings = (CommandWarning(WarningCode.FOLLOW_UP_REQUIRED, "; ".join(coverage)),) if coverage else ()
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, payload, warnings=warnings)


def upgrade_owner():
    from .owners import LauncherOwner
    return LauncherOwner(WorkspaceUpgradeRequest, WorkspaceUpgradePayload,
                         "_launcher.workspace:upgrade", execute_upgrade)


def discover_owner():
    from .owners import LauncherOwner
    return LauncherOwner(WorkspaceDiscoverRequest, WorkspaceDiscoverPayload,
                         "_launcher.workspace:discover", execute_discover)


def invoke_upgrade_phase(context, *, dry_run=False, source_core=None):
    """Admit and receipt the post-runtime phase as its own local invocation."""
    from dataclasses import replace
    from .adapter import project_launcher_result
    from .invocation import LauncherInvocation
    from .owners import LAUNCHER_OWNERS, LauncherOwners, LauncherOwner
    from launcher_catalogue import LAUNCHER_CATALOGUE

    child = replace(context, invocation_id=context.invocation_id + "-workspaces", dry_run=dry_run)
    owners = LAUNCHER_OWNERS
    if dry_run and source_core is not None:
        # Preview the contract that runtime provisioning will make available.
        owners = LauncherOwners(tuple(LauncherOwner(
            row.request_type, row.result_type, row.owner_ref,
            lambda ctx, req: execute_upgrade(ctx, req, contract_override=source_core),
        ) if row.command_id == WorkspaceUpgradeRequest.COMMAND_ID else row for row in owners.entries))
    result = LauncherInvocation(child, LAUNCHER_CATALOGUE, owners).invoke(WorkspaceUpgradeRequest(UpgradeScope.BRAIN))
    envelope = project_launcher_result(result).structured_content
    complete = isinstance(result, Ok) and result.result.complete
    progress = result.result if isinstance(result, Ok) else getattr(result.error.details, "progress", None)
    refused = [refused_folder(row) for row in progress.folders if row.status == "blocked"] if progress else []
    coverage = list(progress.coverage) if progress else []
    summary = refused_summary(refused, coverage)
    return {"outcome": "planned" if dry_run and complete else "ok" if complete else "partial",
            "invocation_id": child.invocation_id, "result": envelope,
            "refused": refused[:REFUSED_FOLDER_LIMIT], "refused_count": len(refused), "coverage": coverage,
            "message": "Workspace metadata compatibility phase completed." if complete else
                       "Workspace metadata needs follow-up. " + summary +
                       " Review refusals before retrying the pinned workspace upgrade command; "
                       "then rerun brain upgrade to resume reconciliation."}


# A phase summary names at most this many refused folders; the child receipt holds every row.
REFUSED_FOLDER_LIMIT = 8
_REFUSED_FALLBACK = "Blocked; review folder availability and metadata in the child receipt."


def refused_folder(row) -> dict:
    """One refused folder as an upgrade phase reports it: its path, bounded guidance, reason and fix command."""
    return {"path": row.path[:400], "guidance": (row.guidance or _REFUSED_FALLBACK)[:900],
            "reason": row.reason, "command": row.command}


def refused_summary(refused, coverage=(), *, total=None) -> str:
    """The bounded text naming refused folders, then any coverage gap, as an upgrade phase reports them."""
    total = len(refused) if total is None else total
    parts = [f"{row['path']}: {row['guidance']}" for row in refused[:REFUSED_FOLDER_LIMIT]]
    if total > REFUSED_FOLDER_LIMIT:
        parts.append(f"{total - REFUSED_FOLDER_LIMIT} further blocked folders; inspect the child receipt.")
    parts.extend(str(item)[:900] for item in list(coverage)[:REFUSED_FOLDER_LIMIT])
    return "; ".join(parts)
