"""Compiled router loading and artefact path validation helpers."""

import json
import os
from typing import NamedTuple

from ._artefacts import normalize_artefact_key, resolve_artefact_key_entry
from ._wikilinks import resolve_artefact_path


COMPILED_ROUTER_REL = os.path.join(".brain", "local", "compiled-router.json")


def load_compiled_router(vault_root):
    """Load compiled router JSON. Returns dict or error dict."""
    from _bootstrap.owned_paths import owned_file
    try:
        router_path = owned_file(vault_root, COMPILED_ROUTER_REL)
    except FileNotFoundError:
        return {"error": f"Compiled router not found at {COMPILED_ROUTER_REL}. Run compile_router.py first."}
    except OSError as exc:
        return {"error": f"Failed to read compiled router: {exc}"}
    try:
        with open(router_path, "r", encoding="utf-8") as f:
            router = json.load(f)
        if not router_version_matches(vault_root, router):
            return {"error": "Compiled router producer version is outdated. Run runtime.refresh-router."}
        return router
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        return {"error": f"Failed to read compiled router: {e}"}


def router_version_matches(vault_root, router):
    """Observe the installed producer version before exposing derived content."""
    from . import read_version
    if not isinstance(router, dict) or not isinstance(router.get("meta"), dict):
        return False
    try:
        version = read_version(vault_root)
    except (OSError, UnicodeDecodeError):
        return False
    return bool(version and version != "unknown"
                and router["meta"].get("brain_core_version") == version)


def validate_artefact_folder(vault_root, router, path):
    """Validate path belongs to a known, configured type folder."""
    vault_root = str(vault_root)

    for art in router.get("artefacts", []):
        art_path = art["path"]
        if path.startswith(art_path + os.sep) or path.startswith(art_path + "/"):
            if not art.get("configured"):
                raise ValueError(
                    f"Path '{path}' belongs to unconfigured type '{art['key']}'. "
                    f"Create a taxonomy file first."
                )
            return art

    known_paths = [a["path"] for a in router.get("artefacts", [])]
    raise ValueError(
        f"Path '{path}' does not belong to any known artefact folder. "
        f"Known: {', '.join(known_paths)}"
    )


def resolve_and_validate_folder(vault_root, router, path):
    """Validate path belongs to a known artefact folder, falling back to basename resolution."""
    key = normalize_artefact_key(path)
    if key:
        entry = resolve_artefact_key_entry(router, key)
        if not entry:
            _name_encoded_identity(vault_root, router, key)
            raise ValueError(f"No artefact matching key '{path}'")
        art = validate_artefact_folder(vault_root, router, entry["path"])
        return entry["path"], art

    if not path.endswith(".md"):
        path += ".md"
    try:
        art = validate_artefact_folder(vault_root, router, path)
        return path, art
    except ValueError:
        resolved = resolve_artefact_path(path, vault_root)
        art = validate_artefact_folder(vault_root, router, resolved)
        return resolved, art


class IdentityScan(NamedTuple):
    """A search for one key outside the identity index.

    ``match`` is ``(path, conversion code)`` for the source holding the key;
    ``blocking`` holds ``(path, error)`` for every source that could not be
    read at all, any of which might hold it.
    """

    match: tuple[str, str | None] | None
    blocking: tuple[tuple[str, Exception], ...]


def _read_identity(vault_root, artefact, path, resolve):
    """One source's canonical key and conversion code, read losslessly."""
    from ._artefacts import read_exact_file_content, canonical_living_artefact_key
    from ._frontmatter import parse_frontmatter

    content = read_exact_file_content(resolve(vault_root, path), convert_lossless=True)
    fields, _ = parse_frontmatter(content)
    return canonical_living_artefact_key(artefact, fields), content.conversion_code


def scan_encoded_identity(vault_root, router, key):
    """Find an encoded active source for ``key`` that the strict identity index omits."""
    from ._artefacts import resolve_artefact_definition_for_prefix, iter_artefact_paths
    from ._source_access import resolve_public_source

    artefact = resolve_artefact_definition_for_prefix(router, key.split("/", 1)[0])
    if artefact is None:
        return IdentityScan(None, ())
    blocking = []
    for path in iter_artefact_paths(vault_root, artefact, include_status_folders=True):
        try:
            found, code = _read_identity(vault_root, artefact, path, resolve_public_source)
        except (OSError, ValueError) as exc:
            blocking.append((path, exc))
            continue
        if found == key and code:
            return IdentityScan((path, code), tuple(blocking))
    return IdentityScan(None, tuple(blocking))


def scan_archived_identity(vault_root, router, key):
    """Find an archived source holding ``key``; the identity index excludes the archive.

    Only the type's own archive folders are searched. A folder that cannot be
    listed, or a source that cannot be read, is blocking: it might hold the key.
    """
    from ._artefacts import find_archive_dirs, resolve_artefact_definition_for_prefix
    from ._source_access import resolve_archive_source

    artefact = resolve_artefact_definition_for_prefix(router, key.split("/", 1)[0])
    if artefact is None:
        return IdentityScan(None, ())
    blocking = []
    for directory, prefix in find_archive_dirs(str(vault_root), artefact["path"]):
        try:
            names = sorted(name for name in os.listdir(directory) if name.endswith(".md"))
        except OSError as exc:
            blocking.append((prefix, exc))
            continue
        for name in names:
            path = os.path.join(prefix, name)
            try:
                found, code = _read_identity(vault_root, artefact, path, resolve_archive_source)
            except (OSError, ValueError) as exc:
                blocking.append((path, exc))
                continue
            if found == key:
                return IdentityScan((path, code), tuple(blocking))
    return IdentityScan(None, tuple(blocking))


def _name_encoded_identity(vault_root, router, key):
    """Diagnose an encoded source omitted from a strict canonical index."""
    from ._document_revision import NonStandardVaultTextError

    scan = scan_encoded_identity(vault_root, router, key)
    if scan.match is not None:
        raise NonStandardVaultTextError(*scan.match)
    if scan.blocking:
        raise scan.blocking[0][1]
