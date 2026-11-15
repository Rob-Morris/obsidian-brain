"""Private service metadata, never a replacement for owned receipts.

Acceptance is committed before the caller may dispatch; an accepted record without a canonical
receipt is UNKNOWN, never permission to retry. Recovery callers must authenticate
and authorise against CURRENT application policy before calling ``recover``.

SQLite opens paths, not private_files' validated descriptors. The caller must
provide a service-owned private directory under a trusted, stable parent. This
does not claim a generic no-follow SQLite VFS or protection from the service UID
itself. No arbitrary database filename, SQL, payload or result is accepted.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from typing import Callable, Iterator
from uuid import uuid4

from _application.receipts import ReceiptOwnership, ReceiptPolicy
from _application.types import validate_command_id
from _bootstrap import private_files
from brain_connection._secrets import secret_digest


_SCHEMA = 1
_MAX_INTEGER = (1 << 63) - 1
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TABLES = {"metadata", "owners", "invocations"}
_SCHEMA_SQL = (
    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE owners (owner_id TEXT PRIMARY KEY, resource_id TEXT NOT NULL, "
    "principal TEXT NOT NULL, kind TEXT NOT NULL, service_generation TEXT NOT NULL, "
    "recovery_digest TEXT NOT NULL, highwater INTEGER NOT NULL CHECK(highwater >= 0), "
    "closed INTEGER NOT NULL CHECK(closed IN (0,1)), logical_bytes INTEGER NOT NULL CHECK(logical_bytes>0))",
    "CREATE TABLE invocations (owner_id TEXT NOT NULL REFERENCES owners(owner_id), "
    "sequence INTEGER NOT NULL CHECK(sequence > 0), invocation_id TEXT NOT NULL UNIQUE, "
    "command_id TEXT NOT NULL, command_version INTEGER NOT NULL, request_digest TEXT NOT NULL, "
    "accepted_at TEXT NOT NULL, expires_at TEXT NOT NULL, logical_bytes INTEGER NOT NULL CHECK(logical_bytes>0), "
    "PRIMARY KEY(owner_id, sequence))",
    "CREATE INDEX owner_principal ON owners(principal)",
    "CREATE INDEX invocation_expiry ON invocations(expires_at)",
)


class JournalError(ValueError):
    """Content-safe failure; SQL, private paths and proofs are never surfaced."""

    def __init__(self, code: str):
        messages = {
            "invalid": "Remote operation metadata is invalid.",
            "unavailable": "Private remote operation state could not be verified.",
            "capacity": "Remote operation retention capacity is exhausted.",
            "conflict": "Remote operation identity conflicts with retained state.",
            "sequence": "Remote operation sequence is not the next sequence.",
            "expired": "Remote operation recovery metadata is unavailable or expired.",
            "closed": "Remote operation owner is closed or belongs to an old service generation.",
            "denied": "Remote operation recovery proof does not match its owner.",
        }
        self.code = code
        super().__init__(messages[code])


def _utf8(value: str) -> bytes:
    if not isinstance(value, str):
        raise JournalError("invalid")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise JournalError("invalid") from None


def _identity(value: str) -> str:
    if (not isinstance(value, str) or not value.strip()
            or len(_utf8(value)) > 128
            or any(ord(character) < 32 for character in value)):
        raise JournalError("invalid")
    return value


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise JournalError("invalid")
    return value


def _request_digest(value: str) -> str:
    # Match canonical content_digest/AdmissionIntent format, distinct from the
    # deliberately bare hexadecimal recovery-proof digest.
    if not isinstance(value, str) or not value.startswith("sha256:"):
        raise JournalError("invalid")
    _digest(value[7:])
    return value


def _command_id(value: str) -> str:
    if len(_utf8(value)) > 128:
        raise JournalError("invalid")
    try:
        validate_command_id(value)
    except ValueError:
        raise JournalError("invalid") from None
    return value


def _integer(value: int, *, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_INTEGER:
        raise JournalError("invalid")
    return value


def _prune_batch_size(value: int) -> int:
    _integer(value)
    if value > 1024:
        raise JournalError("invalid")
    return value


def _prune_owner_ids(value, *, limit: int) -> frozenset[str]:
    if not isinstance(value, (set, frozenset)) or len(value) > limit:
        raise JournalError("invalid")
    retained = frozenset(value)
    for owner_id in retained:
        _identity(owner_id)
    return retained


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise JournalError("invalid")
    return value.astimezone(timezone.utc)


def _size(values: dict) -> int:
    # A conservative logical budget, including bounded numeric/row overhead.
    return 256 + len(json.dumps(values, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False).encode("utf-8"))


@dataclass(frozen=True, slots=True)
class JournalOwner:
    """Receipt namespace and verifier selected by trusted live-owner admission."""

    ownership: ReceiptOwnership
    service_generation: str
    recovery_digest: str

    def __post_init__(self):
        if (not isinstance(self.ownership, ReceiptOwnership)
                or self.ownership.kind == "standalone"):
            raise JournalError("invalid")
        _identity(self.ownership.brain_id)
        _identity(self.ownership.principal)
        _identity(self.ownership.context_id)
        _identity(self.service_generation)
        _digest(self.recovery_digest)

    @property
    def owner_id(self) -> str:
        return self.ownership.context_id


@dataclass(frozen=True, slots=True)
class JournalLimits:
    records: int = 10_000
    principal_records: int = 2_000
    bytes: int = 32 * 1024 * 1024
    principal_bytes: int = 8 * 1024 * 1024
    database_bytes: int = 64 * 1024 * 1024
    retention: timedelta = ReceiptPolicy().retention

    def __post_init__(self):
        for value in (self.records, self.principal_records, self.bytes,
                      self.principal_bytes, self.database_bytes):
            _integer(value)
        if (self.principal_records > self.records or self.principal_bytes > self.bytes
                or self.bytes > self.database_bytes or self.database_bytes < 65536
                or not isinstance(self.retention, timedelta)):
            raise JournalError("invalid")
        try:
            ReceiptPolicy(retention=self.retention, max_records=self.records)
        except ValueError:
            raise JournalError("invalid") from None


def _validate_invocation_request(sequence: int, command_id: str,
                                 command_version: int, request_digest: str) -> None:
    _integer(sequence)
    _integer(command_version)
    _command_id(command_id)
    _request_digest(request_digest)


@dataclass(frozen=True, slots=True)
class RecordedInvocation:
    """Durable acceptance locator; presence never asserts execution or effects."""

    owner: JournalOwner
    sequence: int
    invocation_id: str
    command_id: str
    command_version: int
    request_digest: str
    accepted_at: datetime
    expires_at: datetime

    def __post_init__(self):
        if not isinstance(self.owner, JournalOwner):
            raise JournalError("invalid")
        _validate_invocation_request(self.sequence, self.command_id, self.command_version, self.request_digest)
        _identity(self.invocation_id)
        if _utc(self.expires_at) <= _utc(self.accepted_at):
            raise JournalError("invalid")


@dataclass(frozen=True, slots=True)
class Acceptance:
    """Dispatch only newly committed sequences; retained duplicates may recover."""

    record: RecordedInvocation
    dispatch: bool


class RemoteOperationJournal:
    """Transactional sequence inventory and receipt locators for one resource.

    The outer LiveOwnerManager must exclude a second active service generation,
    authenticate the live owner proof and select an active trusted JournalOwner
    before every accept. IDs/dataclasses are locators, not live authority. The
    manager never reuses owner IDs or admits a closed owner. SQLite serialises
    metadata transactions; it is not another live-proof registry.
    """

    def __init__(self, private_directory: Path, resource_id: str,
                 service_generation: str, *, clock: Callable[[], datetime] | None = None,
                 limits: JournalLimits | None = None):
        self._directory = Path(os.path.abspath(private_directory))
        self._path = self._directory / "journal.sqlite3"
        self.resource_id = _identity(resource_id)
        self.service_generation = _identity(service_generation)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._limits = limits or JournalLimits()
        if not isinstance(self._limits, JournalLimits):
            raise JournalError("invalid")
        self._lock = RLock()
        self._connection: sqlite3.Connection | None = None
        self._directory_identity: tuple[int, int] | None = None
        self._file_identity: tuple[int, int] | None = None
        try:
            private_files.validate_existing_dir(self._directory)
            directory_info = self._directory.stat(follow_symlinks=False)
            self._directory_identity = (directory_info.st_dev, directory_info.st_ino)
            try:
                private_files.create_secret(self._path, b"")
                created = True
            except private_files.PrivateFileError as error:
                if error.errno != errno.EEXIST:
                    raise
                created = False
            self._validate_files()
            # mode=rw cannot accidentally create another pathname. Protection
            # against pathname replacement relies on the trusted private parent.
            self._connection = sqlite3.connect(self._path.as_uri() + "?mode=rw",
                                               timeout=1.0, isolation_level=None,
                                               check_same_thread=False, uri=True)
            self._connection.row_factory = sqlite3.Row
            if not created:
                # Do not change persistent PRAGMA state in a foreign/unknown DB.
                self._check_schema()
            if self._connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise JournalError("unavailable")
            self._connection.execute("PRAGMA synchronous=EXTRA")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA busy_timeout=1000")
            page_size = self._connection.execute("PRAGMA page_size").fetchone()[0]
            max_pages = self._limits.database_bytes // page_size
            actual = self._connection.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0]
            if actual > max_pages:
                raise JournalError("capacity")
            if created:
                self._initialise()
            self._check_schema()
            if self._connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise JournalError("unavailable")
            if self._connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise JournalError("unavailable")
            self._validate_rows()
            self._validate_files()
        except JournalError:
            if self._connection is not None:
                self._connection.close()
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError):
            if self._connection is not None:
                self._connection.close()
            raise JournalError("unavailable") from None

    def _validate_files(self):
        private_files.validate_existing_dir(self._directory)
        directory_info = self._directory.stat(follow_symlinks=False)
        if ((directory_info.st_dev, directory_info.st_ino) != self._directory_identity):
            raise JournalError("unavailable")
        for path in (self._path, self._path.with_name("journal.sqlite3-journal"),
                     self._path.with_name("journal.sqlite3-wal"),
                     self._path.with_name("journal.sqlite3-shm")):
            try:
                descriptor = private_files.open_private_file(path)
            except private_files.PrivateFileError as error:
                if error.errno == errno.ENOENT and path != self._path:
                    continue
                raise
            try:
                opened = os.fstat(descriptor)
                named = path.stat(follow_symlinks=False)
                if ((opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                        or opened.st_nlink != 1):
                    raise JournalError("unavailable")
                if path == self._path:
                    identity = (opened.st_dev, opened.st_ino)
                    if self._file_identity is None:
                        self._file_identity = identity
                    elif identity != self._file_identity:
                        raise JournalError("unavailable")
                # WAL/SHM are not used by this owner; refuse alien mode state.
                if path.name.endswith(("-wal", "-shm")):
                    raise JournalError("unavailable")
                limit = self._limits.database_bytes
                if path.name.endswith("-journal"):
                    # Rollback journal page headers add bounded transient space.
                    limit += 1024 * 1024
                if opened.st_size > limit:
                    raise JournalError("capacity")
            finally:
                os.close(descriptor)

    def _initialise(self):
        with self._transaction(write=True) as connection:
            for statement in _SCHEMA_SQL:
                connection.execute(statement)
            connection.execute("INSERT INTO metadata VALUES ('resource_id', ?)", (self.resource_id,))
            connection.execute(f"PRAGMA user_version={_SCHEMA}")

    def _check_schema(self):
        connection = self._connection
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view','trigger') AND name NOT LIKE 'sqlite_%'")}
        if (names != _TABLES or connection.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA
                or dict(connection.execute("SELECT key,value FROM metadata")) != {"resource_id": self.resource_id}):
            raise JournalError("unavailable")
        # Check constraints/unique keys too, not merely matching column names.
        actual = {" ".join(row[0].split()) for row in connection.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
        if actual != {" ".join(statement.split()) for statement in _SCHEMA_SQL}:
            raise JournalError("unavailable")

    def _validate_rows(self):
        # The database has a physical size cap. Bound the startup inventory too;
        # malformed rows must not make quota sums or proof comparisons permissive.
        count = self._connection.execute("SELECT (SELECT COUNT(*) FROM owners) + "
                                         "(SELECT COUNT(*) FROM invocations)").fetchone()[0]
        if count > self._limits.records:
            raise JournalError("capacity")
        for owner in self._connection.execute("SELECT * FROM owners"):
            self._owner(owner)
            for invocation in self._connection.execute("SELECT * FROM invocations WHERE owner_id=?", (owner["owner_id"],)):
                self._record(owner, invocation)

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._validate_files()
                if self._connection is None:
                    raise JournalError("unavailable")
                self._connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield self._connection
                    self._connection.execute("COMMIT")
                except BaseException:
                    if self._connection.in_transaction:
                        self._connection.execute("ROLLBACK")
                    raise
                self._validate_files()
            except sqlite3.Error as error:
                code = "capacity" if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL else "unavailable"
                raise JournalError(code) from None
            except OSError:
                raise JournalError("unavailable") from None

    def _check_owner(self, owner: JournalOwner):
        if not isinstance(owner, JournalOwner) or owner.ownership.brain_id != self.resource_id:
            raise JournalError("invalid")
        if owner.service_generation != self.service_generation:
            raise JournalError("closed")

    def _matches(self, row, owner: JournalOwner) -> bool:
        self._owner(row)
        return (row["resource_id"] == owner.ownership.brain_id
                and row["principal"] == owner.ownership.principal
                and row["kind"] == owner.ownership.kind
                and row["service_generation"] == owner.service_generation
                and hmac.compare_digest(row["recovery_digest"], owner.recovery_digest))

    def _owner(self, row) -> JournalOwner:
        try:
            owner = JournalOwner(ReceiptOwnership(row["resource_id"], row["principal"], row["kind"], row["owner_id"]),
                                 row["service_generation"], row["recovery_digest"])
            if owner.ownership.brain_id != self.resource_id or type(row["closed"]) is not int or row["closed"] not in (0, 1):
                raise JournalError("invalid")
            _integer(row["highwater"], minimum=0)
            _integer(row["logical_bytes"])
            if row["logical_bytes"] != self._owner_size(owner):
                raise JournalError("invalid")
            return owner
        except (ValueError, TypeError, UnicodeError):
            raise JournalError("unavailable") from None

    def _owner_size(self, owner: JournalOwner) -> int:
        return _size({"resource": self.resource_id, "principal": owner.ownership.principal,
                      "kind": owner.ownership.kind, "owner": owner.owner_id,
                      "generation": owner.service_generation, "proof": owner.recovery_digest})

    def _record_size(self, record: RecordedInvocation) -> int:
        return _size({"owner": record.owner.owner_id, "sequence": record.sequence,
                      "invocation": record.invocation_id, "command": record.command_id,
                      "version": record.command_version, "digest": record.request_digest,
                      "accepted": record.accepted_at.isoformat(), "expiry": record.expires_at.isoformat()})

    def _record(self, owner_row, invocation_row) -> RecordedInvocation:
        try:
            owner = self._owner(owner_row)
            record = RecordedInvocation(owner, invocation_row["sequence"], invocation_row["invocation_id"],
                                        invocation_row["command_id"], invocation_row["command_version"],
                                        invocation_row["request_digest"],
                                        datetime.fromisoformat(invocation_row["accepted_at"]),
                                        datetime.fromisoformat(invocation_row["expires_at"]))
            if (invocation_row["owner_id"] != owner.owner_id or record.sequence > owner_row["highwater"]
                    or record.accepted_at.isoformat() != invocation_row["accepted_at"]
                    or record.expires_at.isoformat() != invocation_row["expires_at"]
                    or record.accepted_at.utcoffset() != timedelta(0) or record.expires_at.utcoffset() != timedelta(0)
                    or invocation_row["logical_bytes"] != self._record_size(record)):
                raise JournalError("invalid")
            return record
        except (ValueError, TypeError, UnicodeError):
            raise JournalError("unavailable") from None

    def _check_capacity(self, connection, principal: str, records: int, bytes_: int):
        # Both owner tombstones and invocation mappings count. No unexpired
        # record is evicted to make room for an accepted request.
        usage = connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(logical_bytes),0) FROM ("
            "SELECT logical_bytes FROM owners UNION ALL SELECT logical_bytes FROM invocations)").fetchone()
        own = connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(logical_bytes),0) FROM ("
            "SELECT logical_bytes FROM owners WHERE principal=? UNION ALL "
            "SELECT i.logical_bytes FROM invocations i JOIN owners o USING(owner_id) WHERE o.principal=?)",
            (principal, principal)).fetchone()
        if (usage[0] + records > self._limits.records or usage[1] + bytes_ > self._limits.bytes
                or own[0] + records > self._limits.principal_records
                or own[1] + bytes_ > self._limits.principal_bytes):
            raise JournalError("capacity")

    def _retained_or_next(self, connection, owner: JournalOwner, sequence: int,
                          command_id: str, command_version: int, request_digest: str,
                          now: datetime):
        """Read shared immutable identity/expiry/high-water rules in one transaction."""
        prior_owner = connection.execute("SELECT * FROM owners WHERE owner_id=?", (owner.owner_id,)).fetchone()
        if prior_owner is None:
            if sequence != 1:
                raise JournalError("sequence")
            return None, None
        if not self._matches(prior_owner, owner):
            raise JournalError("conflict")
        if prior_owner["closed"]:
            raise JournalError("closed")
        previous = connection.execute("SELECT * FROM invocations WHERE owner_id=? AND sequence=?",
                                      (owner.owner_id, sequence)).fetchone()
        if previous is not None:
            retained = self._record(prior_owner, previous)
            if now >= retained.expires_at:
                raise JournalError("expired")
            if (retained.command_id, retained.command_version, retained.request_digest) != (
                    command_id, command_version, request_digest):
                raise JournalError("conflict")
            return prior_owner, retained
        if sequence <= prior_owner["highwater"]:
            raise JournalError("expired")
        if sequence != prior_owner["highwater"] + 1:
            raise JournalError("sequence")
        return prior_owner, None

    def lookup(self, owner: JournalOwner, sequence: int, command_id: str,
               command_version: int, request_digest: str) -> RecordedInvocation | None:
        """Inspect an exact live-owner duplicate; never accept or renew work.

        The trusted host must hold its authenticated metadata borrow/reservation.
        A locator/dataclass is not authority. None means only an admissible NEXT
        sequence at this snapshot, not durable acceptance or proof of no effects.
        Canonical STATUS separately admits any receipt disclosure.
        """
        self._check_owner(owner)
        _validate_invocation_request(sequence, command_id, command_version, request_digest)
        now = _utc(self._clock())
        with self._transaction(write=False) as connection:
            _prior_owner, retained = self._retained_or_next(connection, owner, sequence,
                command_id, command_version, request_digest, now)
            return retained

    def accept(self, owner: JournalOwner, sequence: int, command_id: str,
               command_version: int, request_digest: str) -> Acceptance:
        """Commit an invocation selected by the outer live-proof manager.

        The caller must hold an actual admitted reservation, not just a metadata
        borrow. It pins native owner lifetime; closing may still begin concurrently.
        This journal does not make a caller-constructed JournalOwner authoritative.
        """
        self._check_owner(owner)
        now = _utc(self._clock())
        try:
            expiry = now + self._limits.retention
        except OverflowError:
            raise JournalError("invalid") from None
        record = RecordedInvocation(owner, sequence, "remote-" + str(uuid4()), command_id,
                                    command_version, request_digest, now, expiry)
        with self._transaction(write=True) as connection:
            # close_owner shares this process lock; persisted closure is checked
            # below. The reservation pins native lifetime, not the closing flag.
            prior_owner, retained = self._retained_or_next(connection, owner, sequence,
                command_id, command_version, request_digest, now)
            if retained is not None:
                return Acceptance(retained, False)
            owner_size = self._owner_size(owner)
            record_size = self._record_size(record)
            self._check_capacity(connection, owner.ownership.principal, 1 + (prior_owner is None),
                                 record_size + (owner_size if prior_owner is None else 0))
            if prior_owner is None:
                connection.execute("INSERT INTO owners VALUES (?,?,?,?,?,?,0,0,?)",
                                   (owner.owner_id, self.resource_id, owner.ownership.principal,
                                    owner.ownership.kind, owner.service_generation, owner.recovery_digest, owner_size))
            connection.execute("INSERT INTO invocations VALUES (?,?,?,?,?,?,?,?,?)",
                               (owner.owner_id, sequence, record.invocation_id, command_id, command_version,
                                request_digest, record.accepted_at.isoformat(), record.expires_at.isoformat(), record_size))
            connection.execute("UPDATE owners SET highwater=? WHERE owner_id=?", (sequence, owner.owner_id))
        return Acceptance(record, True)

    def select_live(self, owner: JournalOwner, *, sequence: int | None = None,
                    invocation_id: str | None = None) -> RecordedInvocation | None:
        """Resolve one current live namespace selector without accepting work.

        The host holds an actual invocation.read reservation/current authority.
        IDs select only this bound owner; neither a digest nor a recovery secret
        is supplied by the caller. None is unresolved/expired, never no effects.
        """
        self._check_owner(owner)
        if (sequence is None) == (invocation_id is None):
            raise JournalError("invalid")
        if sequence is not None:
            _integer(sequence)
        if invocation_id is not None:
            _identity(invocation_id)
        now = _utc(self._clock())
        with self._transaction(write=False) as connection:
            row = connection.execute("SELECT * FROM owners WHERE owner_id=?", (owner.owner_id,)).fetchone()
            if row is None:
                return None
            if not self._matches(row, owner):
                raise JournalError("conflict")
            if row["closed"]:
                raise JournalError("closed")
            if sequence is not None:
                if sequence > row["highwater"]:
                    return None
                selected = connection.execute("SELECT * FROM invocations WHERE owner_id=? AND sequence=?",
                                              (owner.owner_id, sequence)).fetchone()
            else:
                selected = connection.execute("SELECT * FROM invocations WHERE owner_id=? AND invocation_id=?",
                                              (owner.owner_id, invocation_id)).fetchone()
            if selected is None:
                return None
            record = self._record(row, selected)
            return record if now < record.expires_at else None

    def recover(self, owner_id: str, recovery_secret: str, principal: str, *,
                sequence: int | None = None, invocation_id: str | None = None) -> RecordedInvocation:
        """Return only a locator after the caller has checked current authority.

        Reads allocate no records and never renew expiry. A proof alone is not
        an access grant, a command result or permission to dispatch.
        """
        _identity(owner_id)
        _identity(principal)
        if (sequence is None) == (invocation_id is None):
            raise JournalError("invalid")
        if sequence is not None:
            _integer(sequence)
        if invocation_id is not None:
            _identity(invocation_id)
        try:
            proof = secret_digest(recovery_secret)
        except ValueError:
            raise JournalError("invalid") from None
        with self._transaction(write=False) as connection:
            owner = connection.execute("SELECT * FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
            if owner is not None:
                self._owner(owner)
            if (owner is None or owner["resource_id"] != self.resource_id or owner["principal"] != principal
                    or not hmac.compare_digest(owner["recovery_digest"], proof)):
                raise JournalError("denied")
            if sequence is not None:
                row = connection.execute("SELECT * FROM invocations WHERE owner_id=? AND sequence=?",
                                         (owner_id, sequence)).fetchone()
            else:
                row = connection.execute("SELECT * FROM invocations WHERE owner_id=? AND invocation_id=?",
                                         (owner_id, invocation_id)).fetchone()
            if row is None:
                raise JournalError("expired")
            record = self._record(owner, row)
            if _utc(self._clock()) >= record.expires_at:
                raise JournalError("expired")
            return record

    def close_generation(self, generation_id: str) -> int:
        """Local stopped-host repair closes old admission, preserving all selectors.

        The outer administrator must prove process/cgroup exclusion. This never
        certifies source effects, restores live proof or prunes outcome evidence.
        """
        _identity(generation_id)
        if generation_id == self.service_generation:
            raise JournalError("invalid")
        with self._transaction(write=True) as connection:
            changed = connection.execute("UPDATE owners SET closed=1 WHERE service_generation=? AND closed=0",
                                         (generation_id,))
            return changed.rowcount

    def close_owner(self, owner_id: str) -> None:
        """End invocation admission without revoking retained recovery selectors."""
        _identity(owner_id)
        with self._transaction(write=True) as connection:
            connection.execute("UPDATE owners SET closed=1 WHERE owner_id=?", (owner_id,))
            # Before first accept there is no durable row to close. The outer
            # manager ends its live proof and never reuses the owner identity.

    def prune(self, live_owner_ids: set[str] | frozenset[str], *, max_items: int = 256) -> int:
        """Prune expired mappings in bounded batches, preserving supplied live IDs."""
        batch_size = _prune_batch_size(max_items)
        retained = _prune_owner_ids(live_owner_ids, limit=self._limits.records)
        with self._transaction(write=True) as connection:
            return self._prune(connection, retained, batch_size)

    def prune_live(self, retained_owner_ids: Callable[[], frozenset[str]], *, max_items: int = 256) -> int:
        """Take a short metadata-only lifetime snapshot inside the write fence.

        The trusted host supplier must only snapshot retained owner IDs. It must
        not perform policy/native I/O, dispatch or call another journal method.
        BEGIN IMMEDIATE excludes acceptance/closure through other Journal
        instances too; an instance-local RLock would not establish that ordering.
        """
        if not callable(retained_owner_ids):
            raise JournalError("invalid")
        batch_size = _prune_batch_size(max_items)
        with self._transaction(write=True) as connection:
            retained = _prune_owner_ids(retained_owner_ids(), limit=self._limits.records)
            return self._prune(connection, retained, batch_size)

    def _prune(self, connection, live_owner_ids, max_items):
        now = _utc(self._clock()).isoformat()
        expired = connection.execute("SELECT owner_id,sequence FROM invocations WHERE expires_at<=? "
                                     "ORDER BY expires_at,owner_id,sequence LIMIT ?", (now, max_items)).fetchall()
        connection.executemany("DELETE FROM invocations WHERE owner_id=? AND sequence=?",
                               [(row[0], row[1]) for row in expired])
        remaining = max_items - len(expired)
        if remaining:
            # A live owner keeps its high-water even with no retained
            # mappings. Only closed/old owners are candidates; outer lifetime
            # ownership prevents their identities from becoming live again.
            obsolete = connection.execute("SELECT owner_id FROM owners WHERE (closed=1 OR service_generation<>?) "
                                          "AND NOT EXISTS (SELECT 1 FROM invocations i WHERE i.owner_id=owners.owner_id) "
                                          "ORDER BY owner_id LIMIT ?", (self.service_generation, remaining)).fetchall()
            removed = [row[0] for row in obsolete if row[0] not in live_owner_ids]
            connection.executemany("DELETE FROM owners WHERE owner_id=?", [(owner_id,) for owner_id in removed])
        else:
            removed = []
        return len(expired) + len(removed)

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
