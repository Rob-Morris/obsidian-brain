"""Private immutable recovery locators; never resume a live remote owner.

The installer supplies an existing private directory. This module selects no XDG
root, creates no registry and stores neither live proofs nor invocation bodies.
Only the real client integration can enforce publication before network effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import stat
from threading import RLock
from uuid import UUID, uuid4

from _bootstrap import private_files
from _bootstrap.file_lock import MutationLockError, exclusive_file_lock
from ._credentials import EntrySurface
from ._profile import ConnectionProfile
from ._secrets import validate_secret

_SCHEMA = "brain.remote-recovery/1"
_MAX_RECORD_BYTES = 4096
_MAX_RECORDS = 4096
_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_LOCK = ".recovery.lock"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_HOLDER = re.compile(r"[0-9a-f]{64}\Z")
_MAX_INTEGER = (1 << 63) - 1


class RecoveryRecordError(ValueError):
    """Fixed local refusal; no private fields or filesystem paths are disclosed."""

    def __init__(self, code="invalid"):
        self.code = code
        super().__init__({
            "invalid": "Private recovery record is invalid or mismatched.",
            "unavailable": "Private recovery storage is unavailable; no invocation may be sent.",
            "capacity": "Private recovery storage is full; explicitly forget completed owner records.",
        }[code])


def _uuid(value):
    if not isinstance(value, str):
        raise RecoveryRecordError()
    try:
        if str(UUID(value)) != value:
            raise ValueError()
    except ValueError:
        raise RecoveryRecordError() from None


def _selector(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RecoveryRecordError()


def _digest(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise RecoveryRecordError()


def _integer(value):
    if type(value) is not int or not 1 <= value <= _MAX_INTEGER:
        raise RecoveryRecordError()


def _holder(value):
    if value is not None:
        if not isinstance(value, str) or not _HOLDER.fullmatch(value):
            raise RecoveryRecordError()


@dataclass(frozen=True, slots=True)
class OwnerRecoveryRecord:
    """Explicitly selected recovery scope; original key/profile are provenance."""

    record_id: str
    resource_id: str
    profile_fingerprint: str
    surface: EntrySurface
    original_credential_id: str
    service_generation: str
    owner_id: str
    recovery_proof: str = field(repr=False)
    result_session: str | None = field(default=None, repr=False)

    def __post_init__(self):
        _uuid(self.record_id)
        _uuid(self.resource_id)
        _digest(self.profile_fingerprint)
        if not isinstance(self.surface, EntrySurface):
            raise RecoveryRecordError()
        if (not isinstance(self.original_credential_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.original_credential_id)):
            raise RecoveryRecordError()
        _selector(self.service_generation)
        _selector(self.owner_id)
        try:
            validate_secret(self.recovery_proof)
        except ValueError:
            raise RecoveryRecordError() from None
        _holder(self.result_session)


@dataclass(frozen=True, slots=True)
class InvocationIntent:
    """Digest/contract evidence written before sending; not a replay payload."""

    record_id: str
    owner_record_id: str
    sequence: int
    command_id: str
    command_version: int
    request_schema_digest: str
    result_schema_digest: str
    request_digest: str
    result_session: str | None = field(default=None, repr=False)

    def __post_init__(self):
        _uuid(self.record_id)
        _uuid(self.owner_record_id)
        _integer(self.sequence)
        _integer(self.command_version)
        if (not isinstance(self.command_id, str)
                or not 0 < len(self.command_id) <= 128
                or any(ord(character) < 32 or ord(character) > 126 for character in self.command_id)):
            raise RecoveryRecordError()
        for digest in (self.request_schema_digest, self.result_schema_digest, self.request_digest):
            _digest(digest)
        _holder(self.result_session)


@dataclass(frozen=True, slots=True)
class AcceptedInvocation:
    """A locator for one exact intent; no final outcome/body is retained here."""

    record_id: str
    owner_record_id: str
    sequence: int
    invocation_id: str
    request_digest: str

    def __post_init__(self):
        for value in (self.record_id, self.owner_record_id):
            _uuid(value)
        _integer(self.sequence)
        _selector(self.invocation_id)
        _digest(self.request_digest)


_MODELS = {"owner": OwnerRecoveryRecord, "intent": InvocationIntent,
           "accepted": AcceptedInvocation}
_KINDS = {model: kind for kind, model in _MODELS.items()}


def _encode(record):
    return json.dumps({"schema": _SCHEMA, "kind": _KINDS[type(record)],
                       **asdict(record)}, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RecoveryRecordError()
        result[key] = value
    return result


def _invalid_constant(_):
    raise RecoveryRecordError()


def _decode(data):
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                           parse_constant=_invalid_constant)
        if not isinstance(value, dict) or value.pop("schema", None) != _SCHEMA:
            raise RecoveryRecordError()
        model = _MODELS.get(value.pop("kind", None))
        if model is None:
            raise RecoveryRecordError()
        if model is OwnerRecoveryRecord:
            value["surface"] = EntrySurface(value["surface"])
        return model(**value)  # Unknown/missing fields fail, including all live/body/outcome fields.
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError):
        raise RecoveryRecordError() from None


class RecoveryRecords:
    """Create-once records in one explicit installer-owned private directory.

    Selection is by a locally generated record UUID, never by public invocation
    ID. Reading a record restores no allocator, live proof or consent authority.
    One fixed lock protects quota checks/publication across client processes.
    """

    def __init__(self, private_directory: Path):
        path = Path(private_directory)
        if not path.is_absolute():
            raise RecoveryRecordError()
        self._directory = path
        self._thread_lock = RLock()
        try:
            private_files.validate_existing_dir(path)
            try:
                private_files.create_secret(path / _LOCK, b"")
            except private_files.PrivateFileError as exc:
                if exc.errno != errno.EEXIST:
                    raise
            self._validate_lock()
            info = path.stat(follow_symlinks=False)
            self._directory_identity = (info.st_dev, info.st_ino)
        except OSError:
            raise RecoveryRecordError("unavailable") from None

    def _validate_lock(self):
        descriptor = private_files.open_private_file(self._directory / _LOCK)
        try:
            if os.fstat(descriptor).st_nlink != 1:
                raise RecoveryRecordError("unavailable")
        finally:
            os.close(descriptor)

    @contextmanager
    def _locked(self):
        try:
            with self._thread_lock:
                private_files.validate_existing_dir(self._directory)
                info = self._directory.stat(follow_symlinks=False)
                if (info.st_dev, info.st_ino) != self._directory_identity:
                    raise RecoveryRecordError("unavailable")
                self._validate_lock()
                with exclusive_file_lock(self._directory / _LOCK, timeout=1.0,
                        follow_symlinks=False, create_parent=False, single_link=True):
                    yield
        except (OSError, MutationLockError):
            raise RecoveryRecordError("unavailable") from None

    def _path(self, record_id, kind):
        _uuid(record_id)
        if kind not in _MODELS:
            raise RecoveryRecordError()
        return self._directory / (record_id + "." + kind + ".json")

    def _read(self, record_id, kind):
        descriptor = private_files.open_private_file(self._path(record_id, kind))
        try:
            data = bytearray()
            while len(data) <= _MAX_RECORD_BYTES:
                chunk = os.read(descriptor, _MAX_RECORD_BYTES + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
        finally:
            os.close(descriptor)
        if len(data) > _MAX_RECORD_BYTES:
            raise RecoveryRecordError()
        record = _decode(bytes(data))
        if record.record_id != record_id or type(record) is not _MODELS[kind]:
            raise RecoveryRecordError()
        return record

    def _inventory(self):
        """Bound traversal and count all non-lock bytes, including failed stages.

        A leftover stage is charged but never adopted. Explicit installer/local
        maintenance can remove it; records in an unknown layout are not pruned.
        """
        paths, total, entries = [], 0, 0
        with os.scandir(self._directory) as inventory:
            for entry in inventory:
                if entry.name == _LOCK:
                    continue
                entries += 1
                if entries > _MAX_RECORDS + 1:
                    raise RecoveryRecordError("capacity")
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise RecoveryRecordError("unavailable")
                total += info.st_size
                if total > _MAX_TOTAL_BYTES + _MAX_RECORD_BYTES:
                    raise RecoveryRecordError("capacity")
                if entry.name.startswith(".brain-private-"):
                    continue
                parts = entry.name.split(".")
                if len(parts) != 3 or parts[1] not in _MODELS or parts[2] != "json":
                    raise RecoveryRecordError("unavailable")
                record_id, kind, _ = parts
                _uuid(record_id)
                paths.append((record_id, kind))
        return paths, entries, total

    def _publish(self, record):
        data = _encode(record)
        if len(data) > _MAX_RECORD_BYTES:
            raise RecoveryRecordError()
        _, count, size = self._inventory()
        if count >= _MAX_RECORDS or size + len(data) > _MAX_TOTAL_BYTES:
            raise RecoveryRecordError("capacity")
        private_files.create_secret(self._path(record.record_id, _KINDS[type(record)]), data)
        return record

    def remember_owner(self, *, profile: ConnectionProfile, surface: EntrySurface,
                       original_credential_id: str, service_generation: str,
                       owner_id: str, recovery_proof: str,
                       result_session: str | None = None) -> OwnerRecoveryRecord:
        """Publish recovery scope before use; keep the live proof in client memory only."""
        if not isinstance(profile, ConnectionProfile):
            raise RecoveryRecordError()
        record = OwnerRecoveryRecord(str(uuid4()), profile.resource_id, profile.fingerprint,
            surface, original_credential_id, service_generation, owner_id,
            recovery_proof, result_session)
        with self._locked():
            return self._publish(record)

    def select_owner(self, record_id: str, *, resource_id: str,
                     surface: EntrySurface) -> OwnerRecoveryRecord:
        """Require explicit local selection and the intended resource and surface.

        Original credential/profile fingerprints remain provenance, so explicit
        current-key reissuance does not discard the old recovery namespace.
        """
        _uuid(resource_id)
        _uuid(record_id)
        if not isinstance(surface, EntrySurface):
            raise RecoveryRecordError()
        with self._locked():
            record = self._read(record_id, "owner")
            if (not isinstance(record, OwnerRecoveryRecord)
                    or record.resource_id != resource_id or record.surface != surface):
                raise RecoveryRecordError()
            return record

    def _owner(self, selected):
        if (not isinstance(selected, OwnerRecoveryRecord)
                or self._read(selected.record_id, "owner") != selected):
            raise RecoveryRecordError()

    def remember_intent(self, owner: OwnerRecoveryRecord, *, sequence: int,
                        command_id: str, command_version: int,
                        request_schema_digest: str, result_schema_digest: str,
                        request_digest: str,
                        result_session: str | None = None) -> InvocationIntent:
        """Persist one attempt's identity before send, without retaining its payload."""
        if not isinstance(owner, OwnerRecoveryRecord):
            raise RecoveryRecordError()
        record = InvocationIntent(str(uuid4()), owner.record_id, sequence,
            command_id, command_version, request_schema_digest, result_schema_digest,
            request_digest, result_session)
        with self._locked():
            self._owner(owner)
            return self._publish(record)

    def select_intent(self, record_id: str, *, owner: OwnerRecoveryRecord) -> InvocationIntent:
        """Read only an exact locally selected intent bound to the selected owner."""
        _uuid(record_id)
        with self._locked():
            self._owner(owner)
            record = self._read(record_id, "intent")
            if not isinstance(record, InvocationIntent) or record.owner_record_id != owner.record_id:
                raise RecoveryRecordError()
            return record

    def remember_acceptance(self, intent: InvocationIntent, *, owner: OwnerRecoveryRecord,
                            sequence: int, invocation_id: str,
                            request_digest: str) -> AcceptedInvocation:
        """Bind the server locator create-once to that intent; conflicting evidence refuses."""
        if not isinstance(owner, OwnerRecoveryRecord) or not isinstance(intent, InvocationIntent):
            raise RecoveryRecordError()
        # The local intent UUID identifies its one accepted locator too. Fixed
        # kind suffixes keep create-once idempotence without a body scan/index.
        record = AcceptedInvocation(intent.record_id, owner.record_id,
                                    sequence, invocation_id, request_digest)
        with self._locked():
            self._owner(owner)
            if (self._read(intent.record_id, "intent") != intent or intent.owner_record_id != owner.record_id
                    or sequence != intent.sequence or request_digest != intent.request_digest):
                raise RecoveryRecordError()
            try:
                existing = self._read(record.record_id, "accepted")
            except private_files.PrivateFileError as exc:
                if exc.errno != errno.ENOENT:
                    raise
            else:
                if existing != record:
                    raise RecoveryRecordError()
                return existing
            return self._publish(record)

    def select_acceptance(self, record_id: str, *, owner: OwnerRecoveryRecord) -> AcceptedInvocation:
        """Recheck stored acceptance against its original intent without restoring execution."""
        _uuid(record_id)
        with self._locked():
            self._owner(owner)
            record = self._read(record_id, "accepted")
            if not isinstance(record, AcceptedInvocation) or record.owner_record_id != owner.record_id:
                raise RecoveryRecordError()
            intent = self._read(record.record_id, "intent")
            if (not isinstance(intent, InvocationIntent) or intent.owner_record_id != owner.record_id
                    or intent.sequence != record.sequence or intent.request_digest != record.request_digest):
                raise RecoveryRecordError()
            return record

    def owners_for_profile(self, profile: ConnectionProfile) -> tuple[OwnerRecoveryRecord, ...]:
        """Bounded local inventory for explicit installed-connection removal only.

        This restores no live proof/allocator and proves no remote closure.
        Malformed/foreign owner records or unknown layout refuse the whole
        observation; callers preserve evidence and use authenticated controls.
        """
        if not isinstance(profile, ConnectionProfile):
            raise RecoveryRecordError()
        with self._locked():
            owners = tuple(self._read(record_id, kind)
                           for record_id, kind in self._inventory()[0] if kind == "owner")
            if any(record.resource_id != profile.resource_id
                   or record.profile_fingerprint != profile.fingerprint for record in owners):
                raise RecoveryRecordError()
            return tuple(sorted(owners, key=lambda record: record.record_id))

    def forget_owner(self, selected: OwnerRecoveryRecord) -> None:
        """Explicitly forget only a validated selected family, owner last.

        No remote close, receipt deletion, holder revocation or secure erase is
        implied. The caller must finish its live use/recovery needs first.
        """
        with self._locked():
            self._owner(selected)
            records = [self._read(record_id, kind) for record_id, kind in self._inventory()[0]]
            children = [record for record in records
                if isinstance(record, (InvocationIntent, AcceptedInvocation))
                and record.owner_record_id == selected.record_id]
            intents = {record.record_id: record for record in children
                       if isinstance(record, InvocationIntent)}
            for record in children:
                if isinstance(record, AcceptedInvocation):
                    intent = intents.get(record.record_id)
                    if (intent is None or intent.sequence != record.sequence
                            or intent.request_digest != record.request_digest):
                        raise RecoveryRecordError()
            for model in (AcceptedInvocation, InvocationIntent):
                for record in children:
                    if isinstance(record, model):
                        self._path(record.record_id, _KINDS[type(record)]).unlink()
            self._path(selected.record_id, "owner").unlink()
