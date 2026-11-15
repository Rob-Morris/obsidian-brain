#!/usr/bin/env python3
"""
config.py — Brain vault configuration loader.

Reads .brain/config.yaml (shared, committed) and .brain/local/config.yaml
(machine-local, gitignored), merges them with shipped template defaults,
and returns a typed dict.

Two-zone merge model:
  vault:    shared authority — local config cannot override
  defaults: local can customise — merge follows from data type
    Scalars:  local wins if present
    Booleans: either-true wins
    Lists:    additive (union)

Usage:
    from config import load_config
    cfg = load_config("/path/to/vault")
"""

import json
import os
import sys
import warnings
import hashlib
from dataclasses import dataclass, field

from _common import hash_key
from _common._text_encoding import diagnose_text
from _common._yaml import YamlError, load_mapping_file

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

CONFIG_YAML = os.path.join(".brain", "config.yaml")
LOCAL_CONFIG_YAML = os.path.join(".brain", "local", "config.yaml")

class ConfigError(ValueError):
    """Raised when config text cannot be decoded or has an invalid structure."""


def _load_valid_tools() -> frozenset[str]:
    """Load the low-dependency command authority projection shipped with Brain Core."""

    core_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(core_dir, "defaults", "command-authority.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"invalid shipped command authority at {path}: {exc}") from exc
    if not isinstance(value, dict) or set(value) != {"schema", "commands"}:
        raise ConfigError(f"invalid shipped command authority shape at {path}")
    tools = value["commands"]
    if (
        value["schema"] != "brain.command-authority/1"
        or not isinstance(tools, list)
        or any(not isinstance(tool, str) or not tool for tool in tools)
        or tools != sorted(set(tools))
    ):
        raise ConfigError(f"invalid shipped command authority content at {path}")
    return frozenset(tools)


# Exact command names are data so this portable configuration plane does not
# import the managed application catalogue merely to validate shared profiles.
_VALID_TOOLS = _load_valid_tools()


# ---------------------------------------------------------------------------
# Template discovery
# ---------------------------------------------------------------------------

def _find_template() -> str:
    """Locate defaults/config.yaml relative to this script's location.

    Works both from the dev repo (src/brain-core/scripts/ → src/brain-core/defaults/)
    and from an installed vault (.brain-core/scripts/ → .brain-core/defaults/).
    """
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(scripts_dir)
    template = os.path.join(parent, "defaults", "config.yaml")
    if os.path.isfile(template):
        return template
    raise FileNotFoundError(
        f"Config template not found at {template}. "
        "Ensure defaults/config.yaml is shipped with brain-core."
    )


def config_input_paths(vault_root: str) -> tuple[str, str, str]:
    """Return the exact config inputs used by ``load_config``.

    The MCP server uses this to cheaply detect whether the merged config may
    have changed without duplicating installed-vs-repo template path logic.
    """
    template_path = _find_template()
    return (
        template_path,
        os.path.join(vault_root, CONFIG_YAML),
        os.path.join(vault_root, LOCAL_CONFIG_YAML),
    )


def _read_yaml(path: str) -> dict:
    """Read a YAML file and return parsed dict. Returns {} if file missing."""
    try:
        return load_mapping_file(path)
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as exc:
        diagnosis = diagnose_text(exc.object)
        raise ConfigError(
            f"unreadable config '{path}' ({diagnosis.code}); "
            "convert the file to UTF-8 in an editor"
        ) from exc


# ---------------------------------------------------------------------------
# Merge logic
# ---------------------------------------------------------------------------

def _merge_defaults(base: dict, overlay: dict, *, _path: tuple[str, ...] = ()) -> dict:
    """Merge overlay into base using type-based rules for the defaults zone.

    Scalars:  overlay wins if present
    Booleans: either-true wins
    Lists:    additive (union, preserving order, deduplicating)
    Dicts:    recursive merge
    """
    result = dict(base)
    for key, overlay_val in overlay.items():
        if (*_path, key) in {("access", "initial"), ("access", "overrides")}:
            result[key] = overlay_val
            continue
        if key not in result:
            result[key] = overlay_val
            continue

        base_val = result[key]

        # Dict: recurse
        if isinstance(base_val, dict) and isinstance(overlay_val, dict):
            result[key] = _merge_defaults(base_val, overlay_val, _path=(*_path, key))
        # List: additive (union)
        elif isinstance(base_val, list) and isinstance(overlay_val, list):
            seen = set()
            merged = []
            for item in base_val + overlay_val:
                if item not in seen:
                    seen.add(item)
                    merged.append(item)
            result[key] = merged
        # Bool: either-true
        elif isinstance(base_val, bool) and isinstance(overlay_val, bool):
            result[key] = base_val or overlay_val
        # Scalar: overlay wins
        else:
            result[key] = overlay_val

    return result


def _config_diagnostic(message: str, diagnostics: list[str] | None) -> None:
    """Emit a legacy warning or append one invocation-owned diagnostic."""
    if diagnostics is None:
        warnings.warn(message)
    else:
        diagnostics.append(message)


def _merge_config(template: dict, vault_cfg: dict, local_cfg: dict, *,
                  diagnostics: list[str] | None = None) -> dict:
    """Apply two-zone merge rules.

    vault zone:    template, then vault overrides. Local vault keys ignored.
    defaults zone: template, then vault, then local with type-based merge.
    """
    result = {}
    for source, document in (("shipped defaults", template), (".brain/config.yaml", vault_cfg)):
        if "branch_guard" in document:
            _config_diagnostic(
                f"config: {source} contains 'branch_guard' which is ignored. "
                "Only .brain/local/config.yaml can configure the vault branch guard.",
                diagnostics,
            )

    # --- vault zone: shared authoritative ---
    base_vault = _mapping_zone(template, "template", "vault")
    vault_overlay = _mapping_zone(vault_cfg, ".brain/config.yaml", "vault")
    # Simple deep merge for vault (vault config overrides template)
    result["vault"] = _deep_merge(base_vault, vault_overlay)

    # Warn if local config tries to override vault zone
    local_vault = local_cfg.get("vault")
    if local_vault:
        _config_diagnostic(
            "config: local config contains 'vault' keys which are ignored. "
            "The vault zone is shared-authoritative.",
            diagnostics,
        )

    # --- defaults zone: type-based merge ---
    base_defaults = _mapping_zone(template, "template", "defaults")
    vault_defaults = _mapping_zone(vault_cfg, ".brain/config.yaml", "defaults")
    local_defaults = _mapping_zone(local_cfg, ".brain/local/config.yaml", "defaults")

    # Layer 1: template + vault defaults
    merged_defaults = _merge_defaults(base_defaults, vault_defaults)
    # Layer 2: + local defaults
    merged_defaults = _merge_defaults(merged_defaults, local_defaults)
    result["defaults"] = merged_defaults

    return result


def _mapping_zone(config: dict, source: str, key: str) -> dict:
    """Return a config zone that must be a mapping when present."""
    value = config.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{source}: '{key}' must be a mapping")
    return value


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Simple recursive dict merge (overlay wins for scalars)."""
    result = dict(base)
    for key, val in overlay.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _validate_config(
    config: dict,
    *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> list[str]:
    """Validate merged config. Returns list of warning strings."""
    warns = []
    valid_tools = _VALID_TOOLS | additional_valid_tools
    vault = config.get("vault", {})
    defaults = config.get("defaults", {})

    # Validate profile tool names
    profiles = vault.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ConfigError("vault.profiles must be a mapping")
    for profile_name, profile_def in profiles.items():
        if not isinstance(profile_def, dict):
            warns.append(f"profile '{profile_name}' is not a dict")
            continue
        allow = profile_def.get("allow", [])
        for tool in allow:
            if tool not in valid_tools:
                warns.append(
                    f"profile '{profile_name}' references unknown tool '{tool}'"
                )

    # Validate operator profile references
    operators = vault.get("operators", [])
    if not isinstance(operators, list):
        raise ConfigError("vault.operators must be a list")
    for op in operators:
        if not isinstance(op, dict):
            continue
        op_profile = op.get("profile", "")
        if op_profile and op_profile not in profiles:
            warns.append(
                f"operator '{op.get('id', '?')}' references "
                f"unknown profile '{op_profile}'"
            )

    # Validate default_profile exists
    default_profile = defaults.get("default_profile", "")
    if default_profile and default_profile not in profiles:
        warns.append(
            f"default_profile '{default_profile}' does not exist in profiles"
        )

    return warns


class OperatorBindingRevoked(ValueError):
    """A pinned registration is positively absent, replaced or ambiguous."""


@dataclass(frozen=True, slots=True)
class OperatorAuthenticationBinding:
    """Private registration evidence, never a public credential or permission set."""

    kind: str
    operator_id: str | None = None
    registration_fingerprint: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.kind == "default":
            if self.operator_id is not None or self.registration_fingerprint is not None:
                raise ValueError("default authentication cannot claim a registration")
        elif self.kind == "registered-key":
            if not isinstance(self.operator_id, str) or not self.operator_id.strip():
                raise ValueError("registered authentication requires an operator identity")
            if not isinstance(self.registration_fingerprint, str) or len(self.registration_fingerprint) != 71:
                raise ValueError("registered authentication requires private registration evidence")
        else:
            raise ValueError("authentication binding kind is invalid")


def _registration_binding(operator: dict) -> OperatorAuthenticationBinding:
    auth = operator.get("auth")
    if not isinstance(auth, dict) or auth.get("type") != "key" or not isinstance(auth.get("hash"), str):
        raise ConfigError("operator authentication registration is invalid")
    payload = json.dumps({"id": operator.get("id"), "type": auth["type"], "hash": auth["hash"]},
                         sort_keys=True, separators=(",", ":"))
    return OperatorAuthenticationBinding("registered-key", operator.get("id"),
                                         "sha256:" + hashlib.sha256(payload.encode()).hexdigest())


def _operators(config: dict) -> list:
    operators = config.get("vault", {}).get("operators", [])
    if not isinstance(operators, list):
        raise ConfigError("vault.operators must be a list")
    if any(not isinstance(operator, dict) for operator in operators):
        raise ConfigError("vault.operators entries must be mappings")
    return operators


def authenticate_operator_binding(key: str | None, config: dict) -> tuple[str, OperatorAuthenticationBinding]:
    """Authenticate once, returning current profile and immutable private evidence."""
    defaults = config.get("defaults", {})
    default_profile = defaults.get("default_profile", "operator")
    if key is None:
        return default_profile, OperatorAuthenticationBinding("default")
    key_hash = hash_key(key)
    operators = _operators(config)
    matches = [op for op in operators if isinstance(op, dict) and isinstance(op.get("auth"), dict)
               and op["auth"].get("type") == "key" and op["auth"].get("hash") == key_hash]
    if not matches:
        raise ValueError("operator key does not match any registered operator")
    if len(matches) != 1:
        raise ValueError("operator key has ambiguous registrations")
    operator = matches[0]
    binding = _registration_binding(operator)
    if sum(isinstance(op, dict) and op.get("id") == binding.operator_id for op in operators) != 1:
        raise ValueError("operator identity has ambiguous registrations")
    return operator.get("profile", default_profile), binding


def resolve_operator_binding(binding: OperatorAuthenticationBinding, config: dict) -> str:
    """Re-evaluate a trusted delegated registration without accepting it as a key."""
    if not isinstance(binding, OperatorAuthenticationBinding):
        raise ValueError("delegated authentication requires a typed private binding")
    default = config.get("defaults", {}).get("default_profile", "operator")
    if binding.kind == "default":
        return default
    matches = [op for op in _operators(config) if isinstance(op, dict) and op.get("id") == binding.operator_id]
    if len(matches) != 1:
        raise OperatorBindingRevoked("pinned operator registration was removed or is ambiguous; start a new session")
    # Malformed configuration is transient, not positive evidence of revocation.
    current = _registration_binding(matches[0])
    if current != binding:
        raise OperatorBindingRevoked("pinned operator credential changed; start a new session")
    return matches[0].get("profile", default)


def authenticate_operator(key: str | None, config: dict) -> tuple[str, str | None]:
    """Return current profile and optional registered ID through the canonical matcher."""
    profile, binding = authenticate_operator_binding(key, config)
    return profile, binding.operator_id


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_config(
    vault_root: str,
    *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> dict:
    """Load and merge vault configuration.

    Three-layer merge: shipped template → .brain/config.yaml → .brain/local/config.yaml.
    Validates the result and emits warnings for issues.
    Returns the merged config dict.
    """
    return load_config_from_paths(
        config_input_paths(vault_root),
        additional_valid_tools=additional_valid_tools,
    )


def _config_sources_from_paths(paths: tuple[str, str, str]) -> tuple[dict, dict, dict]:
    """Read the same three ordered inputs for legacy and owned-diagnostic APIs."""
    template_path, vault_path, local_path = paths
    return _read_yaml(template_path), _read_yaml(vault_path), _read_yaml(local_path)


def load_config_from_paths(
    paths: tuple[str, str, str],
    *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> dict:
    """Load and merge vault configuration from an already-resolved path tuple."""
    return merge_config_sources(*_config_sources_from_paths(paths),
                                additional_valid_tools=additional_valid_tools)


def _resolve_config_sources(template: dict, shared: dict, local: dict, *,
                            additional_valid_tools: frozenset[str],
                            diagnostics: list[str] | None = None) -> dict:
    merged = _merge_config(template, shared, local, diagnostics=diagnostics)
    for issue in _validate_config(merged, additional_valid_tools=additional_valid_tools):
        _config_diagnostic(f"config: {issue}", diagnostics)
    return merged


def merge_config_sources(template: dict, shared: dict, local: dict, *,
                         additional_valid_tools: frozenset[str] = frozenset()) -> dict:
    """Resolve captured sources, retaining legacy warning emission for issues."""
    return _resolve_config_sources(template, shared, local,
                                   additional_valid_tools=additional_valid_tools)


def merge_config_sources_with_diagnostics(
    template: dict, shared: dict, local: dict, *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> tuple[dict, tuple[str, ...]]:
    """Resolve captured sources with owned diagnostics, without emitting warnings.

    Merge rules, validation and errors are identical to the legacy API. Only
    diagnostics produced by these configuration rules enter the result; Python
    warning filters and warnings from concurrent work are never inspected.
    """
    diagnostics: list[str] = []
    merged = _resolve_config_sources(template, shared, local,
        additional_valid_tools=additional_valid_tools, diagnostics=diagnostics)
    return merged, tuple(diagnostics)


def load_config_from_paths_with_diagnostics(
    paths: tuple[str, str, str], *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> tuple[dict, tuple[str, ...]]:
    """Read fixed inputs and return configuration with its owned diagnostics."""
    return merge_config_sources_with_diagnostics(*_config_sources_from_paths(paths),
        additional_valid_tools=additional_valid_tools)


def load_config_with_diagnostics(
    vault_root: str, *,
    additional_valid_tools: frozenset[str] = frozenset(),
) -> tuple[dict, tuple[str, ...]]:
    """Load configuration without redirecting or emitting process-wide warnings."""
    return load_config_from_paths_with_diagnostics(config_input_paths(vault_root),
        additional_valid_tools=additional_valid_tools)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import json
    from _common import find_vault_root

    vault_root = str(find_vault_root())
    cfg = load_config(vault_root)
    print(json.dumps(cfg, indent=2, ensure_ascii=False))
