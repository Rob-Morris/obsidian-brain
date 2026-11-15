"""Service-private remote credential verification, independent of Brain grants.

Issuance and revocation are storage operations for an already-authorised host
administrator. They do not authenticate that administrator or grant a profile.
The application composer separately resolves the current registered operator.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from typing import Callable

import config
from _bootstrap import private_files
from brain_connection import EntrySurface, ProfileError, RemoteCredential
from brain_connection._secrets import secret_digest


_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_BINDING = re.compile(r"sha256:[0-9a-f]{64}\Z")
_MAX_RECORD_BYTES = 8192
_SCHEMA = "brain.remote-credential/1"
_REVOCATION_SCHEMA = "brain.remote-credential-revocation/1"


class RemoteCredentialError(ValueError):
    """Safe admission failure; no bearer material or backend paths are included."""

    def __init__(self, code: str):
        messages = {
            "invalid_credential": "Remote credential is invalid for this service and surface.",
            "invalid_request": "Remote credential registration is invalid.",
            "revoked": "Remote credential has been revoked.",
            "expired": "Remote credential has expired.",
            "changed": "Remote credential registration changed; open a fresh owner.",
            "conflict": "Remote credential identity is already registered or revoked.",
            "unavailable": "Private credential state could not be verified.",
        }
        super().__init__(messages[code])
        self.code = code


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RemoteCredentialError("invalid_credential")
    return value


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise RemoteCredentialError("invalid_request")
    return value.astimezone(timezone.utc)


def _unique_fields(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class VerifiedRemoteCredential:
    """Private proof pinned to an immutable registration, not a permission grant."""

    resource_id: str
    credential_id: str
    surface: EntrySurface
    binding: config.OperatorAuthenticationBinding
    generation: str
    expires_at: datetime | None
    _issuer: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class CredentialRegistration:
    """Read-only administration metadata, never bearer or live authority."""

    credential_id: str
    resource_id: str
    surface: EntrySurface
    operator_id: str
    expires_at: datetime | None
    revoked: bool
    revision: str


class CredentialRegistry:
    """Read bounded private records and retain create-once revocation markers."""

    def __init__(self, directory: Path, *, clock: Callable[[], datetime] | None = None):
        self._directory = Path(directory)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._issuer = object()
        self._require_private_directory()

    def _require_private_directory(self):
        try:
            private_files.validate_existing_dir(self._directory)
        except OSError:
            raise RemoteCredentialError("unavailable") from None

    def _read(self, path: Path, *, missing_ok=False):
        self._require_private_directory()
        try:
            descriptor = private_files.open_private_file(path)
        except OSError as error:
            if error.errno == errno.ENOENT:
                if missing_ok:
                    return None
                raise RemoteCredentialError("invalid_credential") from None
            raise RemoteCredentialError("unavailable") from None
        try:
            before = _signature(os.fstat(descriptor))
            if before[4] > _MAX_RECORD_BYTES:
                raise RemoteCredentialError("unavailable")
            data = bytearray()
            while len(data) <= _MAX_RECORD_BYTES:
                chunk = os.read(descriptor, min(4096, _MAX_RECORD_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            after = _signature(os.fstat(descriptor))
            named = _signature(path.stat(follow_symlinks=False))
            if before != after or after != named or len(data) > _MAX_RECORD_BYTES:
                raise RemoteCredentialError("unavailable")
        except OSError:
            raise RemoteCredentialError("unavailable") from None
        finally:
            os.close(descriptor)
        try:
            value = json.loads(data, object_pairs_hook=_unique_fields)
        except (ValueError, UnicodeError, RecursionError):
            raise RemoteCredentialError("unavailable") from None
        if not isinstance(value, dict):
            raise RemoteCredentialError("unavailable")
        generation = "sha256:" + hashlib.sha256(
            bytes(data) + json.dumps(after, separators=(",", ":")).encode()).hexdigest()
        return value, generation

    def _revoked(self, credential_id):
        result = self._read(self._directory / (credential_id + ".revoked"), missing_ok=True)
        if result is None:
            return False
        value, _generation = result
        if value != {"schema": _REVOCATION_SCHEMA, "credential_id": credential_id}:
            raise RemoteCredentialError("unavailable")
        return True

    def _read_registration(self, credential_id):
        credential_id = _identifier(credential_id)
        value, generation = self._read(self._directory / (credential_id + ".json"))
        fields = {"schema", "resource_id", "credential_id", "surface", "operator_id",
                  "registration_fingerprint", "secret_digest", "expires_at"}
        if set(value) != fields or value["schema"] != _SCHEMA or value["credential_id"] != credential_id:
            raise RemoteCredentialError("unavailable")
        try:
            from uuid import UUID
            if not isinstance(value["resource_id"], str) or str(UUID(value["resource_id"])) != value["resource_id"]:
                raise ValueError("invalid resource")
            surface = EntrySurface(value["surface"])
            if not isinstance(value["registration_fingerprint"], str) or not _BINDING.fullmatch(value["registration_fingerprint"]):
                raise ValueError("invalid binding")
            binding = config.OperatorAuthenticationBinding("registered-key", value["operator_id"],
                                                           value["registration_fingerprint"])
            if not isinstance(value["secret_digest"], str) or not _DIGEST.fullmatch(value["secret_digest"]):
                raise ValueError("invalid digest")
            expiry = None if value["expires_at"] is None else _utc(datetime.fromisoformat(value["expires_at"]))
            if expiry is not None and value["expires_at"] != expiry.isoformat():
                raise ValueError("noncanonical expiry")
        except (ValueError, TypeError):
            raise RemoteCredentialError("unavailable") from None
        verified = VerifiedRemoteCredential(value["resource_id"], credential_id, surface,
                                            binding, generation, expiry, self._issuer)
        return verified, value["secret_digest"]

    def _load(self, credential_id):
        credential_id = _identifier(credential_id)
        if self._revoked(credential_id):
            raise RemoteCredentialError("revoked")
        verified, digest = self._read_registration(credential_id)
        if self._revoked(credential_id):
            raise RemoteCredentialError("revoked")
        if verified.expires_at is not None and _utc(self._clock()) >= verified.expires_at:
            raise RemoteCredentialError("expired")
        return verified, digest

    def inspect_registration(self, credential_id: str) -> CredentialRegistration:
        """Bounded metadata for an already-authorised administrator's preview.

        Expiry/revocation do not prevent inspection or revocation. This method
        never authenticates a bearer; verify/revalidate retain all live checks.
        """
        verified, _digest = self._read_registration(credential_id)
        revoked = self._revoked(verified.credential_id)
        revision = "sha256:" + hashlib.sha256(
            (verified.generation + ":" + str(revoked)).encode("ascii")).hexdigest()
        return CredentialRegistration(verified.credential_id, verified.resource_id,
            verified.surface, verified.binding.operator_id, verified.expires_at, revoked, revision)

    def issue(self, credential: RemoteCredential, binding: config.OperatorAuthenticationBinding,
              *, expires_at: datetime | None = None) -> None:
        """Persist verifier material once; caller must already authorise administration."""
        if (not isinstance(credential, RemoteCredential)
                or not isinstance(binding, config.OperatorAuthenticationBinding)
                or binding.kind != "registered-key"
                or not isinstance(binding.registration_fingerprint, str)
                or not _BINDING.fullmatch(binding.registration_fingerprint)):
            raise RemoteCredentialError("invalid_request")
        expiry = None if expires_at is None else _utc(expires_at)
        if expiry is not None and expiry <= _utc(self._clock()):
            raise RemoteCredentialError("invalid_request")
        if self._revoked(credential.credential_id):
            raise RemoteCredentialError("conflict")
        value = {"schema": _SCHEMA, "resource_id": credential.resource_id,
                 "credential_id": credential.credential_id, "surface": credential.surface.value,
                 "operator_id": binding.operator_id,
                 "registration_fingerprint": binding.registration_fingerprint,
                 "secret_digest": secret_digest(credential.secret),
                 "expires_at": None if expiry is None else expiry.isoformat()}
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        if len(data) > _MAX_RECORD_BYTES:
            raise RemoteCredentialError("invalid_request")
        self._require_private_directory()
        try:
            private_files.create_secret(self._directory / (credential.credential_id + ".json"), data)
        except OSError as error:
            code = "conflict" if error.errno == errno.EEXIST else "unavailable"
            raise RemoteCredentialError(code) from None

    def verify(self, bearer: str, *, resource_id: str, surface: EntrySurface) -> VerifiedRemoteCredential:
        """Authenticate current material with no local/keyless/default fallback."""
        if not isinstance(bearer, str) or len(bearer) > 108 or bearer.count(".") != 1:
            raise RemoteCredentialError("invalid_credential")
        identifier, secret = bearer.split(".")
        try:
            credential = RemoteCredential(resource_id, surface, identifier, secret)
        except (ProfileError, TypeError):
            raise RemoteCredentialError("invalid_credential") from None
        verified, digest = self._load(identifier)
        supplied = secret_digest(credential.secret)
        matches = hmac.compare_digest(supplied, digest)
        if (not matches or verified.resource_id != resource_id or verified.surface != surface):
            raise RemoteCredentialError("invalid_credential")
        return verified

    def revalidate(self, verified: VerifiedRemoteCredential) -> VerifiedRemoteCredential:
        """Check the pinned record again, never adopting replacement authority."""
        if not isinstance(verified, VerifiedRemoteCredential) or verified._issuer is not self._issuer:
            raise RemoteCredentialError("invalid_credential")
        try:
            current, _digest = self._load(verified.credential_id)
        except RemoteCredentialError as error:
            if error.code == "invalid_credential":
                raise RemoteCredentialError("revoked") from None
            raise
        if current != verified:
            raise RemoteCredentialError("changed")
        return current

    def revoke(self, credential_id: str) -> None:
        """Create permanent revocation evidence without replacing the base record."""
        credential_id = _identifier(credential_id)
        if self._revoked(credential_id):
            return
        # Revoking expired registrations remains supported.
        self._read(self._directory / (credential_id + ".json"))
        data = json.dumps({"schema": _REVOCATION_SCHEMA, "credential_id": credential_id},
                          sort_keys=True, separators=(",", ":")).encode()
        try:
            private_files.create_secret(self._directory / (credential_id + ".revoked"), data)
        except OSError as error:
            if error.errno == errno.EEXIST and self._revoked(credential_id):
                return
            raise RemoteCredentialError("unavailable") from None
