"""Launcher-safe helpers for workspace-owned Brain binding."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import io
import os
import re
import unicodedata
from typing import Any

from _common._filesystem import safe_write
from _common._vault import is_brain_vault
from _common._slugs import is_valid_key
from _common._yaml import YamlError, dump_mapping_text, load_mapping_file, load_mapping_text
from _common._workspace import BrainObservation, BrainRow, MetadataFailure, MetadataObservation
from _bootstrap.workspace_schema import ManifestClassification, WorkspaceSchemaError, classify_workspace_manifest
import vault_registry


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

WORKSPACE_MANIFEST_REL = os.path.join(".brain", "local", "workspace.yaml")
WORKSPACE_MANIFEST_LEGACY_REL = os.path.join(".brain", "workspace.yaml")

WORKSPACE_REASON_ALREADY_BOUND = "already_bound"
WORKSPACE_ERROR_INVALID_BINDING = "invalid_binding"
WORKSPACE_ERROR_FILESYSTEM_ACCESS = "filesystem_access"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class WorkspaceBindingError(RuntimeError):
    """Raised when workspace binding state cannot be converged safely.

    ``rung`` names the resolution-ladder rung that failed (a ``BrainTarget.source``
    value, or ``RUNG_UNRESOLVED``), and is None outside ``resolve_brain_target``.
    """

    def __init__(self, message: str, *, code: str = WORKSPACE_ERROR_INVALID_BINDING,
                 rung: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.rung = rung


# ---------------------------------------------------------------------------
# Manifest-state dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WorkspaceManifestState:
    """Resolved workspace manifest state for one target directory."""

    target_dir: Path
    manifest_path: Path
    legacy_path: Path
    source_path: Path | None
    data: dict[str, Any] | None


@dataclass(frozen=True)
class WorkspaceManifestWrite:
    """Result of writing canonical workspace manifest content."""

    manifest_path: Path
    status: str
    message: str
    migrated_legacy: bool


# ---------------------------------------------------------------------------
# Resolution ladder — BrainTarget + resolve_brain_target
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BrainTarget:
    """Resolved Brain target produced by the unified resolution ladder.

    Fields
    ------
    vault_root:
        Absolute path to the resolved vault root (str, not Path, for env compat).
    workspace_dir:
        Absolute path to the bound workspace directory when the resolution came
        from a workspace binding, else None.
    source:
        Short tag identifying which rung resolved the target.  One of:
        'workspace_env' | 'vault_self' | 'workspace_binding' |
        'vault_root_env' | 'registry_default'.
    """

    vault_root: str
    workspace_dir: str | None
    source: str


# The ladder's rungs, in order; ``BrainTarget.source`` names the one that resolved a Brain
# (``vault_self`` is the first rung's short-circuit) and ``WorkspaceBindingError.rung`` the one that failed.
RUNG_VAULT_SELF = "vault_self"
RUNG_WORKSPACE_ENV = "workspace_env"
RUNG_WORKSPACE_BINDING = "workspace_binding"
RUNG_VAULT_ROOT_ENV = "vault_root_env"
RUNG_REGISTRY_DEFAULT = "registry_default"
# The ladder's last rung: nothing resolved a Brain.
RUNG_UNRESOLVED = "unresolved"
# The rungs no caller asserted: the machine default and nothing at all.
MACHINE_FALLBACK_RUNGS = frozenset({RUNG_REGISTRY_DEFAULT, RUNG_UNRESOLVED})


@contextmanager
def _rung(name: str):
    """Attribute a resolution failure raised inside one ladder rung to that rung."""
    try:
        yield
    except WorkspaceBindingError as exc:
        if exc.rung is None:
            exc.rung = name
        raise


# Binding-state constants used by the classifier helper.
_STATE_VALID = "valid"
_STATE_STALE = "stale"
_STATE_MISSING = "missing"


def _classify_workspace_binding(ws_dir: Path) -> tuple[str, Path | None, str | None]:
    """Classify a workspace directory's Brain binding state.

    Returns a ``(state, vault, brain_id)`` tuple where ``state`` is one of the
    ``_STATE_*`` constants and ``brain_id`` is the declared id when present — so
    callers need not re-read the manifest to build the stale-binding message.

    Classification is based solely on the presence/resolvability of the
    ``brain`` key — the ``slug`` key is not required here.  This avoids
    conflating "no brain key" with "missing slug" in resolution paths.

    Args:
        ws_dir: The workspace directory to classify.

    Returns:
        - ``(_STATE_VALID, <vault_path>, <brain_id>)`` — brain key present and
          resolves to a live vault root.
        - ``(_STATE_STALE, None, <brain_id>)`` — brain key present but cannot be
          resolved to a live vault root.
        - ``(_STATE_MISSING, None, None)`` — no manifest or no declared link.
        A declared link with no usable Brain identity is refused, never defaulted.
    """
    manifest = read_workspace_manifest(ws_dir)
    if not isinstance(manifest, dict):
        return _STATE_MISSING, None, None
    brain = manifest.get("brain")
    if not isinstance(brain, str) or not brain.strip():
        if states_a_link(manifest):
            raise WorkspaceBindingError(
                f"{ws_dir / WORKSPACE_MANIFEST_REL} declares a workspace link but has no valid Brain identity. "
                "Select the intended Brain explicitly with --brain ID or --vault PATH for workspace registration recovery.",
                code=WORKSPACE_ERROR_INVALID_BINDING,
            )
        return _STATE_MISSING, None, None
    vault = resolve_local_brain_vault(brain)
    if vault is None:
        return _STATE_STALE, None, brain
    return _STATE_VALID, vault, brain


def _stale_binding_detail(brain: str) -> str:
    """Return a specific diagnostic for an unresolvable Brain id, distinguishing
    "not in the registry" from "registered but its vault is missing/moved" so the
    stale-binding prompt is actionable."""
    try:
        registered = vault_registry.resolve(brain)
    except vault_registry.RegistryReadError:
        registered = None
    if registered is None:
        return f"Brain id '{brain}' is not in the registry"
    if not vault_registry.is_canonical_value(registered):
        entries = vault_registry.load_registry_entries()
        return vault_registry.stale_explanation(entries[brain], entries)
    return f"Brain '{brain}' is registered but its vault at {registered} is missing or moved"


def _walk_for_nearest_marker(start_dir: Path) -> BrainTarget | None:
    """Walk upward from *start_dir* for the nearest Brain marker and return a
    ``BrainTarget`` when found, or raise ``WorkspaceBindingError`` when stale.

    Marker detection per directory:

    1. ``(dir / ".brain-core" / "VERSION").is_file()`` — vault root present
       here → 'vault_self'.  Gated on ``.brain-core/VERSION`` specifically
       rather than the broad ``_common.is_vault_root`` so that AGENTS.md-only directories
       (e.g. a repo root) are not misidentified as vault roots.
       This wins over a co-located workspace.yaml in the same directory.
    2. ``load_workspace_manifest_state(dir).source_path is not None`` —
       workspace manifest present → classify its binding:
       - VALID  → return BrainTarget('workspace_binding').
       - STALE  → raise (wrong-brain hazard).
       - MISSING (manifest exists but no brain key) → stop walking, return None
         so the caller falls through to lower rungs.

    The first directory that contains either marker terminates the walk.  A
    vault-root marker takes priority over a co-located workspace marker in the
    same directory.

    Returns:
        A ``BrainTarget`` on success, or ``None`` when no marker was found or
        when a marker with a MISSING state was found (fall through to rung 3).

    Raises:
        ``WorkspaceBindingError`` when a STALE binding is encountered.
    """
    current = start_dir.resolve()
    for candidate in (current, *current.parents):
        # Vault-root check takes priority over a co-located workspace.yaml.
        # is_brain_vault gates on .brain-core/VERSION specifically — the broad
        # _common.is_vault_root also matches AGENTS.md-only dirs (e.g. this repo
        # root), which must NOT resolve as vault_self (wrong-brain hazard).
        if is_brain_vault(candidate):
            return BrainTarget(
                vault_root=str(candidate),
                workspace_dir=None,
                source=RUNG_VAULT_SELF,
            )

        # Workspace manifest check.
        state = load_workspace_manifest_state(candidate)
        if state.source_path is not None:
            # A manifest exists — classify by the brain key.
            binding_state, vault, brain = _classify_workspace_binding(candidate)
            if binding_state == _STATE_VALID:
                assert vault is not None
                return BrainTarget(
                    vault_root=str(vault),
                    workspace_dir=str(candidate),
                    source=RUNG_WORKSPACE_BINDING,
                )
            if binding_state == _STATE_STALE:
                assert brain is not None
                raise WorkspaceBindingError(
                    f"workspace at {candidate} cannot be resolved: "
                    f"{_stale_binding_detail(brain)} — re-bind or repair this "
                    f"workspace (brain workspace register), or restore the registry "
                    f"entry, before continuing.",
                    code="stale_binding",
                )
            # MISSING — manifest present but no brain key.  Stop the walk;
            # fall through to rung 3 rather than crossing into an unrelated
            # workspace further up the tree (wrong-brain hazard).
            return None

    return None


def resolve_brain_target(
    *,
    workspace_env: str | None,
    vault_root_env: str | None,
    start_dir: Path,
) -> BrainTarget:
    """Resolve the active Brain target using the unified precedence ladder.

    PURITY GUARANTEE: this function is free of side effects.  It performs
    reads (filesystem, registry) but never writes to ``os.environ``, the
    vault registry, or any manifest.  Callers are responsible for applying
    the result to the environment.

    Ladder (exact precedence)
    -------------------------
    1. ``BRAIN_WORKSPACE_DIR`` set → consult ONLY that workspace's binding:
       - VALID  → use it.
       - STALE  → raise ``WorkspaceBindingError`` (STOP; do NOT fall through).
       - MISSING (no brain key) → skip rung 2; try rung 3 (BRAIN_VAULT_ROOT) only.
         If rung 3 does not resolve, HARD-ERROR — never fall to the rung-4
         default (Decision #2): an explicit anchor must not cross-resolve a
         different workspace, nor be silently served the machine default.
    2. Only when ``BRAIN_WORKSPACE_DIR`` is unset — walk upward from *start_dir*:
       - Nearest vault root → resolve by path ('vault_self').
       - Nearest workspace manifest → classify:
         VALID → use ('workspace_binding'); STALE → raise (STOP); MISSING → rung 3.
    3. ``BRAIN_VAULT_ROOT`` set and ``is_brain_vault`` → use ('vault_root_env').
    4. ``vault_registry.get_default()`` set → resolve:
       resolves → use ('registry_default'); dangling → raise (STOP).
    5. Nothing → raise with the setup cue.

    Args:
        workspace_env:   Value of the ``BRAIN_WORKSPACE_DIR`` env var, or None.
        vault_root_env:  Value of the ``BRAIN_VAULT_ROOT`` env var, or None.
        start_dir:       Directory from which to begin the rung-2 upward walk
                         (typically ``Path.cwd()`` in production callers).

    Returns:
        A ``BrainTarget`` describing the resolved vault.

    Raises:
        ``WorkspaceBindingError`` on stale bindings, dangling defaults, or when
        no brain can be resolved at all; its ``rung`` names the rung that failed.
    """
    # ------------------------------------------------------------------
    # Rung 1: explicit workspace anchor
    # ------------------------------------------------------------------
    anchor_missing = False
    if workspace_env:
        ws_dir = Path(workspace_env).resolve()
        # Vault-self short-circuit: when BRAIN_WORKSPACE_DIR points at the
        # vault root itself, resolve by path immediately — no binding lookup.
        if is_brain_vault(ws_dir):
            return BrainTarget(
                vault_root=str(ws_dir),
                workspace_dir=None,
                source=RUNG_VAULT_SELF,
            )
        with _rung(RUNG_WORKSPACE_ENV):
            state, vault, brain = _classify_workspace_binding(ws_dir)
        if state == _STATE_VALID:
            assert vault is not None
            return BrainTarget(
                vault_root=str(vault),
                workspace_dir=str(ws_dir),
                source=RUNG_WORKSPACE_ENV,
            )
        if state == _STATE_STALE:
            assert brain is not None
            raise WorkspaceBindingError(
                f"BRAIN_WORKSPACE_DIR points to a workspace that cannot be "
                f"resolved: {_stale_binding_detail(brain)} — re-bind or repair "
                f"this workspace (brain workspace register), or restore the registry "
                f"entry, before continuing.",
                code="stale_binding",
                rung=RUNG_WORKSPACE_ENV,
            )
        # MISSING — the explicit anchor's binding is absent.  It may still
        # resolve through BRAIN_VAULT_ROOT (rung 3), but it must NOT fall to
        # the machine default (rung 4): a deliberately-bound
        # workspace whose binding is lost has a specific, now-unknowable intent,
        # and the default could serve a different Brain (Decision #2).
        anchor_missing = True

    else:
        # ------------------------------------------------------------------
        # Rung 2: cwd walk (only when workspace_env is unset)
        # ------------------------------------------------------------------
        with _rung(RUNG_WORKSPACE_BINDING):
            target = _walk_for_nearest_marker(start_dir)
        if target is not None:
            return target
        # target is None → MISSING marker or no marker found; continue to rung 3.

    # ------------------------------------------------------------------
    # Rung 3: BRAIN_VAULT_ROOT env var
    # ------------------------------------------------------------------
    if vault_root_env:
        vault_path = Path(vault_root_env)
        if is_brain_vault(vault_path):
            return BrainTarget(
                vault_root=str(vault_path.resolve()),
                workspace_dir=None,
                source=RUNG_VAULT_ROOT_ENV,
            )

    # ------------------------------------------------------------------
    # Decision #2: an explicit anchor with a missing binding and no usable
    # BRAIN_VAULT_ROOT hard-errors here — it must never fall through to the
    # machine default, which could route to a different Brain than the one
    # this workspace was bound to.
    # ------------------------------------------------------------------
    if anchor_missing:
        raise WorkspaceBindingError(
            f"BRAIN_WORKSPACE_DIR is set ({workspace_env}) but that workspace "
            f"has no Brain binding and no BRAIN_VAULT_ROOT is available to "
            f"resolve it — re-bind this workspace (brain workspace register) before "
            f"continuing.",
            code="no_brain",
            rung=RUNG_WORKSPACE_ENV,
        )

    # ------------------------------------------------------------------
    # Rung 4: machine-wide registry default
    # ------------------------------------------------------------------
    try:
        default_id = vault_registry.get_default()
    except vault_registry.RegistryReadError as exc:
        raise WorkspaceBindingError(
            f"failed to read Brain registry default: {exc}",
            code=WORKSPACE_ERROR_FILESYSTEM_ACCESS,
            rung=RUNG_REGISTRY_DEFAULT,
        ) from exc

    if default_id:
        with _rung(RUNG_REGISTRY_DEFAULT):
            vault = resolve_local_brain_vault(default_id)
        if vault is not None:
            return BrainTarget(
                vault_root=str(vault),
                workspace_dir=None,
                source=RUNG_REGISTRY_DEFAULT,
            )
        raise WorkspaceBindingError(
            f"the machine default Brain cannot be resolved: "
            f"{_stale_binding_detail(default_id)} — re-register it or clear the "
            f"default (brain clear-default).",
            code="stale_binding",
            rung=RUNG_REGISTRY_DEFAULT,
        )

    # ------------------------------------------------------------------
    # Rung 5: nothing resolved
    # ------------------------------------------------------------------
    raise WorkspaceBindingError(
        "no Brain could be resolved — bind this workspace "
        "(brain workspace register) or set a machine default "
        "(brain set-default --request-json '{\"brain_id\": \"<id>\"}').",
        code="no_brain",
        rung=RUNG_UNRESOLVED,
    )


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def workspace_slug(name: str) -> str:
    """Return a stable slug for a workspace directory name."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_name.strip().lower()).strip("-")
    return slug or "workspace"


def manifest_path_for(target_dir: Path) -> Path:
    return target_dir / WORKSPACE_MANIFEST_REL


def legacy_manifest_path_for(target_dir: Path) -> Path:
    return target_dir / WORKSPACE_MANIFEST_LEGACY_REL


def resolve_workspace_dir(path_arg: str | None) -> Path:
    """Resolve a workspace directory argument or default to the current directory."""
    target = Path(path_arg).resolve() if path_arg else Path.cwd().resolve()
    if not target.is_dir():
        raise WorkspaceBindingError(
            f"workspace path is not a directory: {target}",
            code="workspace_path_invalid",
        )
    return target


def load_workspace_manifest_state(target_dir: Path) -> WorkspaceManifestState:
    """Load canonical or legacy workspace manifest state, refusing a manifest that cannot be read."""
    metadata = read_workspace_metadata(target_dir)
    if metadata.failure is not None:
        relative = WORKSPACE_MANIFEST_LEGACY_REL if metadata.source_path == metadata.legacy_path else WORKSPACE_MANIFEST_REL
        code = (WORKSPACE_ERROR_FILESYSTEM_ACCESS if metadata.failure is MetadataFailure.UNREADABLE
                else WORKSPACE_ERROR_INVALID_BINDING)
        raise WorkspaceBindingError(f"failed to load {relative}: {metadata.detail}", code=code)
    return metadata.state


def read_workspace_manifest(target_dir: Path) -> dict[str, Any] | None:
    """Return workspace manifest content when present, else None."""
    return load_workspace_manifest_state(target_dir).data


def extract_workspace_binding(manifest: Any) -> dict[str, str] | None:
    """Expose only a validated current canonical binding."""
    from _bootstrap.workspace_schema import classify_workspace_manifest, ManifestCompatibility

    try:
        classification = classify_workspace_manifest(manifest)
    except ValueError:
        return None
    if classification.compatibility is not ManifestCompatibility.CURRENT or not classification.linked:
        return None
    return {"brain": classification.brain, "slug": classification.slug}


def require_workspace_binding(target_dir: Path) -> dict[str, str]:
    """Return the canonical binding payload for a bound workspace."""
    manifest = read_workspace_manifest(target_dir)
    if not isinstance(manifest, dict):
        raise WorkspaceBindingError(
            f"{target_dir} is not a bound workspace; missing {WORKSPACE_MANIFEST_REL}"
        )
    require_current_workspace_manifest(target_dir, manifest)
    binding = extract_workspace_binding(manifest)
    if binding is None:
        brain = manifest.get("brain")
        slug = manifest.get("slug")
        if not isinstance(brain, str) or not brain:
            raise WorkspaceBindingError(
                f"{WORKSPACE_MANIFEST_REL} is missing a valid 'brain' value"
            )
        raise WorkspaceBindingError(
            f"{WORKSPACE_MANIFEST_REL} is missing a valid 'slug' value"
        )
    return binding


def resolve_local_brain_alias(vault_root: Path) -> str | None:
    """Return the vault registry's Brain ID for a vault, or None when it is unregistered.

    A pure lookup: an unregistered vault stays unregistered.
    """
    try:
        return vault_registry.brain_id_for_path(str(vault_root))
    except vault_registry.RegistryReadError as exc:
        raise WorkspaceBindingError(
            f"failed to resolve local Brain ID for {vault_root}: {exc}",
            code=WORKSPACE_ERROR_FILESYSTEM_ACCESS,
        ) from exc


def unregistered_brain_message(vault_root: Path) -> str:
    """Refusal for an operation that needs the Brain ID of an unregistered vault."""
    return (f"the Brain at {vault_root} is not registered on this machine; "
            f"run {vault_registry.register_guidance(vault_root)} first")


def resolve_local_brain_vault(brain_id: str) -> Path | None:
    """Resolve a symbolic local Brain ID via the authoritative local vault registry."""
    try:
        resolved = vault_registry.resolve(brain_id)
    except vault_registry.RegistryReadError as exc:
        raise WorkspaceBindingError(
            f"failed to read local Brain registry while resolving Brain ID '{brain_id}': {exc}",
            code=WORKSPACE_ERROR_FILESYSTEM_ACCESS,
        ) from exc
    # A row that is no longer canonical never resolves: it is stale, not a way to follow a symlink.
    if not resolved or not vault_registry.is_canonical_value(resolved):
        return None
    candidate = Path(resolved)
    if not is_brain_vault(candidate):
        return None
    return candidate


@dataclass(frozen=True)
class WorkspaceMetadata:
    """One typed read of a folder's manifest: where it was read from, and what the classifier sees.

    ``source_path`` is the file actually read, canonical or legacy, and is
    ``None`` when the folder has no manifest. ``detail`` says why a failed read
    failed. The schema verdict is taken once, here.
    """

    folder: Path
    manifest_path: Path
    legacy_path: Path
    source_path: Path | None
    observation: MetadataObservation
    detail: str | None = None

    @property
    def data(self) -> dict[str, Any] | None:
        return self.observation.data

    @property
    def failure(self) -> MetadataFailure | None:
        return self.observation.failure

    @property
    def classification(self) -> ManifestClassification | None:
        return self.observation.classification

    @property
    def schema_error(self) -> WorkspaceSchemaError | None:
        return self.observation.schema_error

    @property
    def state(self) -> WorkspaceManifestState:
        """The manifest state the binding writers take."""
        return WorkspaceManifestState(self.folder, self.manifest_path, self.legacy_path, self.source_path, self.data)


def read_workspace_metadata(folder: Path) -> WorkspaceMetadata:
    """Read a folder's manifest once, canonical before legacy, and classify its schema."""
    folder = Path(folder)
    manifest_path, legacy_path = manifest_path_for(folder), legacy_manifest_path_for(folder)

    def read(source, data=None, failure=None, detail=None, classification=None, error=None):
        observation = MetadataObservation(data, failure, classification, error)
        return WorkspaceMetadata(folder, manifest_path, legacy_path, source, observation, detail)

    try:
        source = manifest_path if manifest_path.is_file() else legacy_path if legacy_path.is_file() else None
    except OSError as exc:
        return read(manifest_path, failure=MetadataFailure.UNREADABLE, detail=str(exc))
    if source is None:
        return read(None)
    try:
        data = load_mapping_file(source)
    except OSError as exc:
        return read(source, failure=MetadataFailure.UNREADABLE, detail=str(exc))
    except (YamlError, UnicodeDecodeError) as exc:
        return read(source, failure=MetadataFailure.MALFORMED, detail=str(exc))
    try:
        return read(source, data, classification=classify_workspace_manifest(data))
    except WorkspaceSchemaError as exc:
        return read(source, data, error=exc)


@dataclass(frozen=True)
class BrainFacts:
    """Where a manifest's Brain ID stands on this machine, with the recovery facts its builders name."""

    brain_id: str
    observation: BrainObservation
    entries: dict | None = None
    path: str | None = None
    detail: str | None = None
    stale_entry: Any = None


def observe_brain(vault_root, brain_id: str, *, entries=None, selected_id=True) -> BrainFacts:
    """Resolve ``brain_id`` through the live-row rule against one read of this machine's Brain registry.

    The selected Brain's own ID is derived from the same entries, and only when
    the row is not live at the selected Brain and ``selected_id`` asks for it.
    Only registry outcomes are facts; anything else raised while resolving is a
    programming error and propagates. ``entries`` reuses a read the caller made.
    """
    selected = Path(vault_root).resolve()
    try:
        entries = vault_registry.load_registry_entries() if entries is None else entries
    except vault_registry.RegistryReadError as exc:
        return BrainFacts(brain_id, BrainObservation(BrainRow.UNREADABLE, None), detail=str(exc))

    def facts(row, **kwargs):
        own = vault_registry.brain_id_for_path_in(entries, str(vault_root)) if selected_id else None
        return BrainFacts(brain_id, BrainObservation(row, own), entries, **kwargs)

    try:
        live = vault_registry.require_live_in(entries, brain_id)
    except vault_registry.StaleRowError as exc:
        return facts(BrainRow.STALE, detail=str(exc), stale_entry=exc.entry)
    if live is None:
        return facts(BrainRow.NONE if brain_id not in entries else BrainRow.NOT_LOCAL)
    if Path(live).resolve() == selected:
        return BrainFacts(brain_id, BrainObservation(BrainRow.LIVE_AT_SELECTED, None), entries, live)
    return facts(BrainRow.LIVE_ELSEWHERE, path=live)


def save_workspace_manifest_data(
    target_dir: Path,
    data: dict[str, Any],
    *,
    state: WorkspaceManifestState | None = None,
    before_write=None,
) -> WorkspaceManifestWrite:
    """Persist canonical workspace manifest content and migrate legacy paths."""
    state = state or load_workspace_manifest_state(target_dir)
    migrated_legacy = state.source_path == state.legacy_path
    current_text = None
    if state.source_path is not None:
        try:
            current_text = state.source_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkspaceBindingError(
                f"failed to read existing workspace manifest: {exc}",
                code=WORKSPACE_ERROR_FILESYSTEM_ACCESS,
            ) from exc
    next_text = dump_mapping_text(data)

    if current_text == next_text and state.source_path == state.manifest_path:
        return WorkspaceManifestWrite(
            manifest_path=state.manifest_path,
            status="noop",
            message=f"{WORKSPACE_MANIFEST_REL} is already up to date.",
            migrated_legacy=False,
        )

    if before_write is not None:
        before_write()
    state.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    safe_write(state.manifest_path, next_text)
    if state.legacy_path.is_file():
        try:
            state.legacy_path.unlink()
        except OSError as exc:
            raise WorkspaceBindingError(
                f"failed to remove legacy manifest {WORKSPACE_MANIFEST_LEGACY_REL}: {exc}",
                code=WORKSPACE_ERROR_FILESYSTEM_ACCESS,
            ) from exc

    if state.source_path is None:
        message = f"Created {WORKSPACE_MANIFEST_REL}."
    elif migrated_legacy:
        message = f"Migrated {WORKSPACE_MANIFEST_LEGACY_REL} to {WORKSPACE_MANIFEST_REL}."
    else:
        message = f"Updated {WORKSPACE_MANIFEST_REL}."

    return WorkspaceManifestWrite(
        manifest_path=state.manifest_path,
        status="changed",
        message=message,
        migrated_legacy=migrated_legacy,
    )


def plan_workspace_binding(target_dir, *, brain, slug=None, allow_rebind=False):
    """Plan explicit canonical identity; a folder name never supplies a slug."""
    from _bootstrap.workspace_schema import plan_workspace_migration

    if is_brain_vault(target_dir):
        raise WorkspaceBindingError("A Brain vault root is not a workspace of itself", code="vault_root_not_workspace")
    state = load_workspace_manifest_state(target_dir)
    try:
        migration = plan_workspace_migration(state.data)
    except ValueError as exc:
        raise WorkspaceBindingError(str(exc)) from exc
    identity = migration.classification
    if identity.linked and identity.compatibility.value != "current":
        raise WorkspaceBindingError(workspace_upgrade_guidance(target_dir, state.data), code="workspace_upgrade_required")
    resolved_slug = slug or identity.slug
    if not vault_registry.is_valid_brain_id(brain) or not is_valid_key(resolved_slug):
        raise WorkspaceBindingError("First registration requires an explicit valid canonical workspace slug")
    if identity.linked and (identity.brain != brain or identity.slug != resolved_slug) and not allow_rebind:
        from _bootstrap.recovery_commands import brain_command
        command = brain_command("workspace", "rebind", brain=brain, workspace=target_dir,
                                request={"brain_id": brain, "slug": resolved_slug})
        raise WorkspaceBindingError(f"Folder already binds {identity.brain}/{identity.slug}; use {command}",
                                    code=WORKSPACE_REASON_ALREADY_BOUND)
    payload = linked_payload({**(migration.payload or {}), "brain": brain}, key=resolved_slug)
    return state, payload


def workspace_upgrade_command(target_dir, manifest):
    """The recovery command pinned to the observed binding's Brain, rendered by the one command builder."""
    from _bootstrap.recovery_commands import brain_command

    brain = manifest.get("brain") if isinstance(manifest, dict) else None
    return brain_command("workspace", "upgrade", brain=brain if isinstance(brain, str) and brain else None,
                         workspace=target_dir)


def workspace_upgrade_guidance(target_dir, manifest):
    """Describe the observed schema and its explicit migration path."""
    from _bootstrap.workspace_schema import SCHEMA_VERSION

    declared = manifest.get("schema_version", "legacy") if isinstance(manifest, dict) else "missing"
    return (f"Workspace metadata schema {declared}; supported schema {SCHEMA_VERSION}. "
            f"Run {workspace_upgrade_command(target_dir, manifest)} to review and upgrade it.")


def require_current_workspace_manifest(target_dir, manifest):
    """Ordinary bound use refuses old metadata without rewriting it."""
    from _bootstrap.workspace_schema import classify_workspace_manifest, ManifestCompatibility, WorkspaceSchemaError

    try:
        classification = classify_workspace_manifest(manifest)
    except WorkspaceSchemaError as exc:
        raise WorkspaceBindingError(f"{exc}; affected folder: {target_dir}", code=exc.code) from exc
    if classification.compatibility is ManifestCompatibility.LEGACY:
        raise WorkspaceBindingError(workspace_upgrade_guidance(target_dir, manifest), code="workspace_upgrade_required")
    return classification


# ---------------------------------------------------------------------------
# The workspace link: the two manifest fields that state it, and one verdict
# on whether a folder's manifest is the workspace end of a Brain's row.
# ---------------------------------------------------------------------------

LINK_FIELDS = ("brain", "slug")


def link_fields(manifest: dict[str, Any]) -> tuple[Any, Any]:
    """Read observed Brain and workspace identity in any supported schema."""
    from _bootstrap.workspace_schema import declared_link

    link = declared_link(manifest)
    return link.brain, link.slug


def states_a_link(manifest: dict[str, Any]) -> bool:
    """Whether metadata declares a binding, including malformed declarations."""
    from _bootstrap.workspace_schema import declared_link

    return declared_link(manifest).declared


def with_links(manifest: dict[str, Any], links: dict[str, Any]) -> dict[str, Any]:
    """The manifest with ``links`` replaced, dropping the key when no link remains."""
    updated = {name: value for name, value in manifest.items() if name != "links"}
    if links:
        updated["links"] = links
    return updated


def linked_payload(manifest: dict[str, Any], *, key: str) -> dict[str, Any]:
    """Canonical binding without a redundant descriptive identity link."""
    from _bootstrap.workspace_schema import SCHEMA_VERSION

    if not is_valid_key(key):
        raise WorkspaceBindingError("Invalid canonical workspace slug")
    links = manifest.get("links", {})
    if not isinstance(links, dict):
        raise WorkspaceBindingError("Workspace links must be a mapping")
    return with_links({**manifest, "schema_version": SCHEMA_VERSION, "slug": key},
                      {name: value for name, value in links.items() if name != "workspace"})


def unlinked_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    """Remove binding identity while retaining version, defaults and descriptive links."""
    links = manifest.get("links", {})
    if not isinstance(links, dict):
        raise WorkspaceBindingError("Workspace links must be a mapping")
    return with_links({name: value for name, value in manifest.items() if name not in {"brain", "slug"}},
                      {name: value for name, value in links.items() if name != "workspace"})


class LinkVerdict(str, Enum):
    MATCHES = "matches"
    UNREACHABLE = "unreachable"
    VAULT_ROOT = "vault_root"
    NO_MANIFEST = "no_manifest"
    UNREADABLE = "unreadable"
    BRAIN_UNRESOLVED = "brain_unresolved"
    KEY_MISSING = "key_missing"
    KEY_INVALID = "key_invalid"
    KEY_UNCONFIRMED = "key_unconfirmed"
    OTHER_BRAIN = "other_brain"
    OTHER_KEY = "other_key"
    UNSUPPORTED_SCHEMA = "unsupported_schema"


# Only these two verdicts positively contradict a row; every other one proves nothing.
LINK_DISAGREEMENT = frozenset({LinkVerdict.OTHER_BRAIN, LinkVerdict.OTHER_KEY})


@dataclass(frozen=True, eq=False)
class ManifestSnapshot:
    """The bytes of a folder's canonical and legacy manifests from one read, ``None`` where a file is absent.

    A read that failed records why in ``failure``, outside the bytes, and
    confirms nothing: it is never the same as another read, failed or not.
    """

    canonical: bytes | None
    legacy: bytes | None
    failure: str | None = None

    def confirms(self, other: ManifestSnapshot) -> bool:
        """Whether both reads succeeded and saw exactly the same bytes."""
        return (self.failure is None and other.failure is None
                and self.canonical == other.canonical and self.legacy == other.legacy)


@dataclass(frozen=True)
class LinkClassification:
    verdict: LinkVerdict
    state: WorkspaceManifestState | None = None
    detail: str | None = None
    # The bytes the verdict was read from; ``None`` when no manifest was read.
    snapshot: ManifestSnapshot | None = None


def manifest_snapshot(folder: Path) -> ManifestSnapshot:
    """One read of the bytes of a folder's canonical and legacy manifests, for an exact change check."""
    found: list[bytes | None] = []
    for path in (manifest_path_for(folder), legacy_manifest_path_for(folder)):
        try:
            found.append(path.read_bytes())
        except FileNotFoundError:
            found.append(None)
        except OSError as exc:
            return ManifestSnapshot(None, None, f"{path}: {exc}")
    return ManifestSnapshot(*found)


def _manifest_state_from(folder: Path, snapshot: ManifestSnapshot) -> WorkspaceManifestState:
    """Parse the manifest a snapshot holds, canonical before legacy as ``load_workspace_manifest_state`` does."""
    manifest_path, legacy_path = manifest_path_for(folder), legacy_manifest_path_for(folder)
    for source, rel, content in ((manifest_path, WORKSPACE_MANIFEST_REL, snapshot.canonical),
                                 (legacy_path, WORKSPACE_MANIFEST_LEGACY_REL, snapshot.legacy)):
        if content is None:
            continue
        try:
            # Universal newlines, as ``read_text`` gives the file loader, so a CRLF manifest parses the same.
            text = io.TextIOWrapper(io.BytesIO(content), encoding="utf-8").read()
            data = load_mapping_text(text, source=str(source))
        except (UnicodeDecodeError, YamlError) as exc:
            raise WorkspaceBindingError(f"failed to load {rel}: {exc}") from exc
        return WorkspaceManifestState(folder, manifest_path, legacy_path, source, data)
    return WorkspaceManifestState(folder, manifest_path, legacy_path, None, None)


def classify_link(vault_root: Path, folder: Path, key: str, *, entries=None) -> LinkClassification:
    """Whether the manifest at ``folder`` is the workspace end of the Brain's row ``key``.

    A read only: it takes no lock and writes nothing, and the verdict comes from
    the bytes in ``snapshot``, so a caller can confirm a later read saw the same
    manifest. Absence proves nothing: a ``brain`` ID that does not resolve on
    this machine is ``BRAIN_UNRESOLVED``, never ``OTHER_BRAIN``, and a hub key
    that is missing or not a valid key is ``KEY_MISSING`` or ``KEY_INVALID``,
    never ``OTHER_KEY``. An older unversioned top-level slug that differs is
    ``KEY_UNCONFIRMED``. Only the two ``OTHER_*`` verdicts are positive
    disagreement.
    """
    try:
        if not folder.is_dir():
            return LinkClassification(LinkVerdict.UNREACHABLE)
        if is_brain_vault(folder):
            return LinkClassification(LinkVerdict.VAULT_ROOT)
    except OSError as exc:
        return LinkClassification(LinkVerdict.UNREADABLE, detail=str(exc))
    snapshot = manifest_snapshot(folder)
    if snapshot.failure is not None:
        return LinkClassification(LinkVerdict.UNREADABLE, detail=snapshot.failure, snapshot=snapshot)
    try:
        state = _manifest_state_from(folder, snapshot)
    except WorkspaceBindingError as exc:
        return LinkClassification(LinkVerdict.UNREADABLE, detail=str(exc), snapshot=snapshot)
    if state.data is None:
        return LinkClassification(LinkVerdict.NO_MANIFEST, state, snapshot=snapshot)
    from _bootstrap.workspace_schema import classify_workspace_manifest, declared_link, WorkspaceSchemaError

    link = declared_link(state.data)
    try:
        classify_workspace_manifest(state.data)
    except WorkspaceSchemaError as exc:
        if exc.code in {"invalid_version", "future_version", "malformed_manifest"}:
            detail = (f"{exc}. Inspect {state.manifest_path}; preserve its binding while repairing malformed metadata."
                      if exc.code != "future_version" else
                      f"{exc}. Install a compatible Brain CLI/runtime before attempting to change this manifest.")
            return LinkClassification(LinkVerdict.UNSUPPORTED_SCHEMA, state, detail, snapshot)
        if isinstance(link.brain, str) and link.brain and is_valid_key(link.slug):
            return LinkClassification(LinkVerdict.UNREADABLE, state, str(exc), snapshot)
    brain, linked_key = link.brain, link.slug
    if not isinstance(brain, str) or not brain:
        return LinkClassification(LinkVerdict.BRAIN_UNRESOLVED, state, snapshot=snapshot)
    # The same Brain outcome the binding classifier takes; only a row live elsewhere positively disagrees.
    from _common._workspace import BrainRow
    facts = observe_brain(vault_root, brain, entries=entries, selected_id=False)
    if facts.observation.row is BrainRow.LIVE_ELSEWHERE:
        return LinkClassification(LinkVerdict.OTHER_BRAIN, state, snapshot=snapshot)
    if facts.observation.row is not BrainRow.LIVE_AT_SELECTED:
        return LinkClassification(LinkVerdict.BRAIN_UNRESOLVED, state, facts.detail, snapshot)
    if linked_key is None:
        return LinkClassification(LinkVerdict.KEY_MISSING, state, snapshot=snapshot)
    if not is_valid_key(linked_key):
        return LinkClassification(LinkVerdict.KEY_INVALID, state, snapshot=snapshot)
    if linked_key != key:
        verdict = LinkVerdict.OTHER_KEY if link.authoritative else LinkVerdict.KEY_UNCONFIRMED
        return LinkClassification(verdict, state, snapshot=snapshot)
    return LinkClassification(LinkVerdict.MATCHES, state, snapshot=snapshot)


def describe_link(classification: LinkClassification) -> str | None:
    """Why the folder is not the link's workspace end, in words, or ``None`` when it is."""
    verdict = classification.verdict
    if verdict is LinkVerdict.MATCHES:
        return None
    if verdict is LinkVerdict.UNSUPPORTED_SCHEMA:
        return f"its metadata cannot be rewritten ({classification.detail})"
    if verdict is LinkVerdict.UNREADABLE:
        return f"the folder could not be inspected ({classification.detail})"
    return {
        LinkVerdict.UNREACHABLE: "the folder is unreachable",
        LinkVerdict.VAULT_ROOT: "the folder is a Brain vault root",
        LinkVerdict.NO_MANIFEST: "the folder has no workspace manifest",
        LinkVerdict.BRAIN_UNRESOLVED: "its manifest's Brain ID does not resolve on this machine",
        LinkVerdict.KEY_MISSING: "its manifest names no workspace key",
        LinkVerdict.KEY_INVALID: "its manifest's workspace key is not a valid key",
        LinkVerdict.KEY_UNCONFIRMED: "its manifest's older unversioned slug differs, so it cannot confirm this link",
        LinkVerdict.OTHER_BRAIN: "its manifest names another Brain",
        LinkVerdict.OTHER_KEY: "its manifest names another workspace",
    }[verdict]


def _binding_payload(existing: dict[str, Any], *, brain: str, slug: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "brain": brain,
        "slug": slug,
    }
    for key, value in existing.items():
        if key in {"brain", "slug"}:
            continue
        payload[key] = value
    return payload
