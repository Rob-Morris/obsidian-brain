#!/usr/bin/env python3
"""The CLI compatibility fixture set format: sanitising, encoding, the index and its digests.

One module serves every side of a set (see ``docs/CONTRIBUTING.md#cli-compatibility-fixtures``):
the Brain Lab recorder sanitises a recording with ``sanitise`` and indexes it
with ``write_index``; the host workflow (``tools/brain-lab/cli_compat_workflow.py``)
adopts and appends with ``verified_index`` and ``write_index``; the fast
compatibility test restores placeholders with ``substitute`` and checks each set
with ``verified_index``. A set's ``index.json`` maps every other file to the
digest of its bytes, so an append adds index rows and an edit changes one.
Standard library only, because the recorder runs inside a Brain Lab container.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping

HOME = "<home>"
VAULT = "<vault>"
WORKSPACE = "<workspace>"
OWNER_CONTEXT_ID = "<owner-context-id>"
INDEX = "index.json"
SCHEMA = "brain.cli-compat-fixtures/1"
_INDEX_KEYS = ("schema", "core_version", "source_ref", "files")

_VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class RangedContentChanged(ValueError):
    """Sanitising would change text whose ``content_range`` counts its characters."""


def substitute(value: Any, replacements: Mapping[str, str]) -> Any:
    """Replace every literal in strings and object keys, longest literal first."""
    ordered = sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)

    def text(item: str) -> str:
        for old, new in ordered:
            item = item.replace(old, new)
        return item

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return text(item)
        if isinstance(item, dict):
            return {text(key): walk(child) for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child) for child in item]
        return item

    return walk(value)


def _walk(value: Any):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def sanitise(recording: Mapping[str, Any], literals: Mapping[str, str]) -> dict[str, Any]:
    """Make each file of a recording independent of its run and of the other files.

    ``recording`` maps a fixture-relative path to a decoded JSON value or to
    text. Each literal (a recording path or the owner context) becomes its
    placeholder. Each result ID becomes ``<result-id-N>``, numbered in
    first-seen order within its own file, so a request's ``result_id`` still
    matches the ``delivery.result_id`` it came from and a file appended to a
    set later cannot collide with one recorded earlier. Ranged text must stay
    exact, so a change to any ``content`` beside a ``content_range`` fails.
    """
    sanitised = {}
    for path in sorted(recording):
        found: list[str] = []
        for item in _walk(recording[path]):
            if isinstance(item, dict) and isinstance(item.get("result_id"), str) and item["result_id"] not in found:
                found.append(item["result_id"])
        replacements = {**literals, **{value: f"<result-id-{index}>" for index, value in enumerate(found, 1)}}
        if len(replacements) != len(literals) + len(found):
            raise ValueError(f"{path}: a result ID collides with a sanitised literal")
        for item in _walk(recording[path]):
            if (isinstance(item, dict) and "content_range" in item and isinstance(item.get("content"), str)
                    and substitute(item["content"], replacements) != item["content"]):
                raise RangedContentChanged(f"{path}: sanitising would change ranged content")
        sanitised[path] = substitute(copy.deepcopy(recording[path]), replacements)
    return sanitised


def encode(value: Any) -> bytes:
    """Fixture bytes: JSON values with sorted keys, text verbatim."""
    if isinstance(value, str):
        return value.encode("utf-8")
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_recording(recording: Mapping[str, Any], destination: Path) -> None:
    """Write a sanitised recording into a new directory."""
    destination.mkdir()
    for relative, value in sorted(recording.items()):
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encode(value))


def version_tuple(version: str) -> tuple[int, int, int]:
    """An exact released version; anything else fails."""
    matched = _VERSION.fullmatch(version)
    if matched is None:
        raise ValueError(f"not an exact version: {version!r}")
    return int(matched.group(1)), int(matched.group(2)), int(matched.group(3))


def check_commit(commit: str) -> str:
    """A full commit SHA; anything else fails."""
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ValueError(f"release commit must be a full SHA: {commit!r}")
    return commit


def set_files(root: Path) -> dict[str, Path]:
    """Every recorded file below ``root`` by relative POSIX path, without the index; a symlink fails."""
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"fixture sets must not contain symlinks: {path}")
        if path.is_file() and path != root / INDEX:
            files[path.relative_to(root).as_posix()] = path
    return files


def file_digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def index_digest(root: Path) -> str:
    """The digest of a set's ``index.json`` bytes, which the compatibility test pins."""
    return file_digest(root / INDEX)


def write_index(root: Path, core_version: str, source_ref: str) -> str:
    """Index every recorded file below ``root`` by its digest and return the index digest."""
    version_tuple(core_version)
    check_commit(source_ref)
    files = {relative: file_digest(path) for relative, path in set_files(root).items()}
    if not files:
        raise ValueError(f"fixture set is empty: {root}")
    (root / INDEX).write_bytes(encode({"schema": SCHEMA, "core_version": core_version,
                                       "source_ref": source_ref, "files": files}))
    return index_digest(root)


def read_index(root: Path) -> dict[str, Any]:
    """A set's index, refusing any other schema or an incomplete or malformed index."""
    path = root / INDEX
    index = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(index, dict):
        raise ValueError(f"{path} is not an object")
    for key in _INDEX_KEYS:
        if key not in index:
            raise ValueError(f"{path} lacks {key}")
    if index["schema"] != SCHEMA:
        raise ValueError(f"unsupported fixture index schema in {path}: {index['schema']!r}")
    version_tuple(index["core_version"])
    check_commit(index["source_ref"])
    files = index["files"]
    if (not isinstance(files, dict) or not files
            or not all(isinstance(digest, str) and _DIGEST.fullmatch(digest) for digest in files.values())):
        raise ValueError(f"{path} files must map each recorded file to its sha256 digest")
    return index


def verified_index(root: Path) -> dict[str, Any]:
    """A set's index after checking that it lists exactly the files below ``root``, each by its digest."""
    index = read_index(root)
    files = set_files(root)
    if set(files) != set(index["files"]):
        raise ValueError(f"{root} holds {sorted(files)}, but its index lists {sorted(index['files'])}")
    changed = [relative for relative, path in files.items() if file_digest(path) != index["files"][relative]]
    if changed:
        raise ValueError(f"{root}: {changed} no longer match their index digests; a recorded file never changes")
    return index
