"""Fail-closed inventory and acknowledgement for the global CLI cutover."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re

from _version_contract import COMMAND_INTERFACE_CORE_VERSION, version_tuple


_COMMAND_INTERFACE = version_tuple(COMMAND_INTERFACE_CORE_VERSION)
REGISTRY_SCHEMA_MAX = 2
_HEADER = re.compile(r"^# brain registry v([0-9]+)\b")
_BRAIN_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# The installed CLI's identity when it reports no version: none is installed, or it could not be read.
UNINSTALLED_CLI = "uninstalled"
UNKNOWN_CLI = "unknown"


class PreflightScope(Enum):
    """Which registered Brains a preflight classifies."""

    SELECTED = "selected"  # only the Brain the run acts on: the shared CLI is not changed
    REGISTRY = "registry"  # every registered Brain: the shared CLI is refreshed
    # Every registered Brain, to find a multi-Brain run's Brains, while the shared CLI is not changed:
    # nothing is refused for the CLI's sake, so a newer Brain is only left out of the run.
    INVENTORY = "inventory"


@dataclass(frozen=True, slots=True)
class CutoverBrain:
    brain_id: str
    vault_root: str
    brain_core_version: str
    selected: bool
    # Below the new CLI's full-support floor, so recovery-only under it. The name is on the brain.upgrade wire.
    requires_recovery_cli: bool
    direct_user_writer_supported: bool = False


@dataclass(frozen=True, slots=True)
class CutoverPreflight:
    registry_path: str
    registry_complete: bool
    selected_brain_ids: tuple[str, ...]
    classified_brains: tuple[CutoverBrain, ...]
    affected_brain_ids: tuple[str, ...]
    excluded_stale_brain_ids: tuple[str, ...]
    remote_brain_ids: tuple[str, ...]
    source_brain_core_version: str
    old_cli_version: str
    new_cli_version: str
    interface_epoch: int
    proxy_protocol: int
    removed_surfaces: tuple[str, ...]
    restart_actions: tuple[str, ...]
    previous_full_support_core_version: str
    full_support_core_version: str
    floor_raised: bool
    registry_warnings: tuple[str, ...]


class CutoverPreflightError(ValueError):
    pass


# Surfaces the CLI 2 cutover removed; reported only when the installed CLI predates it.
_CLI2_REMOVED_SURFACES = (
    "aggregate MCP tools",
    "CLI v1 flat dispatch",
    "legacy direct-script aliases",
    "public aggregate Python wrappers",
)
_RESTART_ACTIONS = (
    "Inspect brain_proxy_status({}) in each running Brain MCP connection after upgrade; follow its highest-priority next_action.",
    "Use brain_proxy_refresh for eligible Core refresh or brain_proxy_restart for supported idle installed proxy/runtime replacement when status requires it; neither refreshes host tool contracts.",
    "If host discovery remains pending, use the host's tools/list refresh facility and follow every nextCursor; command_list/command_describe are not host rediscovery.",
    "Reconnect Brain MCP for incompatible earlier interface epochs, changed targets, unsupported or failed replacement, or unavailable/unverified host refresh; pre-proxy startup failures require external repair and reconnect.",
    "Use brain upgrade for each acknowledged below-floor Brain.",
)
_CLI2_RESTART_ACTIONS = (
    "Use the installed machine CLI for user MCP changes; pre-0.70 direct user-registration writers are unsupported after migration.",
)


def preflight(
    *,
    scope: PreflightScope,
    selected_vault: Path | None,
    source_brain_core_version: str,
    old_cli_version: str,
    new_cli_version: str,
    interface_epoch: int,
    proxy_protocol: int,
    acknowledge_global_cli_cutover: bool,
    excluded_stale_brain_ids: tuple[str, ...],
    previous_full_support_core_version: str,
    full_support_core_version: str,
    select_below_source: bool = False,
) -> CutoverPreflight:
    """Classify the selected Brain, or every registered Brain for a shared CLI refresh.

    The floor rises when the new CLI's full-support floor is above the one the
    installed CLI enforced. Only a rising floor makes other Brains below it need
    acknowledgement and makes stale rows and unreadable Brains need exclusion;
    otherwise those rows are warnings naming their fix.
    ``selected_vault`` is None when the run acts on no registered Brain (an install).
    ``select_below_source`` selects instead every readable local Brain below the
    source Core, the Brains a multi-Brain upgrade acts on: being upgraded, they
    need no acknowledgement. The inventory scope keeps the installed CLI, so
    its floor does not move.
    """
    if scope is PreflightScope.SELECTED and selected_vault is None:
        raise ValueError("a selected-Brain preflight requires the selected vault")
    if select_below_source and (scope is PreflightScope.SELECTED or selected_vault is not None):
        raise ValueError("a multi-Brain run classifies the whole registry and selects no single Brain")
    if scope is PreflightScope.INVENTORY and not select_below_source:
        raise ValueError("an inventory preflight finds a multi-Brain run's Brains")
    source_version = _version(source_brain_core_version, "source Brain Core")
    floor = _version(full_support_core_version, "new CLI full-support floor")
    previous_floor = _version(previous_full_support_core_version, "installed CLI full-support floor")
    if scope is PreflightScope.INVENTORY and floor != previous_floor:
        raise ValueError("an inventory preflight keeps the installed CLI, so its floor cannot move")
    floor_raised = floor > previous_floor
    if source_version < _COMMAND_INTERFACE:
        raise CutoverPreflightError(
            f"the coordinated cutover requires Brain Core {COMMAND_INTERFACE_CORE_VERSION} or newer"
        )
    exclusions = tuple(sorted(set(excluded_stale_brain_ids)))
    if exclusions != excluded_stale_brain_ids:
        raise CutoverPreflightError("stale Brain exclusions must be sorted and unique")
    # Absence and an unreadable declaration are honest launcher identities,
    # not version numbers. Neither participates in a version comparison.
    if old_cli_version not in {UNINSTALLED_CLI, UNKNOWN_CLI}:
        _version(old_cli_version, "installed Brain CLI")
    cli2_cutover = scope is PreflightScope.REGISTRY and (
        old_cli_version == UNKNOWN_CLI
        or old_cli_version != UNINSTALLED_CLI and _version(old_cli_version, "installed Brain CLI") < (2, 0, 0)
    )
    if cli2_cutover and _version(new_cli_version, "source Brain CLI") < (2, 0, 0):
        raise CutoverPreflightError("the coordinated cutover requires Brain CLI 2.0.0 or newer")

    import vault_registry

    registry = Path(vault_registry.registry_path())
    _validate_registry_schema(registry)
    try:
        entries = vault_registry.load_registry_entries()
    except (OSError, ValueError, vault_registry.RegistryReadError) as exc:
        raise CutoverPreflightError(f"authoritative Brain registry is unreadable: {exc}") from exc
    selected = None if selected_vault is None else selected_vault.resolve()
    classified: list[CutoverBrain] = []
    stale: list[str] = []
    explanations: dict[str, str] = {}
    remote: list[str] = []
    paths: dict[Path, str] = {}
    removal_refusals = None
    for brain_id, entry in sorted(entries.items()):
        if scope is PreflightScope.SELECTED and not (
                entry.kind == vault_registry.TYPE_LOCAL and os.path.realpath(entry.value) == str(selected)):
            continue
        if entry.kind == vault_registry.TYPE_REMOTE:
            remote.append(brain_id)
            continue
        if entry.kind != vault_registry.TYPE_LOCAL:
            raise CutoverPreflightError(
                f"registry entry {brain_id!r} has unsupported kind {entry.kind!r}"
            )
        root = Path(entry.value).expanduser()
        if not root.is_absolute():
            raise CutoverPreflightError(
                f"registry entry {brain_id!r} has an unsafe local path"
            )
        if vault_registry.stale_reason(entry) is not None:
            # vault_registry's one stale rule: a drifted row, or one naming no Brain, is never followed.
            if removal_refusals is None:
                removal_refusals = vault_registry.prune_refusals(entries)
            stale.append(brain_id)
            explanations[brain_id] = vault_registry.stale_explanation(entry, entries, removal_refusals)
            continue
        resolved = root
        previous = paths.get(resolved)
        if previous is not None:
            raise CutoverPreflightError(
                f"registry IDs {previous!r} and {brain_id!r} resolve to the same Brain"
            )
        paths[resolved] = brain_id
        is_selected = selected is not None and vault_registry.row_matches(entry, selected)
        try:
            version_text, parsed = _brain_version(resolved)
        except _UnreadableBrain as exc:
            if is_selected:
                # Never ask the user to exclude or remove the Brain they are acting on.
                raise CutoverPreflightError(f"Brain {brain_id!r} version is unreadable: {exc.cause}") from exc.__cause__
            stale.append(brain_id)
            explanations[brain_id] = f"Brain ID '{brain_id}' at {resolved} {exc.cause}; {exc.fix}"
            continue
        if parsed > source_version and scope is not PreflightScope.INVENTORY:
            raise CutoverPreflightError(
                f"Brain {brain_id!r} is newer than this CLI distribution ({version_text})"
            )
        # The run's own rule, as below_source applies it to a Brain already read.
        is_selected = is_selected or (select_below_source and parsed < source_version)
        classified.append(
            CutoverBrain(
                brain_id,
                str(resolved),
                version_text,
                is_selected,
                parsed < floor,
                parsed >= (0, 70, 0),
            )
        )
    unknown_exclusions = sorted(set(exclusions) - set(stale))
    if unknown_exclusions:
        raise CutoverPreflightError(
            "stale Brain exclusions are not stale or unreadable registry entries: "
            + ", ".join(unknown_exclusions)
        )
    unclassified = sorted(set(stale) - set(exclusions))
    if unclassified and floor_raised:
        raise CutoverPreflightError(
            f"this CLI refresh raises the full-support floor to Brain Core {full_support_core_version}, so "
            "stale or unreadable registry entries require explicit exclusion before this refresh "
            "(or recover them first): "
            + "; ".join(f"{brain_id}: {explanations[brain_id]}" for brain_id in unclassified)
        )
    registry_warnings = tuple(f"Registry entry {brain_id}: {explanations[brain_id]}" for brain_id in unclassified)
    selected_ids = tuple(item.brain_id for item in classified if item.selected)
    if selected is not None and not selected_ids:
        drifted = sorted(brain_id for brain_id in stale
                         if os.path.realpath(entries[brain_id].value) == str(selected))
        raise CutoverPreflightError(
            "the selected Brain is not present in the complete local registry"
            + (f"; it is the stale row {explanations[drifted[0]]}" if drifted
               else f"; register it first: {vault_registry.register_guidance(selected)}")
        )
    below_floor = tuple(
        item for item in classified if floor_raised and not item.selected and item.requires_recovery_cli
    )
    affected = tuple(item.brain_id for item in below_floor)
    if affected and not acknowledge_global_cli_cutover:
        from _bootstrap.recovery_commands import brain_command

        raise CutoverPreflightError(
            f"this CLI refresh raises the full-support floor from Brain Core {previous_full_support_core_version} "
            f"to {full_support_core_version}; these registered Brains would become recovery-only until upgraded: "
            + "; ".join(
                f"{item.brain_id} (Core {item.brain_core_version}): {brain_command('upgrade', brain=item.brain_id)}"
                for item in below_floor
            )
            + ". Upgrade them first, each with its command or every registered Brain below Brain Core "
            f"{source_brain_core_version} at once with: {brain_command('upgrade', '--all')}"
            # A CLI from before the --all spelling still passes this request to the selected release's launcher.
            + f" (a CLI that predates --all: {brain_command('upgrade', request={'scope': 'all'})}). "
            "Or acknowledge these IDs (acknowledge_global_cli_cutover) to proceed."
        )
    return CutoverPreflight(
        registry_path=str(registry),
        registry_complete=scope is not PreflightScope.SELECTED,
        selected_brain_ids=selected_ids,
        classified_brains=tuple(classified),
        affected_brain_ids=affected,
        excluded_stale_brain_ids=exclusions,
        remote_brain_ids=tuple(remote),
        source_brain_core_version=source_brain_core_version,
        old_cli_version=old_cli_version,
        new_cli_version=new_cli_version,
        interface_epoch=interface_epoch,
        proxy_protocol=proxy_protocol,
        removed_surfaces=_CLI2_REMOVED_SURFACES if cli2_cutover else (),
        restart_actions=_RESTART_ACTIONS + (_CLI2_RESTART_ACTIONS if cli2_cutover else ()),
        previous_full_support_core_version=previous_full_support_core_version,
        full_support_core_version=full_support_core_version,
        floor_raised=floor_raised,
        registry_warnings=registry_warnings,
    )


def unchecked(
    *,
    source_brain_core_version: str,
    cli_version: str,
    interface_epoch: int,
    proxy_protocol: int,
    previous_full_support_core_version: str,
    full_support_core_version: str,
) -> CutoverPreflight:
    """The report of a run that changes no CLI and reads no registry: it classifies no Brain.

    A run that skips the CLI, or whose Core is already current, has nothing a
    preflight could protect, yet its result still reports the contract it
    would move to.
    """
    import vault_registry

    floor = _version(full_support_core_version, "new CLI full-support floor")
    return CutoverPreflight(
        registry_path=str(vault_registry.registry_path()),
        registry_complete=False,
        selected_brain_ids=(),
        classified_brains=(),
        affected_brain_ids=(),
        excluded_stale_brain_ids=(),
        remote_brain_ids=(),
        source_brain_core_version=source_brain_core_version,
        old_cli_version=cli_version,
        new_cli_version=cli_version,
        interface_epoch=interface_epoch,
        proxy_protocol=proxy_protocol,
        removed_surfaces=(),
        restart_actions=_RESTART_ACTIONS,
        previous_full_support_core_version=previous_full_support_core_version,
        full_support_core_version=full_support_core_version,
        floor_raised=floor > _version(previous_full_support_core_version, "installed CLI full-support floor"),
        registry_warnings=(),
    )


def readable_core_version(root: Path) -> tuple[int, int, int] | None:
    """A Brain's Core version from its ``.brain-core/VERSION``, or None when it cannot be read or parsed."""
    try:
        return _brain_version(root)[1]
    except _UnreadableBrain:
        return None


def below_source(root: Path, source_brain_core_version: str) -> bool:
    """Whether a registered local Brain is one a multi-Brain upgrade moves: readable and below the source Core."""
    current = readable_core_version(root)
    return current is not None and current < _version(source_brain_core_version, "source Brain Core")


class _UnreadableBrain(Exception):
    """A registered Brain whose VERSION exists but cannot be read or parsed."""

    def __init__(self, cause: str, fix: str) -> None:
        super().__init__(cause)
        self.cause = cause
        self.fix = fix


_EXCLUDE = "or exclude it from this refresh with excluded_stale_brain_ids (--exclude-stale-brain ID)"


def _brain_version(root: Path) -> tuple[str, tuple[int, int, int]]:
    path = root / ".brain-core" / "VERSION"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except PermissionError as exc:
        raise _UnreadableBrain(
            f"has a .brain-core/VERSION this user cannot read ({exc.strerror})",
            f"repair the permissions of {path}, {_EXCLUDE}",
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise _UnreadableBrain(
            f"has an unreadable .brain-core/VERSION ({exc})",
            f"reinstall that Brain's Core, {_EXCLUDE}",
        ) from exc
    try:
        return text, _version(text, "Brain")
    except CutoverPreflightError as exc:
        raise _UnreadableBrain(
            f"has a malformed .brain-core/VERSION ({text!r})",
            f"reinstall that Brain's Core, {_EXCLUDE}",
        ) from exc


def _validate_registry_schema(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        raise CutoverPreflightError(f"authoritative Brain registry is unreadable: {exc}") from exc
    if not lines:
        return
    match = _HEADER.match(lines[0])
    if match is not None and int(match.group(1)) > REGISTRY_SCHEMA_MAX:
        raise CutoverPreflightError(
            f"Brain registry schema v{match.group(1)} is newer than supported v{REGISTRY_SCHEMA_MAX}"
        )
    for number, line in enumerate(lines, 1):
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) not in {2, 3} or not _BRAIN_ID.fullmatch(fields[0]):
            raise CutoverPreflightError(
                f"authoritative Brain registry is unreadable: malformed line {number}"
            )


def _version(value: str, label: str) -> tuple[int, int, int]:
    parts = value.split(".")
    if len(parts) != 3 or any(not part.isdigit() for part in parts):
        raise CutoverPreflightError(f"{label} has an unsupported version: {value!r}")
    return tuple(int(part) for part in parts)
