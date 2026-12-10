"""Workspace identity, membership and policy rules shared by domain owners."""

from enum import Enum
from typing import TYPE_CHECKING, NamedTuple

from _workspace_contract import WorkspacePolicy

from ._slugs import validate_key

if TYPE_CHECKING:
    from _bootstrap.workspace_schema import ManifestClassification, WorkspaceSchemaError


class BindingState(str, Enum):
    """How a workspace manifest's link stands against the selected Brain and its router."""

    UNCONFIGURED = "unconfigured"
    VALID = "valid"
    TERMINAL_INACTIVE = "terminal_inactive"
    CONFIGURED_INVALID = "configured_invalid"
    # The compiled router could not be read, so a selected folder could not be classified at all.
    UNCLASSIFIED = "unclassified"


class InvalidBindingCause(str, Enum):
    """Why a ``CONFIGURED_INVALID`` binding failed; each value is a refusal's ``details.reason`` code.

    Members follow the check order: metadata, the Brain, the hub, hub policy
    and local defaults, registration, then the current schema.
    ``ROUTER_UNAVAILABLE`` precedes them all: it is the cause of an
    ``UNCLASSIFIED`` verdict, reached before any check can run.
    """

    ROUTER_UNAVAILABLE = "router_unavailable"
    MANIFEST_UNREADABLE = "manifest_unreadable"
    MALFORMED_MANIFEST = "malformed_manifest"
    MALFORMED_BINDING = "malformed_binding"
    INVALID_VERSION = "invalid_version"
    FUTURE_VERSION = "future_version"
    UNBOUND = "unbound"
    BRAIN_UNREGISTERED = "brain_unregistered"
    BRAIN_STALE = "brain_stale"
    BRAIN_MISMATCH = "brain_mismatch"
    VAULT_REGISTRY_UNREADABLE = "vault_registry_unreadable"
    HUB_MISSING = "hub_missing"
    HUB_INVALID = "hub_invalid"
    HUB_INACTIVE = "hub_inactive"
    HUB_POLICY_INVALID = "hub_policy_invalid"
    LOCAL_DEFAULTS_INVALID = "local_defaults_invalid"
    UNREGISTERED = "unregistered"
    REGISTRATION_MISMATCH = "registration_mismatch"
    CLAIMED_ELSEWHERE = "claimed_elsewhere"
    CLAIMS_INCOMPLETE = "claims_incomplete"
    WORKSPACE_REGISTRY_INVALID = "workspace_registry_invalid"
    WORKSPACE_REGISTRY_UNREADABLE = "workspace_registry_unreadable"
    UPGRADE_REQUIRED = "upgrade_required"


class MetadataFailure(str, Enum):
    """Why a folder's manifest could not be read at all."""

    UNREADABLE = "unreadable"
    MALFORMED = "malformed"


class BrainRow(str, Enum):
    """What this machine's vault registry holds for the Brain ID a manifest names."""

    LIVE_AT_SELECTED = "live_at_selected"
    NONE = "none"
    LIVE_ELSEWHERE = "live_elsewhere"
    STALE = "stale"
    NOT_LOCAL = "not_local"
    UNREADABLE = "unreadable"


class WorkspaceRegistryState(str, Enum):
    """Whether the selected Brain's workspace registry can be read, and whether every row in it is usable."""

    HEALTHY = "healthy"
    INVALID_ROWS = "invalid_rows"
    UNPARSEABLE = "unparseable"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    UNREADABLE = "unreadable"


class MetadataObservation(NamedTuple):
    """One typed read of a folder's manifest: its mapping, or why it has none, and its schema verdict."""

    data: dict | None
    failure: MetadataFailure | None
    classification: "ManifestClassification | None"
    schema_error: "WorkspaceSchemaError | None"


class BrainObservation(NamedTuple):
    """The manifest's Brain ID row and the selected Brain's own ID, from one vault-registry read."""

    row: BrainRow
    selected_id: str | None


class HubObservation(NamedTuple):
    """Filesystem facts about the declared hub the router alone cannot show.

    ``file_present`` answers for an indexed hub. Only when the identity index
    has no hub are the archive and the hub files searched: ``archived`` and
    ``nonstandard`` find the key, and ``blocked`` says some file could not be
    read, so it may hold the key.
    """

    file_present: bool | None = None
    archived: bool = False
    nonstandard: bool = False
    blocked: bool = False


class RegistrationObservation(NamedTuple):
    """The selected Brain's registry for this folder, from one inspection, and other Brains' claims.

    ``claims_incomplete`` says another registered Brain could not be read for
    claims as strictly as ``register`` reads it.
    """

    condition: WorkspaceRegistryState
    recorded_key: str | None
    embedded: bool
    claimed: bool
    claims_incomplete: bool = False


class BindingObservation(NamedTuple):
    """Everything the classifier reads besides the router; the caller makes every read."""

    metadata: MetadataObservation
    explicit: bool
    brain: BrainObservation | None
    hub: HubObservation | None
    registration: RegistrationObservation | None


class WorkspaceBinding(NamedTuple):
    """The classifier's verdict: state, the canonical hub once known, and for an invalid binding its cause,
    the failing manifest keys or hub fields in check order, and the facets its builder needs."""

    state: BindingState
    reference: str | None
    cause: InvalidBindingCause | None = None
    fields: tuple[str, ...] = ()
    facets: frozenset = frozenset()

    @property
    def field(self):
        """The first failing field in check order, or ``None``."""
        return self.fields[0] if self.fields else None


class BindingFacet(str, Enum):
    """Refines a cause for its builder; never changes the reason."""

    STALE_ROUTER = "stale_router"
    ARCHIVED = "archived"
    NONSTANDARD = "nonstandard"
    BLOCKED = "blocked"


class OwnershipRuleError(ValueError):
    """An ownership edge broke one named rule; ``cause`` is the rule, for checks that declare it."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(message)
        self.cause = cause


def reject_workspace_membership_changes(changes):
    """Membership is written only by creation context or explicit reassignment."""
    if changes and "workspace" in changes:
        raise ValueError("workspace is handler-owned; use workspace_context for creation or explicit workspace reassignment")


def reject_shared_policy_changes(type_name, changes):
    """Keep workspace policy writes behind their validation and index owner."""
    if type_name == "living/workspace" and changes:
        for field in ("default_parent", "default_tags"):
            if field in changes:
                raise ValueError(f"{field} is handler-owned; use workspace.update-policy")


def update_metadata_links(existing, updates, *, clear=False):
    """Edit descriptive links while preserving the setup-owned workspace binding."""
    if not isinstance(existing, dict):
        raise ValueError("Workspace links must be a mapping")
    if any(name.strip() == "workspace" for name in updates):
        raise ValueError("links.workspace is handler-owned; use brain workspace register")
    links = dict(existing)
    if clear:
        links = {"workspace": existing["workspace"]} if "workspace" in existing else {}
    links.update(updates)
    return links


def workspace_reference(value, *, bare=False):
    """Validate a workspace reference; bare keys are accepted only at manifest edges."""
    from ._artefacts import normalize_artefact_key
    if bare:
        return "workspace/" + validate_key(value)
    reference = normalize_artefact_key(value)
    if reference is None or not reference.startswith("workspace/"):
        raise ValueError("workspace must reference workspace/{key}")
    return reference


def normalise_tags(value):
    """Validate a policy tag list and preserve its first-occurrence order."""
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(tag, str) or not tag.strip() for tag in value
    ):
        raise ValueError("default tags must be a list of non-empty strings")
    return tuple(dict.fromkeys(tag.strip() for tag in value))


def merge_metadata_tags(existing, incoming):
    """Validate both touched tag lists before merging their normalized values."""
    return tuple(dict.fromkeys(normalise_tags(existing) + normalise_tags(incoming)))


def indexed_workspace_fields(fields):
    """Project index inputs without concealing malformed values from validation."""
    from ._artefacts import normalize_artefact_key
    workspace = fields.get("workspace")
    status = fields.get("status")
    result = {
        "workspace": normalize_artefact_key(workspace) or workspace,
        "status": status.strip() if isinstance(status, str) else status,
    }
    if fields.get("type") == "living/workspace":
        parent = fields.get("default_parent")
        tags = fields.get("default_tags", [])
        try:
            tags = list(normalise_tags(tags))
        except ValueError:
            pass
        result.update(default_parent=normalize_artefact_key(parent) or parent,
                      default_tags=tags)
    return result


def membership(reference, entry):
    """Workspace hubs own their identity even without a stored membership field."""
    explicit = entry.get("workspace")
    if entry.get("type") == "living/workspace":
        own = workspace_reference(reference)
        if explicit is not None and workspace_reference(explicit) != own:
            raise ValueError(f"Workspace hub {own} must be self-scoped")
        return own
    return workspace_reference(explicit) if explicit is not None else None


def validate_ownership(reference, entry, index):
    """Require each ownership edge to be wholly global or in one workspace."""
    from ._artefacts import normalize_artefact_key
    own_workspace = membership(reference, entry)
    parent = entry.get("parent")
    if entry.get("type") == "living/workspace" and parent is not None:
        raise OwnershipRuleError("workspace_parent",
                                 f"Workspace {reference} must not have a structural parent; "
                                 "use default_parent for its optional content parent")
    if not parent:
        return
    parent = normalize_artefact_key(parent)
    if parent not in index:
        raise OwnershipRuleError("parent_missing", f"Missing living parent for {reference}: {entry.get('parent')}")
    if own_workspace != membership(parent, index[parent]):
        raise OwnershipRuleError("workspace_mismatch", f"Parent {parent} and child {reference} must share one workspace")


def is_terminal(router, entry):
    """Use the installed type's lifecycle contract for mutation eligibility."""
    from ._artefacts import resolve_artefact_definition_for_prefix
    definition = resolve_artefact_definition_for_prefix(router, entry["type"].rsplit("/", 1)[-1])
    statuses = ((definition or {}).get("frontmatter") or {}).get("terminal_statuses") or ()
    return entry.get("status") in statuses


def require_workspace(router, reference, *, active=False):
    """Resolve an exact durable identity, optionally requiring mutation eligibility."""
    reference = workspace_reference(reference)
    entry = (router.get("artefact_index") or {}).get(reference)
    if not entry or entry.get("type") != "living/workspace":
        raise ValueError(f"{reference} does not resolve to a living workspace; run brain workspace register to repair the binding")
    membership(reference, entry)
    validate_ownership(reference, entry, router.get("artefact_index", {}))
    if active and is_terminal(router, entry):
        raise ValueError(f"{reference} is terminal/inactive; reactivate it before scoped mutation")
    return entry


def validate_default_parent(router, reference, parent):
    """Resolve a non-terminal living default parent in the selected workspace."""
    from ._artefacts import normalize_artefact_key
    canonical = normalize_artefact_key(parent)
    entry = (router.get("artefact_index") or {}).get(canonical)
    if not canonical or not entry or not str(entry.get("type", "")).startswith("living/"):
        raise ValueError(f"Default parent {parent!r} must resolve to a living artefact")
    if is_terminal(router, entry):
        raise ValueError(f"Default parent {canonical} is terminal/inactive")
    if membership(canonical, entry) != reference:
        raise ValueError(f"Default parent {canonical} must belong to {reference}")
    return canonical


def _policy_keys(local):
    """The parent and tags keys of shared hub policy, or of a folder's local defaults."""
    return ("parent", "tags") if local else ("default_parent", "default_tags")


def workspace_policy(router, reference, fields, *, local=False):
    """Validate shared policy or the local defaults mapping against one identity."""
    if not isinstance(fields, dict):
        raise ValueError("Workspace policy must be a mapping")
    parent_key, tags_key = _policy_keys(local)
    parent = fields.get(parent_key)
    if parent is not None:
        parent = validate_default_parent(router, reference, parent)
    return WorkspacePolicy(parent, normalise_tags(fields.get(tags_key, [])))


def policy_failures(router, reference, fields, *, local=False):
    """Every key of a policy mapping that fails, in check order, without stopping at the first."""
    parent_key, tags_key = _policy_keys(local)
    failures = []
    if fields.get(parent_key) is not None:
        try:
            validate_default_parent(router, reference, fields[parent_key])
        except ValueError:
            failures.append(parent_key)
    try:
        normalise_tags(fields.get(tags_key, []))
    except ValueError:
        failures.append(tags_key)
    return tuple(failures)


def manifest_workspace_reference(manifest):
    """Current canonical slug is the only local workspace identity."""
    from _bootstrap.workspace_schema import classify_workspace_manifest, ManifestCompatibility

    classification = classify_workspace_manifest(manifest)
    if classification.compatibility is not ManifestCompatibility.CURRENT:
        raise ValueError("Workspace metadata requires workspace.upgrade before scoped use")
    if not classification.linked:
        raise ValueError("Workspace is unlinked; run brain workspace register with an explicit slug")
    return workspace_reference(classification.slug, bare=True)


_SCHEMA_CAUSES = {
    "malformed_manifest": InvalidBindingCause.MALFORMED_MANIFEST,
    "malformed_binding": InvalidBindingCause.MALFORMED_BINDING,
    "invalid_version": InvalidBindingCause.INVALID_VERSION,
    "future_version": InvalidBindingCause.FUTURE_VERSION,
}
_UNREADABLE_REGISTRY = frozenset({WorkspaceRegistryState.UNPARSEABLE, WorkspaceRegistryState.UNSUPPORTED_SCHEMA,
                                  WorkspaceRegistryState.UNREADABLE})


def _invalid(cause, reference=None, fields=(), facets=()):
    return WorkspaceBinding(BindingState.CONFIGURED_INVALID, reference, cause, tuple(fields), frozenset(facets))


def _observed(value, kind, step):
    if not isinstance(value, kind):
        raise TypeError(f"the {step} check needs a {kind.__name__}, got {type(value).__name__}")
    return value


def resolve_workspace_binding(router, observed):
    """Classify one folder's binding in check order; the first unmet requirement is the cause.

    The checks are (1) metadata, (2) the Brain, (3) the hub, (4) hub policy and
    local defaults, (5) registration and (6) the current schema. An inactive
    hub looks ahead at step 3: it is valid only on a registered folder with
    current metadata, and then step 4 is not checked. An embedded workspace's
    own folder needs no row, so the workspace registry never affects it. This
    rule makes no reads: ``observed`` carries every fact besides the router.
    """
    if not isinstance(router, dict):
        raise TypeError("the binding classifier needs the compiled router mapping")
    observed = _observed(observed, BindingObservation, "binding")
    metadata = _observed(observed.metadata, MetadataObservation, "metadata")
    from _bootstrap.workspace_schema import ManifestCompatibility, declared_link

    # (1) Metadata, in any supported schema; an outdated schema is not yet a failure.
    if metadata.failure is MetadataFailure.UNREADABLE:
        return _invalid(InvalidBindingCause.MANIFEST_UNREADABLE)
    if metadata.failure is MetadataFailure.MALFORMED:
        return _invalid(InvalidBindingCause.MALFORMED_MANIFEST)
    data = metadata.data
    # Links that are not a mapping cannot be read as unlinked either.
    link = declared_link(data) if data is not None else None
    states_link = link is not None and (link.declared or not isinstance(data.get("links", {}), dict))
    if metadata.schema_error is not None and (states_link or observed.explicit):
        error = metadata.schema_error
        return _invalid(_SCHEMA_CAUSES[error.code], fields=(error.field,) if error.field else ())
    if not states_link:
        # An unlinked folder: global context, unless it was selected explicitly.
        if observed.explicit:
            return _invalid(InvalidBindingCause.UNBOUND)
        return WorkspaceBinding(BindingState.UNCONFIGURED, None)
    classification = metadata.classification

    # (2) The Brain the metadata names, against the selected Brain.
    brain = _observed(observed.brain, BrainObservation, "Brain")
    if brain.row is BrainRow.UNREADABLE:
        return _invalid(InvalidBindingCause.VAULT_REGISTRY_UNREADABLE)
    if brain.row is not BrainRow.LIVE_AT_SELECTED:
        if brain.selected_id is None and brain.row is BrainRow.NONE:
            cause = InvalidBindingCause.BRAIN_UNREGISTERED
        elif brain.selected_id is None and brain.row is BrainRow.STALE:
            cause = InvalidBindingCause.BRAIN_STALE
        else:
            cause = InvalidBindingCause.BRAIN_MISMATCH
        return _invalid(cause, fields=("brain",))

    # (3) The hub: present, a valid workspace identity, and active unless the folder is registered and current.
    reference = workspace_reference(classification.slug, bare=True)
    hub = _observed(observed.hub, HubObservation, "hub")
    registration = _observed(observed.registration, RegistrationObservation, "registration")
    entry = (router.get("artefact_index") or {}).get(reference)
    if entry is None:
        if hub.archived:
            return _invalid(InvalidBindingCause.HUB_INACTIVE, reference, facets=(BindingFacet.ARCHIVED,))
        if hub.nonstandard:
            return _invalid(InvalidBindingCause.HUB_INVALID, reference, facets=(BindingFacet.NONSTANDARD,))
        if hub.blocked:
            return _invalid(InvalidBindingCause.HUB_INVALID, reference, facets=(BindingFacet.BLOCKED,))
        return _invalid(InvalidBindingCause.HUB_MISSING, reference, (link.slug_field,))
    if hub.file_present is False:
        return _invalid(InvalidBindingCause.HUB_MISSING, reference, (link.slug_field,), (BindingFacet.STALE_ROUTER,))
    if entry.get("type") != "living/workspace":
        return _invalid(InvalidBindingCause.HUB_INVALID, reference, ("type",))
    try:
        membership(reference, entry)
    except ValueError:
        return _invalid(InvalidBindingCause.HUB_INVALID, reference, ("workspace",))
    try:
        validate_ownership(reference, entry, router.get("artefact_index", {}))
    except ValueError:
        return _invalid(InvalidBindingCause.HUB_INVALID, reference, ("parent",))
    current = classification.compatibility is ManifestCompatibility.CURRENT
    readable = registration.condition not in _UNREADABLE_REGISTRY
    registered = registration.embedded or (readable and registration.recorded_key == classification.slug)
    if is_terminal(router, entry):
        if registered and current:
            return WorkspaceBinding(BindingState.TERMINAL_INACTIVE, reference)
        return _invalid(InvalidBindingCause.HUB_INACTIVE, reference, ("status",))

    # (4) Hub policy, then local defaults; every failing field, so one fix clears them all.
    shared = policy_failures(router, reference, entry)
    if shared:
        return _invalid(InvalidBindingCause.HUB_POLICY_INVALID, reference, shared)
    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        return _invalid(InvalidBindingCause.LOCAL_DEFAULTS_INVALID, reference, ("defaults",))
    local = policy_failures(router, reference, defaults, local=True)
    if local:
        return _invalid(InvalidBindingCause.LOCAL_DEFAULTS_INVALID, reference,
                        tuple(f"defaults.{name}" for name in local))

    # (5) Registration, then (6) the current schema.
    if registration.embedded:
        cause = None if current else InvalidBindingCause.UPGRADE_REQUIRED
        return _schema_verdict(cause, reference)
    if not readable:
        return _invalid(InvalidBindingCause.WORKSPACE_REGISTRY_UNREADABLE, reference)
    # Claims are observed only for a folder not registered with current metadata; register and upgrade refuse them.
    if registration.claimed:
        return _invalid(InvalidBindingCause.CLAIMED_ELSEWHERE, reference)
    if registered:
        cause = None if current else InvalidBindingCause.UPGRADE_REQUIRED
    elif registration.recorded_key is None:
        cause = InvalidBindingCause.UNREGISTERED
        # Only register needs every other Brain read; upgrade tolerates one it cannot reach.
        if current and registration.claims_incomplete:
            return _invalid(InvalidBindingCause.CLAIMS_INCOMPLETE, reference)
    else:
        cause = InvalidBindingCause.REGISTRATION_MISMATCH
    # Every fix that writes the registry decodes it strictly, so invalid rows elsewhere block it first.
    if cause is not None and registration.condition is WorkspaceRegistryState.INVALID_ROWS:
        return _invalid(InvalidBindingCause.WORKSPACE_REGISTRY_INVALID, reference)
    return _schema_verdict(cause, reference)


def _schema_verdict(cause, reference):
    if cause is None:
        return WorkspaceBinding(BindingState.VALID, reference)
    fields = ("schema_version",) if cause is InvalidBindingCause.UPGRADE_REQUIRED else ()
    return _invalid(cause, reference, fields)


from _workspace_contract import WorkspaceMatch


def canonical_query_workspace(value):
    """Accept only symbolic canonical syntax, independently of target lifecycle."""
    if not isinstance(value, str) or not value.startswith("workspace/"):
        raise ValueError("workspace filter must use canonical workspace/{key} syntax")
    validate_key(value[len("workspace/"):])
    return value


def validate_workspace_query(workspace, workspace_match):
    if workspace is not None:
        canonical_query_workspace(workspace)
    if not isinstance(workspace_match, WorkspaceMatch):
        raise ValueError("workspace_match must use WorkspaceMatch (relevant or primary)")


def workspace_relevance_tags(tags):
    """Extract exact canonical workspace associations from an authored tag list."""
    if not isinstance(tags, (list, tuple)):
        return ()
    references = set()
    for tag in tags:
        try:
            references.add(canonical_query_workspace(tag))
        except ValueError:
            continue
    return tuple(sorted(references))


def workspace_discovery_metadata(fields):
    """Project primary and relevant identities without resolving targets or ownership."""
    def canonical_or_none(value):
        try:
            return canonical_query_workspace(value)
        except ValueError:
            return None

    primary = canonical_or_none(fields.get("workspace"))
    if fields.get("type") == "living/workspace":
        key = fields.get("key")
        primary = canonical_or_none("workspace/" + key) if isinstance(key, str) else primary
    relevant = set(workspace_relevance_tags(fields.get("tags", ())))
    if primary:
        relevant.add(primary)
    return {"primary_workspace": primary, "relevant_workspaces": sorted(relevant)}


def matches_workspace_query(fields, workspace, workspace_match=WorkspaceMatch.RELEVANT):
    if workspace is None:
        return True
    metadata = workspace_discovery_metadata(fields)
    if workspace_match == WorkspaceMatch.PRIMARY:
        return metadata["primary_workspace"] == workspace
    return workspace in metadata["relevant_workspaces"]
