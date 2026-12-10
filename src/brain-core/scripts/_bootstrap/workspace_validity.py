"""Whether a bound folder is a valid workspace of the selected Brain, and what fixes it; launcher-safe.

``resolve_selected_workspace_binding`` makes every read the classifier needs
(the Brain registry once, the hub's file, the workspace registry once, other
Brains' claims), runs the pure classifier in ``_common._workspace`` and turns
its verdict into one details object. The table beside it maps each reason to
one builder, and every command a builder names is rendered by
``recovery_commands.brain_command`` and succeeds from the state it describes.
``resolve_named_brain`` runs the first two checks with no Brain selected, for
the resolution ladder and the launcher's discovery, through the same builders.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from _common._workspace import (BindingFacet, BindingObservation, BindingState, BrainRow, HubObservation,
                                InvalidBindingCause, MetadataObservation, RegistrationObservation,
                                WorkspaceBinding, WorkspaceRegistryState, resolve_workspace_binding)
import vault_registry

from .recovery_commands import brain_command
from .workspace_binding import (BrainFacts, WorkspaceMetadata, observe_brain, read_workspace_metadata,
                                workspace_upgrade_command, workspace_upgrade_guidance)
from .workspace_schema import SCHEMA_VERSION, ManifestCompatibility

# Where a command that would refuse in an invalid folder runs instead.
ELSEWHERE = "the vault or a session with no workspace"

# The verdict states in which every command outside the recovery routes refuses.
REFUSING_STATES = frozenset({BindingState.CONFIGURED_INVALID, BindingState.UNCLASSIFIED})


def run_elsewhere(*words: str, note: str, brain: str | None = None, vault=None, request: dict | None = None) -> str:
    """A manual fix that runs one ``brain`` command from the vault or a session with no workspace.

    The command is rendered by ``brain_command``, the one renderer, and never
    names ``--workspace``: from an invalid folder it would refuse.
    """
    return f"Run {brain_command(*words, brain=brain, vault=vault, request=request)} from {ELSEWHERE}; {note}."


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HubFacts:
    """The hub observation and the files behind it, for the builders to name."""

    observation: HubObservation
    archived_path: str | None = None
    nonstandard: tuple[str, str] | None = None
    blocked: tuple[str, ...] = ()


def _observe_hub(vault_root, router, key) -> HubFacts:
    """Stat an indexed hub; otherwise search the archive, then the hub files, for the key."""
    from _common._router import scan_archived_identity, scan_encoded_identity

    reference = f"workspace/{key}"
    entry = (router.get("artefact_index") or {}).get(reference)
    if entry is not None:
        return HubFacts(HubObservation(file_present=(Path(vault_root) / entry["path"]).is_file()))
    archive = scan_archived_identity(str(vault_root), router, reference)
    if archive.match is not None:
        return HubFacts(HubObservation(archived=True), archived_path=archive.match[0])
    encoded = scan_encoded_identity(str(vault_root), router, reference)
    blocked = tuple(path for path, _error in archive.blocking + encoded.blocking)
    observation = HubObservation(nonstandard=encoded.match is not None, blocked=bool(blocked))
    return HubFacts(observation, nonstandard=encoded.match, blocked=blocked)


@dataclass(frozen=True)
class ClaimGap:
    """Another registered Brain that ``register`` could not read for claims, and why."""

    brain_id: str
    root: Path
    condition: str
    entry: Any = None
    registry_path: Path | None = None


@dataclass(frozen=True)
class RegistrationFacts:
    """The registration observation and the registry, claimant and unread Brain behind it."""

    observation: RegistrationObservation
    registry_path: Path
    detail: str | None = None
    claimant: Path | None = None
    gap: ClaimGap | None = None


def _workspace_registry_state(inspection) -> WorkspaceRegistryState:
    """The classifier's view of one registry inspection; every inspected condition maps explicitly."""
    from _bootstrap.diagnostics import RegistryCondition, UNSUPPORTED_SCHEMA_REASON

    if inspection.condition is RegistryCondition.UNREADABLE and inspection.reason == UNSUPPORTED_SCHEMA_REASON:
        return WorkspaceRegistryState.UNSUPPORTED_SCHEMA
    return {
        RegistryCondition.ABSENT: WorkspaceRegistryState.HEALTHY,
        RegistryCondition.HEALTHY: WorkspaceRegistryState.HEALTHY,
        RegistryCondition.NORMALISABLE: WorkspaceRegistryState.HEALTHY,
        RegistryCondition.INVALID_ROWS: WorkspaceRegistryState.INVALID_ROWS,
        RegistryCondition.UNPARSEABLE: WorkspaceRegistryState.UNPARSEABLE,
        RegistryCondition.UNREADABLE: WorkspaceRegistryState.UNREADABLE,
    }[inspection.condition]


def _observe_claims(vault_root, folder, entries):
    """Other local Brains' rows for ``folder``, read as strictly as ``register`` reads them.

    Returns the first claiming Brain's root, and the first Brain that could not
    be read: a stale or unreachable row, or a workspace registry that is not
    healthy. Brains are taken in ID order, so the next call names the next gap.
    """
    import vault_registry
    import workspace_registry
    from _bootstrap.diagnostics import inspect_registry

    selected = Path(vault_root).resolve()
    canonical = workspace_registry.canonical_path(folder)
    claimant = gap = None
    for brain_id, entry in sorted(entries.items()):
        if entry.kind == vault_registry.TYPE_REMOTE:
            continue
        root = Path(entry.value)
        if entry.kind != vault_registry.TYPE_LOCAL or vault_registry.stale_reason(entry) is not None:
            gap = gap or ClaimGap(brain_id, root, "stale", entry)
            continue
        if root.resolve() == selected:
            continue
        inspection = inspect_registry(root)
        if canonical in inspection.rows:
            claimant = claimant or root
        state = _workspace_registry_state(inspection)
        if state is not WorkspaceRegistryState.HEALTHY:
            gap = gap or ClaimGap(brain_id, root, state.value, registry_path=inspection.path)
    return claimant, gap


def _observe_registration(vault_root, folder, key, *, current, entries) -> RegistrationFacts:
    """One inspection of the selected Brain's workspace registry, and other Brains' claims when they matter.

    Claims are read only for a linked folder that is not registered with
    current metadata, because only its next fix (register or upgrade) reads them.
    """
    import workspace_registry
    from _bootstrap.diagnostics import inspect_registry

    root = Path(vault_root)
    canonical = workspace_registry.canonical_path(folder)
    embedded = (workspace_registry.is_embedded(root, key) and canonical
                == workspace_registry.canonical_path(root / workspace_registry.EMBEDDED_DATA_DIR / key))
    inspection = inspect_registry(root)
    row = inspection.rows.get(canonical)
    recorded = row["slug"] if workspace_registry.row_records(row, folder) else None
    claimant = gap = None
    if not embedded and not (recorded == key and current):
        claimant, gap = _observe_claims(root, folder, entries)
    observation = RegistrationObservation(_workspace_registry_state(inspection), recorded, embedded,
                                          claimant is not None, gap is not None)
    return RegistrationFacts(observation, inspection.path, inspection.message, claimant, gap)


# ---------------------------------------------------------------------------
# The details object
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BindingDetails:
    """One refusal's details: the reason, the failing fields, the runnable fixes or else a manual fix.

    ``manual_fix`` is set exactly when ``next_commands`` is empty. The schema
    versions and ``remediation_command`` keep their released names and types.
    """

    reason: str
    folder: str
    field: str | None
    fields: tuple[str, ...]
    next_commands: tuple[str, ...]
    manual_fix: str | None
    compatibility: str | None
    detected_version: int | None
    supported_version: int
    message: str

    def __post_init__(self):
        if bool(self.next_commands) == (self.manual_fix is not None):
            raise ValueError("binding details name runnable commands or a manual fix, exactly one of the two")

    @property
    def remediation_command(self) -> str:
        """The first next command, or the empty string when no command can fix the state."""
        return self.next_commands[0] if self.next_commands else ""

    @property
    def fix(self) -> str:
        """``Run <first command>``, or the manual fix when no command can fix the state."""
        return f"Run {self.next_commands[0]}" if self.next_commands else self.manual_fix

    def wire(self) -> dict[str, Any]:
        """The details as every refusal and ``session.start`` report them, under their released keys."""
        return {"reason": self.reason, "folder": self.folder, "detected_version": self.detected_version,
                "supported_version": self.supported_version, "remediation_command": self.remediation_command,
                "field": self.field, "fields": self.fields, "next_commands": self.next_commands,
                "manual_fix": self.manual_fix, "compatibility": self.compatibility}


@dataclass(frozen=True)
class SelectedBinding:
    """The classifier's verdict for one folder against the selected Brain, with its details when invalid."""

    binding: WorkspaceBinding
    details: BindingDetails | None = None
    # The one read of the folder's manifest the verdict came from, so its consumers never read it again.
    metadata: WorkspaceMetadata | None = None

    def __post_init__(self):
        if (self.state in REFUSING_STATES) != (self.details is not None):
            raise ValueError("a refusing verdict carries details, and only a refusing verdict does")

    @property
    def state(self) -> BindingState:
        return self.binding.state

    @property
    def refuses(self) -> bool:
        """Whether every command outside the recovery routes refuses in this folder."""
        return self.state in REFUSING_STATES

    @property
    def reference(self) -> str | None:
        return self.binding.reference

    @property
    def cause(self) -> InvalidBindingCause | None:
        return self.binding.cause

    @property
    def guidance(self) -> str | None:
        """The prose for a binding that is not plainly valid or unconfigured."""
        if self.details is not None:
            return self.details.message
        if self.state is BindingState.TERMINAL_INACTIVE:
            return f"Reactivate {self.reference} before scoped mutation."
        return None


@dataclass(frozen=True)
class _Facts:
    """What a builder reads: the verdict and the observations behind it.

    ``vault_root`` is the selected Brain, or ``None`` on the resolution ladder,
    where no Brain is selected yet and only metadata and Brain reasons arise.
    """

    vault_root: Path | None
    metadata: WorkspaceMetadata
    binding: WorkspaceBinding
    brain: BrainFacts | None
    hub: HubFacts | None
    registration: RegistrationFacts | None

    @property
    def folder(self) -> Path:
        return self.metadata.folder

    @property
    def brain_id(self) -> str | None:
        return self.brain.brain_id if self.brain is not None else None

    @property
    def key(self) -> str | None:
        classification = self.metadata.classification
        return classification.slug if classification is not None else None

    @property
    def manifest(self) -> str:
        return str(self.metadata.source_path or self.metadata.manifest_path)


@dataclass(frozen=True)
class _Fix:
    """A builder's answer. ``message`` replaces the composed message where a builder owns its wording."""

    problem: str
    next_commands: tuple[str, ...] = ()
    manual_fix: str | None = None
    message: str | None = None


# ---------------------------------------------------------------------------
# One builder per reason
# ---------------------------------------------------------------------------

def _unreadable_manifest(facts):
    return _Fix(f"The workspace manifest {facts.manifest} cannot be read ({facts.metadata.detail}).",
                manual_fix=f"Restore read access to {facts.manifest}, or remove it; removing it leaves the folder unbound.")


def _malformed(facts):
    error = facts.metadata.schema_error
    detail = facts.metadata.detail if error is None else str(error)
    where = f" at {facts.binding.field}" if facts.binding.field else ""
    return _Fix(f"The workspace manifest {facts.manifest} is malformed{where}: {detail}.",
                manual_fix=(f"Correct or remove {facts.manifest}; no command can rewrite metadata it cannot parse, "
                            "and removing it leaves the folder unbound."))


def _future_version(facts):
    from _bootstrap.workspace_schema import SCHEMA_VERSION

    detected = facts.metadata.data.get("schema_version")
    return _Fix(f"The workspace manifest {facts.manifest} has schema {detected}, written by a newer Core; "
                f"this Core supports schema {SCHEMA_VERSION}.",
                manual_fix="Install a Brain CLI whose Core supports that schema, then run brain upgrade.")


def _unbound(facts):
    return _Fix(f"The selected folder {facts.folder} has no workspace binding.",
                manual_fix=("Binding needs a workspace key you choose: run brain workspace register with an existing "
                            "workspace's key, or brain workspace create first."))


def _brain_unregistered(facts):
    import vault_registry

    if facts.vault_root is None:
        # The ladder: no Brain is selected, so no command can name the vault to register.
        return _Fix(f"The folder {facts.folder} names Brain ID {facts.brain_id!r}, which has no row on this machine.",
                    manual_fix=(f"Register the Brain this folder belongs to under that ID: run "
                                f"{vault_registry.register_guidance('<its vault folder>', brain_id=facts.brain_id)} "
                                "giving that Brain's folder as vault_root."))
    return _Fix(f"The selected Brain at {facts.vault_root} is not registered on this machine, and Brain ID "
                f"{facts.brain_id!r}, which the folder names, has no row.",
                (vault_registry.register_guidance(facts.vault_root, brain_id=facts.brain_id),))


def _stale_recovery(entry, entries, refusals=None):
    """A stale row's recovery and, when it is the machine-wide removal, a sentence saying so.

    ``refusals`` is ``vault_registry.REMOVAL_UNCHECKED`` from a caller that cannot
    analyse removals: no command is then known to succeed.
    """
    import vault_registry

    if refusals is vault_registry.REMOVAL_UNCHECKED:
        return None, ""
    refusals = vault_registry.prune_refusals(entries) if refusals is None else refusals
    command = vault_registry.stale_guidance(entry, entries, refusals)
    # stale_guidance names brain registry remove-stale exactly when nothing refuses it.
    effect = " It removes every stale Brain row on this machine." if command is not None and not refusals else ""
    return command, effect


def _brain_stale(facts):
    command, effect = _stale_recovery(facts.brain.stale_entry, facts.brain.entries, facts.brain.stale_refusals)
    if command is None:
        return _Fix(f"Brain ID {facts.brain_id!r}, which the folder names, has a stale row.",
                    manual_fix=facts.brain.detail)
    # The stale-row explanation already names its recovery; the message adds only its whole effect.
    return _Fix("", (command,), message=f"{facts.brain.detail}.{effect}")


def _brain_mismatch(facts):
    from _common._workspace import BrainRow

    row = facts.brain.observation.row
    if facts.vault_root is None:
        # The ladder reaches this only for a row that is not a local Brain.
        return _Fix(f"The folder {facts.folder} names Brain {facts.brain_id!r}, which is not a local Brain on this "
                    "machine.", manual_fix="Remove the folder's metadata and register the folder with a local Brain.")
    problem = f"The folder names Brain {facts.brain_id!r}, which is not the selected Brain at {facts.vault_root}."
    if row is BrainRow.LIVE_ELSEWHERE:
        return _Fix(problem, manual_fix=f"Select Brain {facts.brain_id!r} at {facts.brain.path} for this folder.")
    if row is BrainRow.NOT_LOCAL:
        return _Fix(problem, manual_fix=(f"Brain {facts.brain_id!r} is not a local Brain on this machine; remove "
                                         "the folder's metadata and register the folder with the selected Brain."))
    return _Fix(problem, manual_fix=("Remove the folder's metadata and register the folder with the selected Brain, "
                                     f"or register Brain {facts.brain_id!r} on this machine."))


def _unreadable_vault_registry_fix(detail) -> _Fix:
    return _Fix(f"This machine's Brain registry cannot be read ({detail}).",
                manual_fix=f"Restore read access to {vault_registry.registry_path()}.")


def _vault_registry_unreadable(facts):
    return _unreadable_vault_registry_fix(facts.brain.detail)


def _hub_missing(facts):
    reference = facts.binding.reference
    if BindingFacet.STALE_ROUTER in facts.binding.facets:
        return _Fix(f"The router still lists {reference}, but its hub file is gone; refresh the router first.",
                    (brain_command("runtime", "refresh-router", brain=facts.brain_id),))
    return _Fix(f"Workspace hub {reference} does not exist in the selected Brain.",
                (brain_command("workspace", "create", brain=facts.brain_id, request={"key": facts.key}),))


def _hub_invalid(facts):
    reference = facts.binding.reference
    facets = facts.binding.facets
    if BindingFacet.NONSTANDARD in facets:
        path, code = facts.hub.nonstandard
        problem = f"Workspace hub {reference} is the non-standard file {path} ({code}), which the identity index omits."
        return _Fix(problem, manual_fix=run_elsewhere("vault", "repair-text", brain=facts.brain_id,
                                                      request={"paths": [path]}, note="it writes Brain content"))
    if BindingFacet.BLOCKED in facets:
        paths = ", ".join(facts.hub.blocked)
        return _Fix(f"No hub for {reference} is in the identity index, and {paths} cannot be read; any of them "
                    "might hold a workspace's key, so they block creating or identifying any workspace.",
                    manual_fix=f"Repair or remove {paths} from the vault, then retry.")
    return _Fix(f"Workspace hub {reference} is not a valid workspace identity at its {facts.binding.field} field.",
                manual_fix=("Repairing a hub's identity is a separate explicit operation, made from the vault or a "
                            "session with no workspace."))


def _hub_inactive(facts):
    reference = facts.binding.reference
    if BindingFacet.ARCHIVED in facts.binding.facets:
        return _Fix(f"Workspace hub {reference} is archived at {facts.hub.archived_path}.",
                    manual_fix=("Unarchiving the hub is a lifecycle choice made from the vault or a session with no "
                                "workspace; the next call then names the next fix."))
    return _Fix(f"Workspace hub {reference} is inactive, and this folder is not both registered and current.",
                manual_fix=("Reactivating the hub is a lifecycle choice made from the vault or a session with no "
                            "workspace; the next call then names the next fix."))


def _hub_policy_invalid(facts):
    fields = facts.binding.fields
    request = {"workspace": facts.binding.reference}
    if "default_parent" in fields:
        request["clear_parent"] = True
    if "default_tags" in fields:
        request["default_tags"] = []
    return _Fix(f"Workspace hub {facts.binding.reference} has invalid shared policy ({', '.join(fields)}); the command "
                "clears exactly those fields, and setting a valid value instead is your choice.",
                (brain_command("workspace", "update-policy", brain=facts.brain_id, request=request),))


def _local_defaults_invalid(facts):
    fields = facts.binding.fields
    if fields == ("defaults",):
        return _Fix(f"Local defaults in {facts.manifest} are not a mapping.",
                    manual_fix=f"Correct the defaults mapping in {facts.manifest}.")
    request = {}
    if "defaults.parent" in fields:
        request["clear_parent"] = True
    if "defaults.tags" in fields:
        request["clear_tags"] = True
    return _Fix(f"Local defaults in {facts.manifest} are invalid ({', '.join(fields)}); the command clears exactly "
                "those fields, and setting a valid value instead is your choice.",
                (brain_command("workspace", "update-metadata", brain=facts.brain_id, workspace=facts.folder,
                               request=request),))


def _unregistered(facts):
    problem = f"The selected Brain's workspace registry has no row for {facts.key} at {facts.folder}."
    if facts.metadata.classification.compatibility is ManifestCompatibility.LEGACY:
        # register refuses outdated linked metadata; upgrade migrates it and writes the row together.
        return _Fix(problem, (workspace_upgrade_command(facts.folder, facts.metadata.data),))
    return _Fix(problem, (brain_command("workspace", "register", brain=facts.brain_id, workspace=facts.folder,
                                        request={"slug": facts.key}),))


def _registration_mismatch(facts):
    recorded = facts.registration.observation.recorded_key
    return _Fix(f"The selected Brain's workspace registry records {facts.folder} for {recorded}, not {facts.key}; "
                "unregistering removes that row and leaves the metadata in place.",
                (brain_command("workspace", "unregister", brain=facts.brain_id, workspace=facts.folder),))


def _claimed_elsewhere(facts):
    claimant = facts.registration.claimant
    return _Fix(f"The Brain at {claimant} has a workspace registry row for {facts.folder}.",
                (brain_command("workspace", "unregister", vault=claimant, workspace=facts.folder),))


def _claims_incomplete(facts):
    gap = facts.registration.gap
    problem = (f"Registering checks every registered Brain for a claim on {facts.folder}, and Brain "
               f"{gap.brain_id!r} at {gap.root} cannot be read")
    if gap.condition == "stale":
        command, effect = _stale_recovery(gap.entry, facts.brain.entries)
        if command is None:
            return _Fix(f"{problem}: its row is stale.", manual_fix=f"Recover Brain {gap.brain_id!r}'s row by hand.")
        return _Fix(f"{problem}: its row is stale.{effect}", (command,))
    if gap.condition == WorkspaceRegistryState.INVALID_ROWS.value:
        return _Fix(f"{problem}: its workspace registry has invalid rows; the repair keeps every usable row.",
                    (brain_command("workspace", "repair-registry", vault=gap.root),))
    return _Fix(f"{problem}: its workspace registry {gap.registry_path} is {gap.condition.replace('_', ' ')}.",
                manual_fix=f"Restore {gap.registry_path} from the Brain at {gap.root}.")


def _workspace_registry_invalid(facts):
    return _Fix(f"The selected Brain's workspace registry {facts.registration.registry_path} has invalid rows, and "
                "every registry writer refuses on them; the repair keeps every usable row.",
                (brain_command("workspace", "repair-registry", brain=facts.brain_id),))


def _workspace_registry_unreadable(facts):
    path = facts.registration.registry_path
    state = facts.registration.observation.condition
    if state is WorkspaceRegistryState.UNPARSEABLE:
        return _Fix(f"The selected Brain's workspace registry {path} cannot be parsed. The rebuild discards every row, "
                    "so every linked folder must register again; it keeps the file as a backup.",
                    (brain_command("workspace", "repair-registry", brain=facts.brain_id,
                                   request={"allow_row_loss": True}),))
    if state is WorkspaceRegistryState.UNSUPPORTED_SCHEMA:
        return _Fix(f"The selected Brain's workspace registry {path} has an unsupported schema.",
                    manual_fix="Use a compatible Brain runtime; never rebuild or downgrade the registry.")
    return _Fix(f"The selected Brain's workspace registry {path} cannot be read ({facts.registration.detail}).",
                manual_fix=f"Restore read access to {path}.")


def _upgrade_required(facts):
    # Older CLIs recognise this wording in a Brain's refusal (cli/_local_cli/execution.py); the
    # composition refusal that carries it lands with the typed refusal.
    manifest = facts.metadata.data
    return _Fix("", (workspace_upgrade_command(facts.folder, manifest),),
                message=workspace_upgrade_guidance(facts.folder, manifest))


BUILDERS: dict[InvalidBindingCause, Callable[[_Facts], _Fix]] = {
    InvalidBindingCause.MANIFEST_UNREADABLE: _unreadable_manifest,
    InvalidBindingCause.MALFORMED_MANIFEST: _malformed,
    InvalidBindingCause.MALFORMED_BINDING: _malformed,
    InvalidBindingCause.INVALID_VERSION: _malformed,
    InvalidBindingCause.FUTURE_VERSION: _future_version,
    InvalidBindingCause.UNBOUND: _unbound,
    InvalidBindingCause.BRAIN_UNREGISTERED: _brain_unregistered,
    InvalidBindingCause.BRAIN_STALE: _brain_stale,
    InvalidBindingCause.BRAIN_MISMATCH: _brain_mismatch,
    InvalidBindingCause.VAULT_REGISTRY_UNREADABLE: _vault_registry_unreadable,
    InvalidBindingCause.HUB_MISSING: _hub_missing,
    InvalidBindingCause.HUB_INVALID: _hub_invalid,
    InvalidBindingCause.HUB_INACTIVE: _hub_inactive,
    InvalidBindingCause.HUB_POLICY_INVALID: _hub_policy_invalid,
    InvalidBindingCause.LOCAL_DEFAULTS_INVALID: _local_defaults_invalid,
    InvalidBindingCause.UNREGISTERED: _unregistered,
    InvalidBindingCause.REGISTRATION_MISMATCH: _registration_mismatch,
    InvalidBindingCause.CLAIMED_ELSEWHERE: _claimed_elsewhere,
    InvalidBindingCause.CLAIMS_INCOMPLETE: _claims_incomplete,
    InvalidBindingCause.WORKSPACE_REGISTRY_INVALID: _workspace_registry_invalid,
    InvalidBindingCause.WORKSPACE_REGISTRY_UNREADABLE: _workspace_registry_unreadable,
    InvalidBindingCause.UPGRADE_REQUIRED: _upgrade_required,
}


def _assemble(cause, folder, metadata, fix: _Fix, fields=()) -> BindingDetails:
    """One details object from a builder's answer and the manifest read, when there was one."""
    message = fix.message or (f"{fix.problem} Run {fix.next_commands[0]}." if fix.next_commands
                              else f"{fix.problem} {fix.manual_fix}")
    classification = metadata.classification if metadata is not None else None
    data = metadata.data if metadata is not None else None
    detected = data.get("schema_version") if data is not None else None
    return BindingDetails(
        cause.value, str(folder), fields[0] if fields else None, tuple(fields), fix.next_commands, fix.manual_fix,
        classification.compatibility.value if classification is not None else None,
        detected if type(detected) is int else None, SCHEMA_VERSION, message)


def _details(facts: _Facts) -> BindingDetails:
    binding = facts.binding
    return _assemble(binding.cause, facts.folder, facts.metadata, BUILDERS[binding.cause](facts), binding.fields)


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------

def resolve_selected_workspace_binding(vault_root, router, metadata: WorkspaceMetadata | None, *,
                                       explicit: bool, entries: dict | None = None) -> SelectedBinding:
    """Classify the folder ``metadata`` was read from against the selected Brain at ``vault_root``.

    ``explicit`` says the folder was selected explicitly, so a folder with no
    binding is ``unbound`` rather than global context. Reads are made only for
    the checks the metadata reaches: the Brain registry once it names a valid
    Brain, then the hub and the workspace registry once that Brain is selected.
    ``entries`` reuses the caller's read of this machine's Brain registry.
    """
    if metadata is None:
        observed = BindingObservation(MetadataObservation(None, None, None, None), explicit, None, None, None)
        return SelectedBinding(resolve_workspace_binding(router, observed))
    classification = metadata.classification
    brain = hub = registration = None
    if classification is not None and classification.linked:
        brain = observe_brain(vault_root, classification.brain, entries=entries)
        if brain.observation.row is BrainRow.LIVE_AT_SELECTED:
            hub = _observe_hub(vault_root, router, classification.slug)
            registration = _observe_registration(
                vault_root, metadata.folder, classification.slug,
                current=classification.compatibility is ManifestCompatibility.CURRENT, entries=brain.entries)
    observed = BindingObservation(metadata.observation, explicit,
                                  brain.observation if brain else None,
                                  hub.observation if hub else None,
                                  registration.observation if registration else None)
    binding = resolve_workspace_binding(router, observed)
    if binding.state is not BindingState.CONFIGURED_INVALID:
        return SelectedBinding(binding, metadata=metadata)
    facts = _Facts(Path(vault_root), metadata, binding, brain, hub, registration)
    return SelectedBinding(binding, _details(facts), metadata)


@dataclass(frozen=True)
class NamedBrain:
    """The resolution ladder's view of one folder, before any Brain is selected.

    ``root`` is the live Brain the manifest names. Otherwise ``refusal`` is the
    first unmet requirement of the metadata and Brain checks, with its details
    from the same builders composition uses, and ``unlinked`` says the folder
    states no link (its refusal, for an explicitly selected folder, is
    ``unbound`` or an unusable schema).
    """

    metadata: WorkspaceMetadata
    root: Path | None = None
    refusal: SelectedBinding | None = None
    unlinked: bool = False


def _stated_brain_id(metadata: WorkspaceMetadata) -> str | None:
    """The valid Brain ID the manifest states, in any supported schema, whether or not the rest is usable."""
    from .workspace_schema import declared_link

    data = metadata.data
    if metadata.failure is not None or not isinstance(data, dict):
        return None
    brain = declared_link(data).brain
    return brain if vault_registry.is_valid_brain_id(brain) else None


def resolve_named_brain(metadata: WorkspaceMetadata, *, explicit: bool, entries: dict | None = None,
                        stale_refusals=None) -> NamedBrain:
    """Checks 1 and 2 with no Brain selected: the live root of the Brain a folder names, or why none resolves.

    A folder whose named Brain is live resolves, whatever else is wrong with
    its metadata: composition reports that, in check order, against the Brain
    it resolved to. Only when no Brain resolves does the classifier's first
    unmet requirement become the ladder's refusal, so a malformed binding is
    reported before the Brain it fails to name. ``stale_refusals`` is
    ``vault_registry.REMOVAL_UNCHECKED`` from a caller that cannot analyse
    stale-row removals.
    """
    brain = None
    brain_id = _stated_brain_id(metadata)
    if brain_id is not None:
        brain = observe_brain(None, brain_id, entries=entries, stale_refusals=stale_refusals)
        if brain.observation.row is BrainRow.LIVE_ELSEWHERE:
            return NamedBrain(metadata, root=Path(brain.path))

    def classify(selected):
        observed = BindingObservation(metadata.observation, selected,
                                      brain.observation if brain is not None else None, None, None)
        # Checks 1 and 2 read no router.
        return resolve_workspace_binding({}, observed)

    binding = classify(False)
    unlinked = binding.state is BindingState.UNCONFIGURED
    if unlinked and explicit:
        binding = classify(True)
    if binding.state is BindingState.UNCONFIGURED:
        return NamedBrain(metadata, unlinked=True)
    facts = _Facts(None, metadata, binding, brain, None, None)
    return NamedBrain(metadata, refusal=SelectedBinding(binding, _details(facts), metadata), unlinked=unlinked)


def classify_selected_folder(vault_root, folder, router, *, entries: dict | None = None,
                             metadata: WorkspaceMetadata | None = None) -> SelectedBinding | None:
    """One invocation's verdict for the folder it selected; ``None`` means no folder was selected.

    The vault itself is the Brain's global context, so selecting it selects no
    folder. A selected folder is selected explicitly, so a folder with no
    binding is ``unbound``. A router that cannot be read leaves the folder
    unclassified (``router`` is the loader's ``{"error": ...}``), and
    ``entries`` reuses the caller's read of this machine's Brain registry.
    ``metadata`` reuses the caller's one read of the folder's manifest.
    """
    if folder is None or Path(folder).resolve() == Path(vault_root).resolve():
        return None
    metadata = metadata if metadata is not None else read_workspace_metadata(Path(folder))
    if "error" in router:
        return _router_unavailable(vault_root, metadata, router["error"])
    return resolve_selected_workspace_binding(vault_root, router, metadata, explicit=True, entries=entries)


def _router_unavailable(vault_root, metadata: WorkspaceMetadata, detail) -> SelectedBinding:
    """The unclassified verdict: no check can run without the router, and refreshing it is the fix."""
    command = brain_command("runtime", "refresh-router", vault=vault_root)
    fix = _Fix(f"The compiled router cannot be read ({detail}), so the selected folder {metadata.folder} "
               "cannot be classified.", (command,))
    binding = WorkspaceBinding(BindingState.UNCLASSIFIED, None, InvalidBindingCause.ROUTER_UNAVAILABLE)
    return SelectedBinding(binding, _assemble(binding.cause, metadata.folder, metadata, fix), metadata)


def unreadable_vault_registry_verdict(vault_root, folder, error) -> SelectedBinding:
    """The verdict when this machine's Brain registry cannot be read, before any folder can be classified.

    Composition needs the selected Brain's ID before it reaches the folder, so
    every command refuses with this reason, recovery routes included.
    """
    binding = WorkspaceBinding(BindingState.CONFIGURED_INVALID, None, InvalidBindingCause.VAULT_REGISTRY_UNREADABLE)
    target = Path(folder if folder is not None else vault_root)
    return SelectedBinding(binding, _assemble(binding.cause, target, None, _unreadable_vault_registry_fix(error)))
