"""Strict remote identity and catalogue admission over canonical Brain policy.

No request may supply a principal, profile, root or effective projection. These
values come from the fixed service and its verified credential. This owner is
private host composition, not a remotely callable administration interface.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
from pathlib import Path
import threading

import config as brain_config
from brain_connection import EntrySurface
from _application.consent import ConsentError, ConsentIdentity
from _application.types import Locality, Projection
from .authorisation_config import (ResolvedAuthorisation, authorisation_config_signature,
    read_authorisation_sources, resolve_authorisation_sources)
from .remote_credentials import CredentialRegistry, RemoteCredentialError, VerifiedRemoteCredential


class RemoteAuthorityError(ConsentError):
    """Remote admission refused without disclosing protected configuration."""


@dataclass(frozen=True, slots=True)
class RemoteAuthorisation:
    credential: VerifiedRemoteCredential = field(repr=False)
    resolved: ResolvedAuthorisation = field(repr=False)
    admissible_commands: frozenset[str]


class RemoteAuthorisationResolver:
    """Resolve current remote authority, including refresh at effect/disclosure guards."""

    def __init__(self, *, vault_root: Path, resource_id: str, service_generation: str,
                 catalogue, credentials: CredentialRegistry):
        if not isinstance(service_generation, str) or not service_generation.strip() or len(service_generation) > 128:
            raise ValueError("A private service generation is required.")
        if not vault_root.is_absolute() or vault_root.is_symlink():
            raise ValueError("Remote Brain root must be an explicit regular absolute directory.")
        root = vault_root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Remote Brain root must be a directory.")
        self._root = root
        self._root_identity = self._root_stamp()
        self._resource_id, self._service_generation = resource_id, service_generation
        self._catalogue, self._credentials = catalogue, credentials
        self._entries = {entry.command_id: entry for entry in catalogue.entries}
        self._sources = None
        self._sources_lock = threading.RLock()

    def _root_stamp(self):
        info = self._root.lstat()
        return info.st_dev, info.st_ino

    def authenticate(self, bearer: str, *, surface: EntrySurface) -> RemoteAuthorisation:
        """Verify the credential before reading any Brain configuration or content."""
        try:
            credential = self._credentials.verify(bearer, resource_id=self._resource_id, surface=surface)
        except RemoteCredentialError as error:
            raise self._credential_error(error) from None
        return self.resolve(credential)

    def resolve(self, credential: VerifiedRemoteCredential) -> RemoteAuthorisation:
        """Revalidate a pinned credential and refresh explicit current profile/grants."""
        try:
            current = self._credentials.revalidate(credential)
        except RemoteCredentialError as error:
            raise self._credential_error(error) from None
        if current.resource_id != self._resource_id:
            raise RemoteAuthorityError("authentication", "Remote credential belongs to another service.")
        try:
            if self._root.is_symlink() or self._root_stamp() != self._root_identity:
                raise RemoteAuthorityError("context_changed", "Remote Brain root changed; service rebind is required.")
            with self._sources_lock:
                signature = authorisation_config_signature(self._root)
                if self._sources is None or self._sources.signature != signature:
                    self._sources = read_authorisation_sources(self._root, catalogue=self._catalogue)
                sources = self._sources
            resolved = resolve_authorisation_sources(sources, catalogue=self._catalogue,
                operator_key=None, delegated_binding=current.binding)
            # The canonical resolver has proved a unique registration. Reject its
            # local default-profile fallback before publishing remote authority.
            registration = next(item for item in sources.config["vault"]["operators"]
                                if item["id"] == current.binding.operator_id)
            profile = registration.get("profile")
            if not isinstance(profile, str) or not profile:
                raise RemoteAuthorityError("permission", "An explicit registered Brain profile is required.")
        except brain_config.OperatorBindingRevoked:
            raise RemoteAuthorityError("authentication", "Remote operator registration was revoked.") from None
        except (brain_config.ConfigError, OSError, ValueError, TypeError):
            raise RemoteAuthorityError("authority_unavailable", "Current Brain authority is unavailable.") from None
        projection = Projection.MCP if current.surface is EntrySurface.MCP else Projection.CLI
        admissible = frozenset(entry.command_id for entry in self._catalogue.entries
            if projection in entry.eligible_projections and entry.locality is Locality.SELECTED_BRAIN_LOCAL)
        policy = replace(resolved.policy, permissions=resolved.policy.permissions & admissible,
                         initial=resolved.policy.initial & admissible,
                         controls=resolved.policy.controls & admissible)
        generation = "sha256:" + hashlib.sha256("\n".join((resolved.permission_generation,
            current.generation, current.surface.value, self._service_generation)).encode()).hexdigest()
        resolved = replace(resolved, policy=policy, permission_generation=generation)
        try:
            self._credentials.revalidate(current)
        except RemoteCredentialError as error:
            raise self._credential_error(error) from None
        return RemoteAuthorisation(current, resolved, admissible)

    @staticmethod
    def _credential_error(error):
        reason = "authority_unavailable" if error.code == "unavailable" else "authentication"
        return RemoteAuthorityError(reason, "Remote credential state is unavailable or invalid.")

    def require_command(self, authority: RemoteAuthorisation, command_id: str) -> None:
        """Admit ordinary and nested targets before resolution or preparation I/O."""
        entry = self._entries.get(command_id)
        if entry is None:
            raise RemoteAuthorityError("unknown_command", "The requested command is not installed.")
        if entry.command_id not in authority.admissible_commands:
            raise RemoteAuthorityError("unsupported_remote", "Command is unavailable through this remote surface/locality.")
        if entry.command_id not in authority.resolved.policy.permissions:
            raise RemoteAuthorityError("permission", "Current Brain permissions deny this command.")

    def refresh_supplier(self, credential: VerifiedRemoteCredential, *, context_id: str, kind: str):
        """Bind an immutable host-chosen owner to current credential and Brain policy.

        The callback belongs on ConsentService.refresh and disclosure checks.
        Rejected remote credentials end this attachment permanently; a new
        credential or registration can establish only a fresh owner.
        """
        expected_kind = "mcp-instance" if credential.surface is EntrySurface.MCP else "cli-job"
        if kind != expected_kind:
            raise ValueError("Remote owner kind does not match credential surface.")
        ended = False
        owner_lock = threading.RLock()

        def current_authority():
            nonlocal ended
            if ended:
                raise RemoteAuthorityError("context_changed", "Remote owner authority ended; start a fresh owner.")
            try:
                authority = self.resolve(credential)
            except RemoteAuthorityError as error:
                if error.reason in {"authentication", "context_changed"}:
                    ended = True
                raise
            identity = ConsentIdentity(self._resource_id, str(self._root), authority.resolved.principal,
                context_id, kind, authority.resolved.permission_generation,
                f"{self._service_generation}:{self._catalogue.interface_epoch}:{self._catalogue.fingerprint}")
            return identity, authority.resolved.policy

        def refresh():
            with owner_lock:
                return current_authority()

        return refresh
