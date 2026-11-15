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
        return self.resolve(self.verify_credential(bearer, surface=surface))

    def verify_credential(self, bearer: str, *, surface: EntrySurface) -> VerifiedRemoteCredential:
        """Verify presented material without independently resolving a policy owner."""
        try:
            return self._credentials.verify(bearer, resource_id=self._resource_id, surface=surface)
        except RemoteCredentialError as error:
            raise self._credential_error(error) from None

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

    def _authority_supplier(self, credential):
        """Retain terminal credential rejection for one logical owner lifetime."""
        ended = False
        owner_lock = threading.RLock()

        def current():
            nonlocal ended
            with owner_lock:
                if ended:
                    raise RemoteAuthorityError("context_changed", "Remote owner authority ended; start a fresh owner.")
                try:
                    return self.resolve(credential)
                except RemoteAuthorityError as error:
                    if error.reason in {"authentication", "context_changed"}:
                        ended = True
                    raise

        return current

    def _consent_identity(self, resolved, *, context_id, kind):
        return ConsentIdentity(self._resource_id, str(self._root), resolved.principal,
            context_id, kind, resolved.permission_generation,
            f"{self._service_generation}:{self._catalogue.interface_epoch}:{self._catalogue.fingerprint}")

    @staticmethod
    def _owner_kind(credential):
        return "mcp-instance" if credential.surface is EntrySurface.MCP else "cli-job"

    def bind_owner(self, credential: VerifiedRemoteCredential, *, owner):
        """Bind a real service-private owner, retained across caller reconnects."""
        return RemoteOwnerAuthority(self, credential, owner=owner)


class RemoteOwnerAuthority:
    """One fixed remote credential and private owner, independent of connections."""

    def __init__(self, resolver: RemoteAuthorisationResolver, credential: VerifiedRemoteCredential, *, owner):
        from _bootstrap.consent_owner import ConsentOwner

        if not isinstance(owner, ConsentOwner):
            raise ValueError("Remote composition requires a service-private consent owner.")
        self._resolver = resolver
        self._current = resolver._authority_supplier(credential)
        authority = self._current()
        if owner.identity.vault_root != str(resolver._root):
            raise ValueError("Remote owner belongs to another Brain.")
        # Bind once, rather than permitting a new supplier to forget this
        # owner's terminal authentication rejection. Reconnects retain this
        # object; they open another private connection, never another binding.
        key = "identity/remote-authority"
        snapshot = owner.store.snapshot((key,))
        registration = {"schema": "brain.remote-owner-authority/1",
            "resource_id": resolver._resource_id,
            "credential_id": authority.credential.credential_id,
            "credential_generation": authority.credential.generation,
            "surface": authority.credential.surface.value,
            "service_generation": resolver._service_generation}
        if key in snapshot.values or not owner.store.compare_exchange(snapshot.versions, {key: registration}):
            raise ValueError("Remote owner is already bound; retain its existing authority.")
        self.owner = owner
        self.kind = resolver._owner_kind(authority.credential)
        self.context_id = owner.identity.context_id

    @property
    def vault_root(self):
        return self._resolver._root

    @property
    def resource_id(self):
        return self._resolver._resource_id

    @property
    def catalogue(self):
        return self._resolver._catalogue

    def current(self):
        """Refuse ended owners before checking the pinned credential and current grants."""
        # Owner closure ends every connection and cannot be repaired by bearer
        # authentication. A replacement composer must retain this bound object.
        self.owner.store.snapshot(())
        return self._current()

    def authenticate_presented(self, bearer: str, *, surface: EntrySurface):
        """Check caller proof through this owner's retained policy authority.

        This also verifies captured closing owners without reopening consent.
        Live invocation admission must still use current() and the owner store.
        """
        presented = self._resolver.verify_credential(bearer, surface=surface)
        authority = self._current()
        if presented != authority.credential:
            raise RemoteAuthorityError("authentication", "Presented credential does not match this remote owner.")
        return authority

    def require_command(self, authority, command_id):
        self._resolver.require_command(authority, command_id)

    def consent_identity(self, resolved):
        return self._resolver._consent_identity(resolved, context_id=self.context_id, kind=self.kind)

    def refresh(self):
        """Refresh effect/disclosure authority without reopening the owner or granting consent."""
        authority = self.current()
        return self.consent_identity(authority.resolved), authority.resolved.policy
