"""local registered-administrator plans for remote verifier registration.

No remotely callable owner, secret argv, raw-token result or keyless fallback.
Private token output and registration are separate durable writes, never a
rollback-capable pair. Inspection is metadata only and grants no authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
from pathlib import Path

import config as brain_config
from _application.preparation import canonical_json, content_digest
from _bootstrap import private_files
from _bootstrap.consent_owner import validate_private_parent
from _common import vault_mutation_lock
from brain_connection import EntrySurface, RemoteCredential, write_credential, read_credential
from .authorisation_config import profile_permissions
from .remote_bootstrap import LocalRemoteAdministration
from .remote_credentials import CredentialRegistry
from .remote_host import administration_lock, read_host_configuration, _file_signature


class CredentialAdministrationError(ValueError):
    """A precise pre-effect refusal of local credential administration."""


class CredentialAdministrationIncomplete(RuntimeError):
    """Only local metadata: caller must inspect; no implicit retry or token deletion."""

    def __init__(self, *, credential_id, output_path=None, phase):
        self.credential_id, self.output_path, self.phase = credential_id, output_path, phase
        self.private_output_attempted = output_path is not None
        self.registration_attempted = phase in {"registration", "confirmation"}
        self.revocation_attempted = phase == "revocation"
        super().__init__("Credential administration did not complete; inspect private output and registration before another change.")


def _identity(path):
    value = path.stat(follow_symlinks=False)
    return value.st_dev, value.st_ino


def _utc(value):
    if value is not None:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise CredentialAdministrationError("Expiry must be a timezone-aware timestamp.")
        return value.astimezone(timezone.utc)
    return None


def _target_binding(actor, operator_id, catalogue):
    # Canonical configuration owns identity uniqueness and registration hashing.
    # No plaintext target key is requested or reconstructed by administration.
    entries = [item for item in brain_config._operators(actor.config) if item.get("id") == operator_id]
    if len(entries) != 1:
        raise CredentialAdministrationError("Target must name one existing unambiguous operator registration.")
    registration = entries[0]
    profile = registration.get("profile")
    if not isinstance(profile, str) or not profile:
        raise CredentialAdministrationError("Target requires an explicit current registered profile.")
    profile_permissions(actor.config, profile,
        commands=frozenset(entry.command_id for entry in catalogue.entries))
    return brain_config._registration_binding(registration)


@dataclass(frozen=True, slots=True)
class CredentialIssuePlan:
    """A secret-free preview for one existing operator and one CLI or MCP surface. It
    binds current host/admin state, expiry and an absent private output destination;
    it does not grant the operator new permissions.
    """
    state_directory: Path
    state_revision: str
    configuration_revision: str
    administrator_id: str
    operator_id: str
    surface: EntrySurface
    output_path: Path
    output_parent_identity: tuple[int, int]
    expires_at: datetime | None

    @property
    def revision(self):
        """Bind the credential recipient, surface, expiry and private output parent to
        current administrator and host configuration facts.
        """
        return content_digest(canonical_json({"schema": "brain.remote-credential-issue-plan/1",
            "state_directory": str(self.state_directory), "state_revision": self.state_revision,
            "configuration_revision": self.configuration_revision, "administrator_id": self.administrator_id,
            "operator_id": self.operator_id, "surface": self.surface.value, "output_path": str(self.output_path),
            "output_parent_identity": self.output_parent_identity,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat()}))


@dataclass(frozen=True, slots=True)
class CredentialRevokePlan:
    """Current registration metadata for revoking one credential, including whether its
    create-once revocation marker already exists.
    """
    state_directory: Path
    state_revision: str
    configuration_revision: str
    administrator_id: str
    credential_id: str
    registration_revision: str
    already_revoked: bool

    @property
    def revision(self):
        """Bind revocation to the inspected registration generation and current
        administrator/host state, rather than a reusable approval.
        """
        return content_digest(canonical_json({"schema": "brain.remote-credential-revoke-plan/1",
            "state_directory": str(self.state_directory), "state_revision": self.state_revision,
            "configuration_revision": self.configuration_revision, "administrator_id": self.administrator_id,
            "credential_id": self.credential_id, "registration_revision": self.registration_revision,
            "already_revoked": self.already_revoked}))


@dataclass(frozen=True, slots=True)
class CredentialAdministrationResult:
    """Confirmed issue/revocation metadata without a bearer or operator key. An issued
    private output remains separate from the service verifier record.
    """
    status: str
    credential_id: str
    resource_id: str
    surface: EntrySurface
    operator_id: str
    registration_revision: str
    output_path: Path | None = None


class LocalCredentialAdministration(LocalRemoteAdministration):
    """One explicit Brain, current local administrator and exact service state."""

    def _state(self, directory):
        directory = Path(directory)
        if not directory.is_absolute():
            raise CredentialAdministrationError("An explicit absolute service state is required.")
        validate_private_parent(self._root, directory)
        configuration = read_host_configuration(directory)
        if (configuration.vault_root != self._root or configuration.root_identity != self._root_identity):
            raise CredentialAdministrationError("Service state belongs to another Brain binding.")
        revision = content_digest(canonical_json({"configuration": configuration.to_wire(),
            "directory_identity": _identity(directory),
            "configuration_stamp": _file_signature((directory / "config.json").stat(follow_symlinks=False))}))
        private_files.validate_existing_dir(directory / "credentials")
        return configuration, revision

    def _output(self, path):
        path = Path(path)
        if not path.is_absolute():
            raise CredentialAdministrationError("An absolute private token output path is required.")
        parent = validate_private_parent(self._root, path.parent)
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise CredentialAdministrationError("Token output already exists; it will not be adopted or replaced.")
        return parent / path.name, _identity(parent)

    def plan_issue(self, *, state_directory, operator_key, operator_id, surface,
                   output_path, expires_at=None) -> CredentialIssuePlan:
        """Preview issuance only for a current registered administrator and an existing
        unambiguous operator. Validate future expiry, selected host binding and an
        absent private output without generating a credential.
        """
        actor = self.require_local_administrator(operator_key=operator_key)
        if not isinstance(surface, EntrySurface):
            raise CredentialAdministrationError("Choose the CLI or MCP credential surface explicitly.")
        _target_binding(actor, operator_id, self._catalogue)
        configuration, revision = self._state(state_directory)
        expiry = _utc(expires_at)
        if expiry is not None and expiry <= datetime.now(timezone.utc):
            raise CredentialAdministrationError("A newly issued credential must expire in the future.")
        output, parent_identity = self._output(output_path)
        return CredentialIssuePlan(Path(state_directory), revision, actor.revision, actor.operator_id,
            operator_id, surface, output, parent_identity, expiry)

    def check_issue(self, plan: CredentialIssuePlan, *, operator_key):
        """Re-read authority, host selection, expiry and output-parent identity; refuse
        a preview whose issue prerequisites have changed.
        """
        if not isinstance(plan, CredentialIssuePlan):
            raise CredentialAdministrationError("A native credential preview is required.")
        current = self.plan_issue(state_directory=plan.state_directory, operator_key=operator_key,
            operator_id=plan.operator_id, surface=plan.surface, output_path=plan.output_path,
            expires_at=plan.expires_at)
        if current != plan:
            raise CredentialAdministrationError("Credential preview is stale; inspect current state again.")
        return current

    def apply_issue(self, plan: CredentialIssuePlan, *, operator_key, expected_revision):
        """Publish the private token before its verifier, then confirm live
        verification under current administrator and host guards. Partial failures
        retain potentially registered material and report the last attempted phase
        instead of deleting evidence.
        """
        if not isinstance(plan, CredentialIssuePlan) or expected_revision != plan.revision:
            raise CredentialAdministrationError("Apply requires the exact native credential preview revision.")
        phase = None
        try:
            with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                self.check_issue(plan, operator_key=operator_key)
                configuration, _revision = self._state(plan.state_directory)
                credential = RemoteCredential.generate(configuration.profile.resource_id, plan.surface)
                phase = "private-output"
                # Only a freshly published private token can be registered. No
                # secret enters a plan, result DTO, process argument or log.
                write_credential(plan.output_path, credential)
                if (read_credential(plan.output_path, resource_id=configuration.profile.resource_id,
                                    surface=plan.surface) != credential
                        or _identity(plan.output_path.parent) != plan.output_parent_identity):
                    raise CredentialAdministrationError("The private token handoff changed before registration.")
                actor = self.require_local_administrator(operator_key=operator_key)
                _configuration, state_revision = self._state(plan.state_directory)
                if (actor.revision != plan.configuration_revision or actor.operator_id != plan.administrator_id
                        or state_revision != plan.state_revision):
                    raise CredentialAdministrationError("Authority or selected service changed before registration.")
                binding = _target_binding(actor, plan.operator_id, self._catalogue)
                phase = "registration"
                registry = CredentialRegistry(plan.state_directory / "credentials")
                registry.issue(credential, binding, expires_at=plan.expires_at)
                phase = "confirmation"
                registered = registry.inspect_registration(credential.credential_id)
                # This is a fresh explicit live verification, not a grant from
                # the metadata inspection operation.
                registry.verify(credential.bearer, resource_id=configuration.profile.resource_id,
                                surface=plan.surface)
                return CredentialAdministrationResult("issued", registered.credential_id,
                    registered.resource_id, registered.surface, registered.operator_id,
                    registered.revision, plan.output_path)
        except CredentialAdministrationIncomplete:
            raise
        except Exception:
            if phase is None:
                raise
            raise CredentialAdministrationIncomplete(credential_id=credential.credential_id,
                output_path=plan.output_path, phase=phase) from None

    def plan_revoke(self, *, state_directory, operator_key, credential_id) -> CredentialRevokePlan:
        """Preview one registration using current local administrator authority.
        Expired or already revoked credentials remain inspectable and revocable;
        another service resource is refused.
        """
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, revision = self._state(state_directory)
        registered = CredentialRegistry(Path(state_directory) / "credentials").inspect_registration(credential_id)
        if registered.resource_id != configuration.profile.resource_id:
            raise CredentialAdministrationError("Credential registration belongs to another service resource.")
        return CredentialRevokePlan(Path(state_directory), revision, actor.revision, actor.operator_id,
            registered.credential_id, registered.revision, registered.revoked)

    def check_revoke(self, plan: CredentialRevokePlan, *, operator_key):
        """Re-read the registration and administrator/host bindings so a stale
        revocation preview cannot silently target changed state.
        """
        if not isinstance(plan, CredentialRevokePlan):
            raise CredentialAdministrationError("A native revocation preview is required.")
        current = self.plan_revoke(state_directory=plan.state_directory, operator_key=operator_key,
                                   credential_id=plan.credential_id)
        if current != plan:
            raise CredentialAdministrationError("Revocation preview is stale; inspect current registration again.")
        return current

    def apply_revoke(self, plan: CredentialRevokePlan, *, operator_key, expected_revision):
        """Create the canonical revocation marker and confirm it under the native
        administration guards. This blocks future credential admission; it neither
        cancels accepted work nor removes private token evidence.
        """
        if not isinstance(plan, CredentialRevokePlan) or expected_revision != plan.revision:
            raise CredentialAdministrationError("Apply requires the exact native revocation preview revision.")
        revocation_attempted = False
        try:
            with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                self.check_revoke(plan, operator_key=operator_key)
                registry = CredentialRegistry(plan.state_directory / "credentials")
                revocation_attempted = True
                registry.revoke(plan.credential_id)
                registered = registry.inspect_registration(plan.credential_id)
                if not registered.revoked:
                    raise CredentialAdministrationError("Revocation could not be confirmed.")
                return CredentialAdministrationResult("already-revoked" if plan.already_revoked else "revoked",
                    registered.credential_id, registered.resource_id, registered.surface,
                    registered.operator_id, registered.revision)
        except CredentialAdministrationIncomplete:
            raise
        except Exception:
            if not revocation_attempted:
                raise
            raise CredentialAdministrationIncomplete(credential_id=plan.credential_id, phase="revocation") from None
