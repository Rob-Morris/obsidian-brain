"""Signature-refreshed derived-state snapshots for long-lived adapters."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, Callable, Mapping

from _common import COMPILED_ROUTER_REL, load_compiled_router
from _search.lexical_query import load_index
from _search.paths import INDEX_VERSION, OUTPUT_PATH
from _common._router import router_version_matches


@dataclass(frozen=True, slots=True)
class _CachedSnapshot:
    signature: tuple[int, int, int, int] | None
    value: dict


class DerivedSnapshotChangedError(RuntimeError):
    """The authoritative derived file did not stabilise during a bounded load."""


class FileDerivedSnapshotStore:
    """Reuse parsed state while returning caller-owned defensive values."""

    _MAX_STABILITY_ATTEMPTS = 3

    def __init__(self, vault_root: Path):
        self._root = vault_root.resolve()
        self._lock = threading.RLock()
        self._cache: dict[str, _CachedSnapshot] = {}

    def load_router(self) -> dict:
        return copy.deepcopy(self.peek_router())

    def peek_router(self) -> Mapping[str, Any]:
        """The shared parsed router, without a copy: read-only, so callers never mutate it.

        Composition classifies the selected folder on every invocation, so it
        reads the snapshot in place rather than paying a deep copy each time.
        """
        from _bootstrap.owned_paths import UnsafeFilesystemLayoutError
        try:
            return self._shared(
                "router",
                self._root / COMPILED_ROUTER_REL,
                lambda: load_compiled_router(self._root),
            )
        except UnsafeFilesystemLayoutError as exc:
            return {"error": f"Failed to read compiled router: {exc}"}

    def load_lexical_index(self) -> dict:
        return copy.deepcopy(self._shared(
            "lexical",
            self._root / OUTPUT_PATH,
            lambda: load_index(self._root),
        ))

    def invalidate(self, *names: str) -> None:
        """Discard named snapshots, or every snapshot when no names are given."""

        with self._lock:
            if not names:
                self._cache.clear()
                return
            for name in names:
                self._cache.pop(name, None)

    def list_revision(self, location: str) -> str | None:
        """Return a cheap maintained revision, or None for live archive scope.

        Archive summaries read files directly and have no maintained revision.
        Their delivery must retain the opening snapshot rather than rescan the
        archive to validate every page.
        """
        if location in {"archived", "all"}:
            return None
        signatures = [(COMPILED_ROUTER_REL, _signature(self._root / COMPILED_ROUTER_REL, self._root))]
        if location == "active":
            signatures.append((OUTPUT_PATH, _signature(self._root / OUTPUT_PATH, self._root)))
        return "sha256:" + hashlib.sha256(json.dumps(signatures).encode()).hexdigest()

    def _shared(self, name: str, path: Path, loader: Callable[[], dict]) -> dict:
        """The cached value itself, refreshed when the file's signature changes."""
        with self._lock:
            from _bootstrap.owned_paths import UnsafeFilesystemLayoutError
            try:
                signature = _signature(path, self._root)
            except UnsafeFilesystemLayoutError:
                self._cache.pop(name, None)
                raise
            cached = self._cache.get(name)
            if cached is not None and cached.signature == signature:
                ready = (router_version_matches(self._root, cached.value) if name == "router"
                         else cached.value.get("meta", {}).get("index_version") == INDEX_VERSION)
                if ready:
                    return cached.value
                self._cache.pop(name, None)
            for _attempt in range(self._MAX_STABILITY_ATTEMPTS):
                before = _signature(path, self._root)
                value = loader()
                after = _signature(path, self._root)
                if before == after:
                    # The loader keeps no reference to a fresh parse, so it is cached as it is.
                    self._cache[name] = _CachedSnapshot(after, value)
                    return value
            raise DerivedSnapshotChangedError(
                f"{name} derived snapshot changed during "
                f"{self._MAX_STABILITY_ATTEMPTS} consecutive loads"
            )


def _signature(path: Path, root: Path) -> tuple[int, int, int, int] | None:
    from _bootstrap.owned_paths import owned_file
    try:
        path = owned_file(root, path.relative_to(root))
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
