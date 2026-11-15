"""Local-only, empty-registry administrator bootstrap for remote installation.

Private administrative owner, not a remote command/permission fallback. It does
not create a service, issue remote credentials, install packages or change users.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import errno
import json
import os
from pathlib import Path

import config as brain_config
from _application.preparation import canonical_json, content_digest
from _bootstrap import private_files
from _bootstrap.consent_owner import validate_private_parent
from _bootstrap.owned_paths import owned_file
from _common import hash_key, is_brain_vault, safe_write, vault_mutation_lock
from _common._yaml import dump_mapping_text
from brain_connection._profile import _json
from brain_connection._secrets import generate_secret, validate_secret
from .authorisation_config import (
    is_registered_administrator, profile_permissions,
    read_authorisation_sources, resolve_authorisation_sources,
)


_KEY_SCHEMA = "brain.local-operator-key/1"
_MAX_KEY_FILE_BYTES = 4096


class BootstrapError(ValueError):
    """A fixed local refusal; diagnostics never include operator-key contents."""
    def __init__(self, code):
        self.code = code
        super().__init__({
            "invalid": "Local bootstrap configuration is invalid or unavailable.",
            "registered": "An operator registration already exists; use a current registered administrator.",
            "occupied": "The private key output already exists; bootstrap will not adopt or overwrite it.",
            "stale": "Bootstrap state changed after preview; obtain a fresh local preview.",
            "authority": "A current explicit registered administrator key is required.",
        }[code])


class BootstrapIncomplete(RuntimeError):
    """Retain private evidence; never delete a key that might now be registered."""

    def __init__(self, plan, *, registration_attempted):
        self.operator_id = plan.operator_id
        self.key_path = plan.key_path
        self.configuration_revision = plan.configuration_revision
        self.registration_attempted = registration_attempted
        super().__init__("Bootstrap did not complete; private output may remain. Inspect local key/configuration state before another change.")


def _operator_id(value):
    try:
        valid = (isinstance(value, str) and value == value.strip() and value
                 and len(value.encode("utf-8")) <= 64
                 and not any(ord(character) < 32 or ord(character) == 127 for character in value))
    except UnicodeError:
        valid = False
    if not valid:
        raise BootstrapError("invalid")
    return value


def _identity(path):
    information = path.stat(follow_symlinks=False)
    return information.st_dev, information.st_ino


@dataclass(frozen=True, slots=True)
class BootstrapPlan:
    """An empty-registry preview bound to one Brain inode and absent private key
    destination. Its revision records the proposed registration but grants no
    authority to apply it.
    """
    vault_root: Path
    root_identity: tuple[int, int]
    configuration_revision: str
    operator_id: str
    key_path: Path
    key_parent_identity: tuple[int, int]

    @property
    def revision(self):
        """Bind the administrator identity, configuration and private output parent to
        the reviewed preview without generating or including a key.
        """
        return content_digest(canonical_json({"schema": "brain.local-bootstrap-plan/1",
            "vault_root": str(self.vault_root), "root_identity": self.root_identity,
            "configuration_revision": self.configuration_revision, "operator_id": self.operator_id,
            "profile": "administrator", "key_path": str(self.key_path),
            "key_parent_identity": self.key_parent_identity}))


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    """Confirmed local administrator registration with the retained private key path;
    the key itself is never returned.
    """
    operator_id: str
    key_path: Path
    configuration_revision: str


@dataclass(frozen=True, slots=True)
class BootstrapInspection:
    """Read-only comparison of retained private key evidence with current registration.
    An unregistered or conflicting result never authorises takeover or implicit
    retry.
    """
    state: str  # registered_administrator | unregistered | conflict
    operator_id: str
    configuration_revision: str


class LocalRemoteAdministration:
    """Bind privileged local work to one explicit installed Brain and inode."""

    def __init__(self, *, vault_root: Path, catalogue):
        requested = Path(vault_root)
        if not requested.is_absolute() or requested.is_symlink():
            raise BootstrapError("invalid")
        root = requested.resolve(strict=True)
        if not root.is_dir() or not is_brain_vault(root):
            raise BootstrapError("invalid")
        self._root, self._catalogue = root, catalogue
        self._root_identity = _identity(root)

    def _sources(self):
        if (self._root.is_symlink() or self._root.resolve(strict=True) != self._root
                or not is_brain_vault(self._root) or _identity(self._root) != self._root_identity):
            raise BootstrapError("stale")
        # Reuse the owned configuration namespace; no redirected endpoints or
        # hardlinked shared config may become bootstrap write capabilities.
        owned_file(self._root, ".brain/config.yaml", missing_ok=True, single_link=True)
        return read_authorisation_sources(self._root, catalogue=self._catalogue)

    @staticmethod
    def _empty_registry(sources):
        registrations = sources.config.get("vault", {}).get("operators", [])
        if not isinstance(registrations, list):
            raise BootstrapError("invalid")
        if registrations:
            raise BootstrapError("registered")

    def _key_destination(self, path, *, must_be_absent):
        requested = Path(path)
        if not requested.is_absolute():
            raise BootstrapError("invalid")
        target = Path(os.path.abspath(requested))
        parent = validate_private_parent(self._root, target.parent)
        target = parent / target.name
        if must_be_absent:
            try:
                target.lstat()
            except FileNotFoundError:
                pass
            else:
                raise BootstrapError("occupied")
        return target, _identity(parent)

    def _bootstrap_plan(self, sources, *, operator_id, key_path):
        self._empty_registry(sources)
        _operator_id(operator_id)
        commands = frozenset(entry.command_id for entry in self._catalogue.entries)
        permissions = profile_permissions(sources.config, "administrator", commands=commands)
        controls = frozenset(entry.command_id for entry in self._catalogue.entries
                             if entry.initial_class.value == "control")
        if not controls <= permissions:
            raise BootstrapError("invalid")
        path, parent_identity = self._key_destination(key_path, must_be_absent=True)
        return BootstrapPlan(self._root, self._root_identity, sources.revision,
                             operator_id, path, parent_identity)

    def plan_bootstrap(self, *, operator_id: str, key_path: Path) -> BootstrapPlan:
        """Preview metadata only; generate no key and modify no configuration."""
        return self._bootstrap_plan(self._sources(), operator_id=operator_id, key_path=key_path)

    def check_bootstrap(self, plan: BootstrapPlan) -> BootstrapPlan:
        """Rebuild the preview against current empty-registry and destination facts,
        refusing any changed binding before private-key publication.
        """
        if not isinstance(plan, BootstrapPlan):
            raise BootstrapError("invalid")
        current = self.plan_bootstrap(operator_id=plan.operator_id, key_path=plan.key_path)
        if current != plan:
            raise BootstrapError("stale")
        return current

    def require_local_administrator(self, *, operator_key: str | None):
        """Current canonical actor for later local credential/setup writers.

        Such writers must call this under their mutation/revision guard at apply;
        the returned snapshot is not a reusable approval or a remote credential.
        """
        if not isinstance(operator_key, str) or not operator_key.strip():
            raise BootstrapError("authority")
        sources = self._sources()
        try:
            actor = resolve_authorisation_sources(sources, catalogue=self._catalogue,
                                                  operator_key=operator_key)
        except ValueError:
            raise BootstrapError("authority") from None
        if not is_registered_administrator(actor):
            raise BootstrapError("authority")
        return actor

    def apply_bootstrap(self, plan: BootstrapPlan, *, expected_revision: str) -> BootstrapResult:
        """Publish a fresh private key before registering its hash under the native
        vault mutation lock. A later failure preserves the key and reports
        uncertainty because registration may already have committed. Existing
        registrations and occupied output paths are never replaced.
        """
        if not isinstance(plan, BootstrapPlan) or expected_revision != plan.revision:
            raise BootstrapError("stale")
        output_attempted, registration_attempted = False, False
        try:
            with vault_mutation_lock(self._root, create_parent=False):
                self.check_bootstrap(plan)
                sources = self._sources()
                if sources.revision != plan.configuration_revision:
                    raise BootstrapError("stale")
                # This strong local operator key is not the friendly three-word tool
                # or a remote credential. Only its canonical hash enters shared YAML.
                key = generate_secret()
                shared = deepcopy(sources.layers[1])
                if shared.get("vault") is None:
                    shared["vault"] = {}
                shared.setdefault("vault", {})["operators"] = [{"id": plan.operator_id,
                    "profile": "administrator", "auth": {"type": "key", "hash": hash_key(key)}}]
                merged, _diagnostics = brain_config.merge_config_sources_with_diagnostics(
                    sources.layers[0], shared, sources.layers[2],
                    additional_valid_tools=frozenset(entry.command_id for entry in self._catalogue.entries))
                prospective = replace(sources, config=merged,
                                      layers=(sources.layers[0], shared, sources.layers[2]))
                actor = resolve_authorisation_sources(prospective, catalogue=self._catalogue, operator_key=key)
                if not is_registered_administrator(actor) or actor.operator_id != plan.operator_id:
                    raise BootstrapError("invalid")
                raw = json.dumps({"schema": _KEY_SCHEMA, "operator_id": plan.operator_id, "key": key},
                                 sort_keys=True, separators=(",", ":")).encode("ascii")
                destination, parent_identity = self._key_destination(plan.key_path, must_be_absent=True)
                if destination != plan.key_path or parent_identity != plan.key_parent_identity:
                    raise BootstrapError("stale")
                try:
                    output_attempted = True
                    private_files.create_secret(plan.key_path, raw)
                except private_files.PrivateFileError as error:
                    if error.errno == errno.EEXIST:
                        output_attempted = False
                        raise BootstrapError("occupied") from None
                    raise BootstrapIncomplete(plan, registration_attempted=False) from None
                registration_attempted = False
                # Even a naive external file edit after key publication must not
                # be overwritten using the earlier empty-registry observation.
                current = self._sources()
                if current.revision != plan.configuration_revision:
                    raise BootstrapError("stale")
                self._empty_registry(current)
                registration_attempted = True
                safe_write(current.paths[1], dump_mapping_text(shared),
                           bounds=self._root, follow_symlinks=False)
                confirmed = self.require_local_administrator(operator_key=key)
                if confirmed.operator_id != plan.operator_id:
                    raise BootstrapError("invalid")
                return BootstrapResult(plan.operator_id, plan.key_path, confirmed.revision)
        except BootstrapIncomplete:
            raise
        except Exception:
            if not output_attempted:
                raise
            raise BootstrapIncomplete(plan, registration_attempted=registration_attempted) from None

    def read_bootstrap_key(self, *, key_path: Path, operator_id: str) -> str:
        """Explicit local private-file handoff; callers never print this in plans."""
        _operator_id(operator_id)
        path, _parent_identity = self._key_destination(key_path, must_be_absent=False)
        descriptor = private_files.open_private_file(path)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                raw = handle.read(_MAX_KEY_FILE_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(raw) > _MAX_KEY_FILE_BYTES:
            raise BootstrapError("invalid")
        value = _json(raw)
        if (not isinstance(value, dict) or set(value) != {"schema", "operator_id", "key"}
                or value["schema"] != _KEY_SCHEMA or value["operator_id"] != operator_id):
            raise BootstrapError("invalid")
        try:
            return validate_secret(value["key"])
        except ValueError:
            raise BootstrapError("invalid") from None

    def inspect_bootstrap(self, *, key_path: Path, operator_id: str) -> BootstrapInspection:
        """Read-only inspection after a partial result; never retries bootstrap."""
        key = self.read_bootstrap_key(key_path=key_path, operator_id=operator_id)
        sources = self._sources()
        if not sources.config.get("vault", {}).get("operators", []):
            return BootstrapInspection("unregistered", operator_id, sources.revision)
        try:
            actor = resolve_authorisation_sources(sources, catalogue=self._catalogue, operator_key=key)
        except ValueError:
            state = "conflict"
        else:
            state = ("registered_administrator" if is_registered_administrator(actor)
                     and actor.operator_id == operator_id else "conflict")
        return BootstrapInspection(state, operator_id, sources.revision)
