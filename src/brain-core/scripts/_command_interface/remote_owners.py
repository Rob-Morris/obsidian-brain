"""Bounded service-owned remote client lifetimes, independent of HTTP.

These APIs are private trusted-host composition.
HTTP supplies its own service/principal operation counters and dispatch shield.
Disconnect never calls close. A started reservation lives until the actual
synchronous invocation, receipt finalisation and result projection have ended.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hmac
import re
import threading

from brain_connection import EntrySurface
from _application.receipts import ReceiptOwnership
from _application.types import EffectClass
from _bootstrap.consent_owner import ConsentOwner, validate_private_parent
from _bootstrap.consent_state import StoreClosedError
from brain_connection._secrets import generate_secret, secret_digest
from _command_interface.remote import RemoteContextComposer
from _command_interface.direct import CliJobResultSelection, InvalidResultSession
from _command_interface.result_store import ResultStoreError
from _command_interface.authorisation_config import is_registered_administrator
from _command_interface.remote_authorisation import (
    RemoteAuthorisationResolver, RemoteAuthorityError, RemoteOwnerAuthority,
)
from _command_interface.remote_credentials import VerifiedRemoteCredential


_MAX_OWNERS = 128
_MAX_PRINCIPAL_OWNERS = 16
_OWNER_LOCK_TIMEOUT = 1.0


class OwnerLifecycleError(ValueError):
    """Content-free host refusal; never include proofs or backend exceptions."""

    def __init__(self, code):
        messages = {
            "invalid_owner": "Live owner authority is unavailable or invalid.",
            "capacity": "Remote owner capacity reached; explicitly close an existing owner.",
            "closing": "Remote owner is draining and cannot admit another operation.",
            "busy": "An effectful operation is already active for this owner.",
            "stopping": "Remote service is draining and cannot open or admit owners.",
        }
        self.code = code
        super().__init__(messages[code])


def _owner_selector(owner_id):
    if not isinstance(owner_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner_id):
        raise OwnerLifecycleError("invalid_owner")
    return owner_id


def _proof_digest(proof):
    try:
        return secret_digest(proof)
    except ValueError:
        raise OwnerLifecycleError("invalid_owner") from None


@dataclass(frozen=True, slots=True)
class OpenedOwner:
    owner_id: str
    live_proof: str = field(repr=False)
    recovery_proof: str = field(repr=False)
    result_session_credential: str | None = field(default=None, repr=False)
    result_session_unavailable: bool = False


@dataclass(frozen=True, slots=True)
class CloseOutcome:
    # closed means absent from this generation's live-owner registry; it makes
    # no claim about a caller's uncertain invocation or durable recovery record.
    state: str  # closed | draining | cleanup_required


@dataclass(frozen=True, slots=True)
class OwnerStatus:
    """Lifecycle metadata for a real retained owner, without proofs or private paths."""
    owner_id: str
    owner_kind: str
    state: str
    active_operations: int
    effectful: bool


@dataclass(frozen=True, slots=True)
class OwnerInventory:
    """Bounded published lifetimes plus pending constructors with no reclaimable ID."""
    owners: tuple[OwnerStatus, ...]
    opening_count: int


@dataclass(frozen=True, slots=True)
class OwnerBorrow:
    """Pin live metadata only; no composer or application dispatch capability.

    Private host use: resolve an exact retained duplicate, then acquire the
    separate fixed invocation.read reservation before any receipt disclosure.
    """

    owner_id: str
    receipt_ownership: ReceiptOwnership = field(repr=False)
    recovery_digest: str = field(repr=False)
    credential: VerifiedRemoteCredential = field(repr=False)
    service_generation: str


@dataclass(frozen=True, slots=True)
class OwnerReservation:
    """Retain live admission through actual execution, finalisation and projection."""

    owner_id: str
    composer: RemoteContextComposer = field(repr=False)
    receipt_ownership: ReceiptOwnership = field(repr=False)
    recovery_digest: str = field(repr=False)
    credential: VerifiedRemoteCredential = field(repr=False)
    service_generation: str
    # Before FIRST accepted invocation/effect, the journal must durably bind the
    # digest + old receipt ownership + authenticated credential scope. Until
    # then these facts exist only in memory. Do not persist a live proof or use
    # recovery proof as consent-owner attachment. This module does not write a
    # journal or accept a journal callback; trusted dispatch owns that ordering.


@dataclass(slots=True, repr=False)
class _Owner:
    authority: RemoteOwnerAuthority
    composer: RemoteContextComposer
    credential: VerifiedRemoteCredential
    principal: str
    live_digest: str
    recovery_digest: str
    active: int = 0
    effectful: bool = False
    closing: bool = False
    finalising: bool = False
    cleanup_required: bool = False


@dataclass(slots=True, repr=False)
class _UnpublishedCleanup:
    owner: ConsentOwner
    principal: str
    kind: str
    result_selection: CliJobResultSelection | None = None


class RemoteOwners:
    """Bound active owners; reuse canonical authority and consent, never grants."""

    def __init__(self, *, resolver: RemoteAuthorisationResolver, private_parent,
                 max_owners: int | None = None, max_principal_owners: int | None = None):
        for configured, ceiling in ((max_owners, _MAX_OWNERS),
                                    (max_principal_owners, _MAX_PRINCIPAL_OWNERS)):
            if configured is not None and (type(configured) is not int or not 1 <= configured <= ceiling):
                raise ValueError("Configured owner limits must be positive and within foundation ceilings.")
        self._max_owners = max_owners
        self._max_principal_owners = max_principal_owners
        self._resolver = resolver
        # Resolver currently owns these fixed package-private service facts.
        # No request may override them; no environment/vault discovery occurs.
        self._root = resolver._root
        self._resource = resolver._resource_id
        self._generation = resolver._service_generation
        self._private_parent = validate_private_parent(self._root, private_parent)
        if self._private_parent.name != self._generation:
            raise ValueError("Remote owner parent must select this exact service generation.")
        self._entries = {entry.command_id: entry for entry in resolver._catalogue.entries}
        self._owners = {}
        self._cleanup = {}
        self._principal_counts = {}
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._stopping = False
        self._opening = 0
        self._principal_opening = {}

    @property
    def max_owners(self) -> int:
        """Actual instance ceiling; absent configuration retains module defaults."""
        return _MAX_OWNERS if self._max_owners is None else self._max_owners

    @property
    def max_principal_owners(self) -> int:
        """Report the effective per-principal ceiling within the service owner cap."""
        configured = _MAX_PRINCIPAL_OWNERS if self._max_principal_owners is None else self._max_principal_owners
        return min(self.max_owners, configured)

    def open(self, *, bearer: str, surface: EntrySurface,
             result_session: str | None = None) -> OpenedOwner:
        authenticated = self._resolver.authenticate(bearer, surface=surface)
        if result_session is not None and (surface is not EntrySurface.CLI or result_session == "new"):
            raise InvalidResultSession("CLI OPEN accepts an existing holder credential or no selector.")
        principal = authenticated.resolved.principal
        # Pending construction and unpublished cleanup failures both consume
        # capacity, so failed cleanup cannot quietly reopen allocation capacity.
        with self._lock:
            if self._stopping:
                raise OwnerLifecycleError("stopping")
            pending = self._principal_opening.get(principal, 0)
            failed = sum(item.principal == principal for item in self._cleanup.values())
            if (len(self._owners) + self._opening + len(self._cleanup) >= self.max_owners
                    or self._principal_counts.get(principal, 0) + pending + failed >= self.max_principal_owners):
                raise OwnerLifecycleError("capacity")
            self._opening += 1
            self._principal_opening[principal] = pending + 1
        owner = composer = selection = None
        result_unavailable = False
        published = False
        try:
            owner = ConsentOwner(self._root, private_parent=self._private_parent,
                                 lock_timeout=_OWNER_LOCK_TIMEOUT)
            authority = self._resolver.bind_owner(authenticated.credential, owner=owner)
            current = authority.current()
            if (current.credential != authenticated.credential
                    or current.resolved.principal != principal):
                raise OwnerLifecycleError("invalid_owner")
            # Retain the composer for this logical owner. Its snapshot history
            # belongs to canonical discovery cursors, not an HTTP connection.
            composer = RemoteContextComposer(authority=authority)
            if surface is EntrySurface.CLI:
                selection = CliJobResultSelection(vault_root=self._root, brain_id=self._resource,
                    principal=principal, owner_store=composer.owner_store)
                try:
                    selection.select(result_session)
                except ResultStoreError as error:
                    # Only proven new-allocation capacity/busy refusals may
                    # leave an owner available for storage-optional diagnostics.
                    # Never mask unsafe paths, corrupt state, arbitrary errors,
                    # invalid supplied proof or an allocation already created.
                    if (result_session is not None or selection.cleanup_required
                            or error.code not in {"capacity_exceeded", "storage_busy"}):
                        raise
                    result_unavailable = True
            live, recovery = generate_secret(), generate_secret()
            entry = _Owner(authority, composer, current.credential, principal,
                           _proof_digest(live), _proof_digest(recovery))
            with self._lock:
                if self._stopping:
                    raise OwnerLifecycleError("stopping")
                self._owners[authority.context_id] = entry
                self._principal_counts[principal] = self._principal_counts.get(principal, 0) + 1
                published = True
            credential = selection.credential if selection is not None and selection.created else None
            return OpenedOwner(authority.context_id, live, recovery, credential, result_unavailable)
        finally:
            try:
                if owner is not None and not published:
                    rollback_failed = False
                    if selection is not None:
                        try:
                            selection.discard_unpublished()
                        except Exception:
                            rollback_failed = True
                    if composer is not None:
                        try:
                            composer.close()
                        except Exception:
                            pass  # Actual owner close ends every child channel.
                    try:
                        owner.close(lock_timeout=_OWNER_LOCK_TIMEOUT)
                    except Exception:
                        # ConsentOwner may already have ended state/channels;
                        # its failed pin cleanup is not retryable by close().
                        rollback_failed = True
                    if rollback_failed:
                        with self._lock:
                            self._cleanup[owner.identity.context_id] = _UnpublishedCleanup(
                                owner, principal, self._resolver._owner_kind(authenticated.credential),
                                selection if selection is not None and selection.cleanup_required else None)
            finally:
                with self._lock:
                    self._opening -= 1
                    pending = self._principal_opening[principal] - 1
                    if pending:
                        self._principal_opening[principal] = pending
                    else:
                        del self._principal_opening[principal]
                    self._changed.notify_all()

    def _entry(self, owner_id, live_proof):
        digest = _proof_digest(live_proof)
        entry = self._owners.get(_owner_selector(owner_id))
        if entry is None or not hmac.compare_digest(entry.live_digest, digest):
            raise OwnerLifecycleError("invalid_owner")
        return entry

    def _current_entry_authority(self, owner_id, entry):
        # Credentials/configuration are filesystem-backed. Never perform this
        # work under the manager's global bookkeeping lock.
        try:
            return entry.authority.current()
        except RemoteAuthorityError as error:
            if error.reason in {"authentication", "context_changed"}:
                with self._lock:
                    if self._owners.get(owner_id) is entry:
                        entry.closing = True
                        self._changed.notify_all()
            raise

    def _admission_authority(self, owner_id, entry):
        try:
            return self._current_entry_authority(owner_id, entry)
        except StoreClosedError:
            raise OwnerLifecycleError("invalid_owner") from None

    def _check_presented_credential(self, entry, bearer, surface):
        current = entry.authority.authenticate_presented(bearer, surface=surface)
        if current.credential != entry.credential or current.resolved.principal != entry.principal:
            raise OwnerLifecycleError("invalid_owner")
        return current

    def _attach(self, owner_id, live_proof, bearer, surface):
        # A valid live capability selects ONLY its own retained authority. Check
        # that authority FIRST so positive revocation cannot be missed merely
        # because fresh bearer authentication rejects before its latch runs.
        with self._lock:
            entry = self._entry(owner_id, live_proof)
        self._admission_authority(owner_id, entry)
        # Wrong presented bearer rejects this caller but does not itself close
        # or revoke the selected owner's otherwise-valid retained authority.
        self._check_presented_credential(entry, bearer, surface)
        return entry

    @contextmanager
    def _retain(self, *, owner_id: str, live_proof: str, bearer: str,
                surface: EntrySurface, command_id: str, claim_effectful: bool):
        """Share live scope checks and lifetime bookkeeping, never filesystem I/O under the mutex."""
        entry = self._attach(owner_id, live_proof, bearer, surface)
        authority = self._admission_authority(owner_id, entry)
        entry.authority.require_command(authority, command_id)
        effectful = claim_effectful and self._entries[command_id].effect_class is not EffectClass.NONE
        with self._lock:
            if self._stopping:
                raise OwnerLifecycleError("stopping")
            if self._owners.get(owner_id) is not entry or entry.closing:
                raise OwnerLifecycleError("closing")
            if effectful and entry.effectful:
                raise OwnerLifecycleError("busy")
            entry.active += 1
            if effectful:
                entry.effectful = True
        try:
            yield entry
        finally:
            with self._lock:
                entry.active -= 1
                if effectful:
                    entry.effectful = False
                destroy = self._claim_destruction(entry)
                self._changed.notify_all()
            if destroy:
                self._destroy(owner_id, entry)

    @contextmanager
    def reserve(self, *, owner_id: str, live_proof: str, bearer: str,
                surface: EntrySurface, command_id: str):
        """Retain admitted work through its REAL execution/finalisation/projection.

        Acquire inside the shielded real-worker lifetime, not around a cancellable
        HTTP await. Close ends new admission; already accepted reservations drain.
        """
        with self._retain(owner_id=owner_id, live_proof=live_proof, bearer=bearer,
                          surface=surface, command_id=command_id, claim_effectful=True) as entry:
            yield OwnerReservation(owner_id, entry.composer,
                ReceiptOwnership(self._resource, entry.principal, entry.authority.kind, owner_id),
                entry.recovery_digest, entry.credential, self._generation)

    @contextmanager
    def borrow(self, *, owner_id: str, live_proof: str, bearer: str,
               surface: EntrySurface, command_id: str):
        """Pin authenticated metadata without claiming the effectful slot.

        This is not application admission. Only trusted duplicate lookup uses
        these facts; canonical STATUS separately reserves invocation.read and
        rechecks its current permissions before disclosure. No arbitrary domain
        command can obtain a composer or bypass the application execution gate.
        """
        with self._retain(owner_id=owner_id, live_proof=live_proof, bearer=bearer,
                          surface=surface, command_id=command_id, claim_effectful=False) as entry:
            yield OwnerBorrow(owner_id,
                ReceiptOwnership(self._resource, entry.principal, entry.authority.kind, owner_id),
                entry.recovery_digest, entry.credential, self._generation)

    def retained_owner_ids(self) -> frozenset[str]:
        """Snapshot all charged lifetimes, including closing and failed cleanup.

        Trusted journal-maintenance metadata only: no authentication, policy I/O
        or grant. Opening owners cannot have accepted journal rows before their
        live entry is published. Opaque owner IDs are never reused.
        """
        with self._lock:
            return frozenset(self._owners) | frozenset(self._cleanup)

    def is_accepting(self, owner_id: str) -> bool:
        """Observe lifetime metadata only; True is NOT authentication or a grant.

        Trusted host finalisation uses False after releasing a reservation to
        close late-created journal metadata. No credential/configuration I/O or
        callback runs under this mutex, and this never reopens an owner.
        """
        _owner_selector(owner_id)
        with self._lock:
            entry = self._owners.get(owner_id)
            return not self._stopping and entry is not None and not entry.closing

    @staticmethod
    def _claim_destruction(entry):
        if entry.closing and not entry.active and not entry.finalising and not entry.cleanup_required:
            entry.finalising = True
            return True
        return False

    def _destroy(self, owner_id, entry):
        try:
            try:
                entry.composer.close()
            except Exception:
                pass  # Actual owner close ends every child channel.
            entry.authority.owner.close(lock_timeout=_OWNER_LOCK_TIMEOUT)
        except Exception:
            # ConsentOwner ends channels before deleting pins. Its current close
            # implementation cannot retry failed pin deletion after _closed is
            # set. Do not reclaim capacity or claim complete cleanup on failure.
            with self._lock:
                entry.cleanup_required = True
                entry.finalising = False
                self._changed.notify_all()
            return CloseOutcome("cleanup_required")
        with self._lock:
            if self._owners.get(owner_id) is entry:
                del self._owners[owner_id]
                count = self._principal_counts[entry.principal] - 1
                if count:
                    self._principal_counts[entry.principal] = count
                else:
                    del self._principal_counts[entry.principal]
            self._changed.notify_all()
        return CloseOutcome("closed")

    def close(self, *, owner_id: str, live_proof: str, bearer: str,
              surface: EntrySurface) -> CloseOutcome:
        """Close the captured proof-verified owner, including concurrent closes."""
        _owner_selector(owner_id)
        _proof_digest(live_proof)
        with self._lock:
            entry = self._owners.get(owner_id)
            terminal = False
            if entry is not None:
                self._entry(owner_id, live_proof)
                terminal = entry.finalising or entry.cleanup_required
        if entry is None:
            self._resolver.authenticate(bearer, surface=surface)
            return CloseOutcome("closed")  # No unbounded tombstone/authority.
        if not terminal:
            try:
                # Keep THIS captured entry. A second _attach lookup could reject
                # after a racing close legitimately removes the same owner.
                self._current_entry_authority(owner_id, entry)
            except StoreClosedError:
                with self._lock:
                    if (self._owners.get(owner_id) is entry and not entry.finalising
                            and not entry.cleanup_required):
                        # Unexpected external state closure has no verified pin
                        # cleanup outcome. Managed destruction always sets its
                        # finalising marker before closing the native store.
                        entry.closing = True
                        entry.cleanup_required = True
                        self._changed.notify_all()
        # Even if another close has removed it, verify the current presented
        # bearer against this captured credential/principal before reporting.
        self._check_presented_credential(entry, bearer, surface)
        with self._lock:
            if self._owners.get(owner_id) is not entry:
                return CloseOutcome("closed")
            entry.closing = True
            if entry.cleanup_required:
                return CloseOutcome("cleanup_required")
            destroy = self._claim_destruction(entry)
        return self._destroy(owner_id, entry) if destroy else CloseOutcome("draining")

    def _administration_actor(self, credential, *, include_other_principals):
        # This is an ownerless recovery control. It cannot allocate a temporary
        # approval/consent owner, and an MCP credential cannot adopt CLI scope.
        if (not isinstance(credential, VerifiedRemoteCredential)
                or credential.surface is not EntrySurface.CLI):
            raise RemoteAuthorityError("unsupported_remote", "Owner administration requires a CLI credential.")
        if type(include_other_principals) is not bool:
            raise ValueError("Owner administration scope must be explicit.")
        authority = self._resolver.resolve(credential)
        if include_other_principals and not is_registered_administrator(authority.resolved):
            raise RemoteAuthorityError("permission", "Current registered administrator authority is required.")
        return authority

    def list_owners(self, credential: VerifiedRemoteCredential, *,
                    include_other_principals: bool = False) -> OwnerInventory:
        """Read a bounded current lifecycle inventory without opening an owner.

        Current CLI registration/profile comes from the canonical resolver. Own
        scope is principal-wide, not restricted to one lost credential/proof.
        The second resolve guards disclosure after taking the metadata snapshot.
        """
        opening = self._administration_actor(credential,
            include_other_principals=include_other_principals)
        principal = opening.resolved.principal
        with self._lock:
            entries = []
            for owner_id, entry in self._owners.items():
                if not include_other_principals and entry.principal != principal:
                    continue
                state = ("cleanup_required" if entry.cleanup_required else
                         "finalising" if entry.finalising else
                         "draining" if entry.closing else "open")
                entries.append(OwnerStatus(owner_id, entry.authority.kind, state,
                                           entry.active, entry.effectful))
            for owner_id, failed in self._cleanup.items():
                if include_other_principals or failed.principal == principal:
                    entries.append(OwnerStatus(owner_id, failed.kind, "cleanup_required", 0, False))
            pending = self._opening if include_other_principals else self._principal_opening.get(principal, 0)
            inventory = OwnerInventory(tuple(sorted(entries, key=lambda item: item.owner_id)), pending)
        current = self._administration_actor(credential,
            include_other_principals=include_other_principals)
        if (current.resolved.principal != principal
                or current.resolved.permission_generation != opening.resolved.permission_generation):
            raise RemoteAuthorityError("authority_unavailable", "Owner inventory authority changed during lookup.")
        return inventory

    def reclaim(self, credential: VerifiedRemoteCredential, *, owner_id: str,
                include_other_principals: bool = False) -> CloseOutcome:
        """Stop admission and drain one authorised owner without its lost proof.

        This private host control does not adopt the target's authority or run a
        command. The current actor is independently authenticated; an ended or
        revoked target credential cannot prevent its authorised owner closing.
        Cleanup-required evidence retains capacity until actual cleanup is proven.
        """
        _owner_selector(owner_id)
        actor = self._administration_actor(credential,
            include_other_principals=include_other_principals).resolved
        with self._lock:
            entry = self._owners.get(owner_id)
            if entry is None:
                failed = self._cleanup.get(owner_id)
                if failed is None:
                    return CloseOutcome("closed")
                if not include_other_principals and failed.principal != actor.principal:
                    raise OwnerLifecycleError("invalid_owner")
                # Native failed pin deletion is not retryable by close(); do not
                # hide evidence or pretend this frees an allocation slot.
                return CloseOutcome("cleanup_required")
            if not include_other_principals and entry.principal != actor.principal:
                raise OwnerLifecycleError("invalid_owner")
            entry.closing = True
            self._changed.notify_all()
            if entry.cleanup_required:
                return CloseOutcome("cleanup_required")
            destroy = self._claim_destruction(entry)
        # Actual native cleanup never runs with the global metadata lock held.
        return self._destroy(owner_id, entry) if destroy else CloseOutcome("draining")


    def reconcile_authority(self):
        """Trusted host revocation check; no timers, expiry-based eviction or grants.

        Invoke on explicit credential changes or bounded lifecycle reconciliation.
        Transient storage/config unavailability never silently closes an owner.
        Positive revocation/context loss stops admission and drains existing work.
        """
        with self._lock:
            entries = tuple(self._owners.items())
        for owner_id, entry in entries:
            try:
                entry.authority.current()
            except StoreClosedError:
                with self._lock:
                    # A concurrent managed destruction has already ended its
                    # state. External owner closure has no verified pin-cleanup
                    # result, so retain an explicit cleanup requirement.
                    if self._owners.get(owner_id) is entry and not entry.finalising:
                        entry.closing = True
                        entry.cleanup_required = True
                        self._changed.notify_all()
                continue
            except RemoteAuthorityError as error:
                if error.reason not in {"authentication", "context_changed"}:
                    continue
                with self._lock:
                    if self._owners.get(owner_id) is not entry:
                        continue
                    entry.closing = True
                    self._changed.notify_all()

    def stop(self):
        """Nonblocking stop-accepting signal; never delete pins on this caller."""
        with self._lock:
            self._stopping = True
            for entry in self._owners.values():
                entry.closing = True
            self._changed.notify_all()

    def drain_idle(self, *, limit: int = 1):
        """Close a bounded idle batch on the host's shutdown/maintenance worker.

        Each native close has a finite coordination-lock wait. The host owns
        the overall shutdown deadline and must not mistake expiry for a killed
        worker. No thread, timer, background loop or implicit eviction is added.
        """
        if type(limit) is not int or not 1 <= limit <= _MAX_OWNERS:
            raise ValueError("Idle drain batch must be between one and 128 owners.")
        with self._lock:
            selected = []
            for owner_id, entry in self._owners.items():
                if len(selected) == limit:
                    break
                if self._claim_destruction(entry):
                    selected.append((owner_id, entry))
        return tuple(self._destroy(owner_id, entry) for owner_id, entry in selected)

    def wait_drained(self, timeout: float) -> bool:
        """Wait only; the host separately drains idle batches and real workers."""
        if timeout < 0 or timeout > 60:
            raise ValueError("Drain wait must be between zero and 60 seconds.")
        with self._changed:
            return self._changed.wait_for(
                lambda: not self._owners and not self._opening and not self._cleanup,
                timeout=timeout)
