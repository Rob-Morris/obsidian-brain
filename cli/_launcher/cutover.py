"""Fail-closed inventory and acknowledgement for the global CLI cutover."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from _version_contract import COMMAND_INTERFACE_CORE_VERSION, version_tuple


_COMMAND_INTERFACE = version_tuple(COMMAND_INTERFACE_CORE_VERSION)
REGISTRY_SCHEMA_MAX = 2
_HEADER = re.compile(r"^# brain registry v([0-9]+)\b")
_BRAIN_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True, slots=True)
class CutoverBrain:
    brain_id: str
    vault_root: str
    brain_core_version: str
    selected: bool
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


class CutoverPreflightError(ValueError):
    pass


def preflight(
    *,
    selected_vault: Path,
    source_brain_core_version: str,
    old_cli_version: str,
    new_cli_version: str,
    interface_epoch: int,
    proxy_protocol: int,
    acknowledge_global_cli_cutover: bool,
    excluded_stale_brain_ids: tuple[str, ...],
    replace_cli: bool = True,
) -> CutoverPreflight:
    """Classify the selected Brain, or the complete registry for shared CLI replacement."""

    import vault_registry

    registry = Path(vault_registry.registry_path())
    _validate_registry_schema(registry)
    try:
        entries = vault_registry.load_registry_entries()
    except (OSError, ValueError, vault_registry.RegistryReadError) as exc:
        raise CutoverPreflightError(f"authoritative Brain registry is unreadable: {exc}") from exc
    selected = selected_vault.resolve()
    classified: list[CutoverBrain] = []
    stale: list[str] = []
    explanations: dict[str, str] = {}
    remote: list[str] = []
    paths: dict[Path, str] = {}
    source_version = _version(source_brain_core_version, "source Brain Core")
    if source_version < _COMMAND_INTERFACE:
        raise CutoverPreflightError(
            f"the coordinated cutover requires Brain Core {COMMAND_INTERFACE_CORE_VERSION} or newer"
        )
    # Absence and an unreadable declaration are honest launcher identities,
    # not version numbers. Neither participates in a version comparison.
    if old_cli_version not in {"uninstalled", "unknown"}:
        _version(old_cli_version, "installed Brain CLI")
    if replace_cli and _version(new_cli_version, "source Brain CLI") < (2, 0, 0):
        raise CutoverPreflightError(
            "the coordinated cutover requires Brain CLI 2.0.0 or newer"
        )
    for brain_id, entry in sorted(entries.items()):
        if not replace_cli and not (entry.kind == vault_registry.TYPE_LOCAL and os.path.realpath(entry.value) == str(selected)):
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
            stale.append(brain_id)
            explanations[brain_id] = vault_registry.stale_explanation(entry, entries)
            continue
        resolved = root
        previous = paths.get(resolved)
        if previous is not None:
            raise CutoverPreflightError(
                f"registry IDs {previous!r} and {brain_id!r} resolve to the same Brain"
            )
        paths[resolved] = brain_id
        version_path = resolved / ".brain-core" / "VERSION"
        try:
            version_text = version_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            stale.append(brain_id)
            continue
        except OSError as exc:
            raise CutoverPreflightError(
                f"Brain {brain_id!r} version is unreadable: {exc}"
            ) from exc
        parsed = _version(version_text, f"Brain {brain_id!r}")
        if parsed > source_version:
            raise CutoverPreflightError(
                f"Brain {brain_id!r} is newer than this CLI distribution ({version_text})"
            )
        classified.append(
            CutoverBrain(
                brain_id,
                str(resolved),
                version_text,
                vault_registry.row_matches(entry, selected),
                parsed < _COMMAND_INTERFACE,
                parsed >= (0, 70, 0),
            )
        )
    exclusions = tuple(sorted(set(excluded_stale_brain_ids)))
    if exclusions != excluded_stale_brain_ids:
        raise CutoverPreflightError("stale Brain exclusions must be sorted and unique")
    unknown_exclusions = sorted(set(exclusions) - set(stale))
    if unknown_exclusions:
        raise CutoverPreflightError(
            "stale Brain exclusions are not stale registry entries: "
            + ", ".join(unknown_exclusions)
        )
    unclassified = sorted(set(stale) - set(exclusions))
    if unclassified:
        raise CutoverPreflightError(
            "stale registry entries require explicit exclusion before cutover (or recover them first): "
            + "; ".join(f"{brain_id}: {explanations.get(brain_id, 'stale')}" for brain_id in unclassified)
        )
    selected_ids = tuple(item.brain_id for item in classified if item.selected)
    if not selected_ids:
        drifted = sorted(brain_id for brain_id in stale
                         if os.path.realpath(entries[brain_id].value) == str(selected))
        raise CutoverPreflightError(
            "the selected Brain is not present in the complete local registry"
            + (f"; it is the stale row {explanations[drifted[0]]}" if drifted else "")
        )
    affected = tuple(
        item.brain_id
        for item in classified
        if not item.selected and item.requires_recovery_cli
    )
    if affected and not acknowledge_global_cli_cutover:
        raise CutoverPreflightError(
            "global CLI 2 replacement affects pre-cutover Brains; acknowledge these IDs: "
            + ", ".join(affected)
        )
    return CutoverPreflight(
        str(registry),
        replace_cli,
        selected_ids,
        tuple(classified),
        affected,
        exclusions,
        tuple(remote),
        source_brain_core_version,
        old_cli_version,
        new_cli_version,
        interface_epoch,
        proxy_protocol,
        (
            "aggregate MCP tools",
            "CLI v1 flat dispatch",
            "legacy direct-script aliases",
            "public aggregate Python wrappers",
        ) if replace_cli else (),
        (
            "Inspect brain_proxy_status({}) in each running Brain MCP connection after upgrade; follow its highest-priority next_action.",
            "Use brain_proxy_refresh for eligible Core refresh or brain_proxy_restart for supported idle installed proxy/runtime replacement when status requires it; neither refreshes host tool contracts.",
            "If host discovery remains pending, use the host's tools/list refresh facility and follow every nextCursor; command_list/command_describe are not host rediscovery.",
            "Reconnect Brain MCP for incompatible earlier interface epochs, changed targets, unsupported or failed replacement, or unavailable/unverified host refresh; pre-proxy startup failures require external repair and reconnect.",
            "Use brain upgrade for each acknowledged pre-cutover Brain.",
            "Use the installed machine CLI for user MCP changes; pre-0.70 direct user-registration writers are unsupported after migration.",
        ),
    )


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
