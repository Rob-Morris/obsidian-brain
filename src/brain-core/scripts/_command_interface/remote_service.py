"""Bounded service orchestration with canonical serial execution and durable acceptance."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
import logging
from threading import Condition, Event, Lock, RLock
from time import monotonic
from uuid import uuid4

from brain_connection import EntrySurface
from brain_connection._protocol import (
    ConnectionOperation, DecodedRequest, InvocationRequest, OpenRequest,
    StatusRequest, ProtocolLimits, ResourceResponse, OpenResponse, ResultResponse,
    OperationStateResponse, CloseResponse, Refusal, RefusalCode, WireError,
    OwnerScope, ListOwnersRequest, ReclaimOwnerRequest, ReclaimOwnersRequest, OwnerSummary, OwnersListResponse, OwnersReclaimResponse,
    MAX_HEADERS_BYTES, MAX_ENVELOPE_BYTES, RECEIVE_DEADLINE_SECONDS,
    encode_response, encode_refusal,
)
from _application.adapter import ApplicationAdapter
from _application.consent import ConsentError
from _application.preparation import canonical_json
from _application.registry import current_request_resolver
from _command_interface.direct import DirectContextError, InvalidResultSession, RESULT_STORAGE_OPTIONAL_COMMANDS
from _command_interface.receipts import OwnedReceiptStore
from _command_interface.remote_authorisation import RemoteAuthorityError
from _command_interface.remote_contracts import command_contract
from _command_interface.remote_journal import JournalError, JournalOwner
from _command_interface.remote_owners import OwnerLifecycleError
from _command_interface.result_store import ResultStoreError


_LOG = logging.getLogger(__name__)
_JOURNAL_PRUNE_SECONDS = 60.0
_JOURNAL_PRUNE_BATCH = 256
_NORMAL = frozenset({ConnectionOperation.OPEN_OWNER, ConnectionOperation.CATALOGUE, ConnectionOperation.INVOKE})
_CONTROL = frozenset({ConnectionOperation.STATUS, ConnectionOperation.CLOSE_OWNER,
                     ConnectionOperation.LIST_OWNERS, ConnectionOperation.RECLAIM_OWNER})


@dataclass(frozen=True, slots=True)
class WireReply:
    """Immutable selected frame; sending it says nothing about worker completion."""

    status: int
    body: bytes = field(repr=False)


class ServiceRefused(ValueError):
    """A fixed wire refusal, never a backend exception or source outcome."""

    def __init__(self, code: RefusalCode, *, expected_contract=None):
        self.refusal = Refusal(code, expected_contract)
        super().__init__(self.refusal.message)

    def reply(self):
        """Project the fixed refusal without exposing an underlying backend message."""
        return WireReply(self.refusal.http_status, encode_refusal(self.refusal))


class _ReceiverGone(Exception):
    pass


class ServiceCall:
    """One receiver attached to real worker ownership, not a cancellable job API.

    The shell calls sent() after its chosen final/accepted frame is sent, or
    detach() on disconnect/deadline failure. Neither releases a running worker's
    quota. The future and all phase changes remain privately service-owned.
    """

    def __init__(self, service, lane):
        self._service, self._lane = service, lane
        self._reply = Future()
        self._cancel_before_accept = Event()
        self._principal = None
        self._worker_done = False
        self._receiver_done = False
        self._record = None
        self._dispatch = False
        self._phase = "submitted"

    async def response(self) -> WireReply:
        """Await the receiver frame without transferring cancellation to real work."""
        # Cancelling this await never cancels the real worker or reply future.
        result = await asyncio.shield(asyncio.wrap_future(self._reply))
        if result is None:
            raise _ReceiverGone()
        return result

    def accepted_reply(self) -> WireReply | None:
        """Optional 202 after COMMIT; unknown without mapping cannot settle intent."""
        with self._service._lock:
            record = self._record
        if record is None:
            return None
        return self._service._operation_reply(record,
            "pending" if self._service._is_pending(record) else "unknown", status=202)

    def sent(self):
        """Finish receiver ownership after the selected frame has been sent."""
        self._service._receiver_finished(self)

    def detach(self):
        """Finish a lost receiver and signal pending work; accepted work remains owned."""
        self.cancel_before_acceptance()
        self._service._receiver_finished(self)

    def cancel_before_acceptance(self):
        """Signal pending work without releasing a receiver or cancelling accepted work."""
        self._cancel_before_accept.set()


class RemoteService:
    """One pinned resource, two bounded lanes and one canonical execution gate."""

    def __init__(self, *, resolver, owners, journal, limits: ProtocolLimits | None = None):
        if (owners._resolver is not resolver or journal.resource_id != resolver._resource_id
                or journal.service_generation != resolver._service_generation):
            raise ValueError("Remote service owners must select one resource and generation.")
        self._resolver, self._owners, self._journal = resolver, owners, journal
        self._root, self._resource = resolver._root, resolver._resource_id
        self._generation, self._catalogue = resolver._service_generation, resolver._catalogue
        self._entries = {entry.command_id: entry for entry in self._catalogue.entries}
        self._adapter = ApplicationAdapter(self._catalogue, current_request_resolver())
        self._limits = limits if limits is not None else ProtocolLimits(
            max_live_owners=owners.max_owners,
            max_principal_live_owners=owners.max_principal_owners)
        if not isinstance(self._limits, ProtocolLimits):
            raise ValueError("Remote operation limits require the typed protocol contract.")
        if (self._limits.max_headers_bytes, self._limits.max_envelope_bytes,
                self._limits.receive_deadline_seconds) != (
                MAX_HEADERS_BYTES, MAX_ENVELOPE_BYTES, RECEIVE_DEADLINE_SECONDS):
            raise ValueError("Reported ingress limits must match the fixed protocol receiver.")
        if (self._limits.max_live_owners, self._limits.max_principal_live_owners) != (
                owners.max_owners, owners.max_principal_owners):
            raise ValueError("Reported owner limits must match actual owner admission.")
        if (self._limits.max_application_operations > 16 or self._limits.max_principal_application_operations > 4
                or self._limits.max_control_operations > 8 or self._limits.max_principal_control_operations > 2):
            raise ValueError("Remote operation limits cannot exceed the foundation ceilings.")
        self._ceilings = {"normal": self._limits.max_application_operations,
                          "control": self._limits.max_control_operations}
        self._per_principal = {"normal": self._limits.max_principal_application_operations,
                               "control": self._limits.max_principal_control_operations}
        self._resource_reply = WireReply(200, encode_response(ResourceResponse(self._resource, self._limits)))
        self._executors = {lane: ThreadPoolExecutor(max_workers=count, thread_name_prefix="brain-" + lane)
                           for lane, count in self._ceilings.items()}
        self._lock = RLock()
        self._changed = Condition(self._lock)
        self._application_gate = Lock()
        self._calls = set()
        self._used = {"normal": 0, "control": 0}
        self._principal_used = {}
        self._stopping = False
        self._journal_prune_after = 0.0
        self._journal_prune_running = False

    def resource(self) -> WireReply:
        """Static public protocol/resource/limits only; no filesystem or policy I/O."""
        return self._resource_reply

    @property
    def is_stopping(self) -> bool:
        """Report canonical admission state for a late native network connection."""
        with self._lock:
            return self._stopping

    def submit(self, request: DecodedRequest) -> ServiceCall:
        """Bound admission before submission; credentials and filesystem I/O run on workers."""
        if not isinstance(request, DecodedRequest) or request.authority is None:
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        if request.operation in _NORMAL:
            lane = "normal"
        elif request.operation in _CONTROL:
            lane = "control"
        else:
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        if request.authority.resource_id != self._resource:
            raise ServiceRefused(RefusalCode.RESOURCE_MISMATCH)
        call = ServiceCall(self, lane)
        with self._lock:
            if self._stopping:
                raise ServiceRefused(RefusalCode.UNAVAILABLE)
            if self._used[lane] >= self._ceilings[lane]:
                raise ServiceRefused(RefusalCode.CAPACITY)
            self._used[lane] += 1
            self._calls.add(call)
        try:
            worker = self._executors[lane].submit(self._run, call, request)
        except Exception:
            with self._lock:
                self._calls.remove(call)
                self._used[lane] -= 1
                self._changed.notify_all()
            raise ServiceRefused(RefusalCode.UNAVAILABLE) from None
        # Completion is tied to the ACTUAL executor future, not an HTTP await.
        worker.add_done_callback(lambda finished: self._worker_finished(call, finished))
        return call

    def _claim_principal(self, call, operator_id):
        if not isinstance(operator_id, str) or not operator_id:
            raise ServiceRefused(RefusalCode.AUTHENTICATION)
        key = call._lane, operator_id
        with self._lock:
            if self._principal_used.get(key, 0) >= self._per_principal[call._lane]:
                raise ServiceRefused(RefusalCode.CAPACITY)
            call._principal = operator_id
            self._principal_used[key] = self._principal_used.get(key, 0) + 1
            self._changed.notify_all()

    def _release_if_finished(self, call):
        # Caller holds only this service's metadata mutex. No callbacks/I/O here.
        if not call._worker_done or not call._receiver_done or call not in self._calls:
            return
        self._calls.remove(call)
        self._used[call._lane] -= 1
        if call._principal is not None:
            key = call._lane, call._principal
            remaining = self._principal_used[key] - 1
            if remaining:
                self._principal_used[key] = remaining
            else:
                del self._principal_used[key]
        self._changed.notify_all()

    def _receiver_finished(self, call):
        with self._lock:
            call._receiver_done = True
            self._release_if_finished(call)

    def _worker_finished(self, call, finished):
        try:
            reply = finished.result()
        except BaseException:
            # A terminated worker is complete, not proof of no effects. Even
            # termination must release bounded counters and wake its receiver.
            reply = self._failure_reply(call, RefusalCode.UNAVAILABLE)
        with self._lock:
            call._worker_done = True
            call._phase = "finished"
            detached = call._receiver_done
            self._release_if_finished(call)
            self._changed.notify_all()
        # Future callbacks can schedule receiver work: never call them in mutex.
        call._reply.set_result(None if detached else reply)

    @staticmethod
    def _check_cancelled(call):
        if call._cancel_before_accept.is_set():
            raise _ReceiverGone()

    def _remember_acceptance(self, call, acceptance):
        with self._lock:
            call._record = acceptance.record
            call._dispatch = acceptance.dispatch
            call._phase = "queued" if acceptance.dispatch else "duplicate"
            self._changed.notify_all()

    def _is_pending(self, record):
        with self._lock:
            return any(call._dispatch and not call._worker_done and call._record == record
                       for call in self._calls)

    @staticmethod
    def _operation_reply(record, state, *, status=200):
        return WireReply(status, encode_response(OperationStateResponse(state,
            record.sequence, record.invocation_id, record.request_digest)))

    def _failure_reply(self, call, code, *, expected_contract=None):
        with self._lock:
            record = call._record
        if record is not None:
            return self._operation_reply(record, "unknown")
        return ServiceRefused(code, expected_contract=expected_contract).reply()

    def _run(self, call, request):
        authority = request.authority
        verified = None
        reply = None
        try:
            self._check_cancelled(call)
            # The header is merely an audience hint. Registry verification
            # proves the actual scope; thereafter NEVER use the hint as authority.
            verified = self._resolver.verify_credential(authority.bearer,
                                                       surface=authority.credential_surface)
            self._claim_principal(call, verified.binding.operator_id)
            self._check_cancelled(call)
            if request.operation is ConnectionOperation.OPEN_OWNER:
                reply = self._open(request, verified)
            elif request.operation is ConnectionOperation.CATALOGUE:
                reply = self._catalogue_reply(request, verified)
            elif request.operation is ConnectionOperation.INVOKE:
                reply = self._invoke(call, request, verified)
            elif request.operation is ConnectionOperation.STATUS:
                reply = self._status(authority, request.payload, verified)
            elif request.operation is ConnectionOperation.LIST_OWNERS:
                reply = self._list_owners(request, verified)
            elif request.operation is ConnectionOperation.RECLAIM_OWNER:
                reply = self._reclaim_owner(request, verified)
            else:
                reply = self._close(authority, verified)
        except _ReceiverGone:
            reply = self._failure_reply(call, RefusalCode.UNAVAILABLE)
        except ServiceRefused as error:
            reply = self._failure_reply(call, error.refusal.code,
                                        expected_contract=error.refusal.expected_contract)
        except (RemoteAuthorityError, OwnerLifecycleError, JournalError, ConsentError,
                InvalidResultSession, DirectContextError, ResultStoreError, WireError) as error:
            reply = self._failure_reply(call, self._refusal_code(error))
        except Exception as error:
            _LOG.error("Remote service operation failed; source outcome must be inspected.",
                       extra={"phase": call._phase, "error_type": type(error).__name__})
            reply = self._failure_reply(call, RefusalCode.UNAVAILABLE)
        finally:
            # Lifecycle truth only. A malformed/bad proof cannot close a live
            # accepting owner; closing/absent owners cannot reopen or admit work.
            if verified is not None and authority.owner_id is not None:
                try:
                    if not self._owners.is_accepting(authority.owner_id):
                        self._journal.close_owner(authority.owner_id)
                except JournalError:
                    reply = self._failure_reply(call, RefusalCode.UNAVAILABLE)
        return reply

    @staticmethod
    def _refusal_code(error):
        if isinstance(error, RemoteAuthorityError):
            return {"authentication": RefusalCode.AUTHENTICATION, "permission": RefusalCode.PERMISSION,
                "unsupported_remote": RefusalCode.UNSUPPORTED_REMOTE, "unknown_command": RefusalCode.UNSUPPORTED_REMOTE,
                "context_changed": RefusalCode.OWNER_UNAVAILABLE}.get(error.reason, RefusalCode.UNAVAILABLE)
        if isinstance(error, OwnerLifecycleError):
            return {"busy": RefusalCode.BUSY, "capacity": RefusalCode.CAPACITY,
                "invalid_owner": RefusalCode.OWNER_UNAVAILABLE, "closing": RefusalCode.OWNER_UNAVAILABLE}.get(error.code, RefusalCode.UNAVAILABLE)
        if isinstance(error, JournalError):
            return {"invalid": RefusalCode.INVALID_REQUEST, "conflict": RefusalCode.SEQUENCE_CONFLICT,
                "sequence": RefusalCode.SEQUENCE_CONFLICT, "capacity": RefusalCode.CAPACITY,
                "closed": RefusalCode.OWNER_UNAVAILABLE, "expired": RefusalCode.OWNER_UNAVAILABLE,
                "denied": RefusalCode.OWNER_UNAVAILABLE}.get(error.code, RefusalCode.UNAVAILABLE)
        if isinstance(error, InvalidResultSession):
            return RefusalCode.INVALID_REQUEST
        if isinstance(error, ResultStoreError):
            return RefusalCode.INVALID_REQUEST if error.code == "invalid_credential" else RefusalCode.UNAVAILABLE
        if isinstance(error, ConsentError):
            return RefusalCode.PERMISSION
        return RefusalCode.UNAVAILABLE

    def _owner_arguments(self, authority, verified, command_id):
        return {"owner_id": authority.owner_id, "live_proof": authority.owner_proof,
                "bearer": authority.bearer, "surface": verified.surface, "command_id": command_id}

    def _open(self, request, verified):
        payload = request.payload
        if not isinstance(payload, OpenRequest) or payload.requested_surface is not verified.surface:
            raise ServiceRefused(RefusalCode.AUTHENTICATION)
        opened = self._owners.open(bearer=request.authority.bearer, surface=verified.surface,
                                   result_session=payload.result_session)
        kind = self._resolver._owner_kind(verified)
        holder_state = ("unselected" if verified.surface is EntrySurface.MCP else
                        "unavailable" if opened.result_session_unavailable else "available")
        return WireReply(200, encode_response(OpenResponse(opened.owner_id, kind, self._generation,
            opened.live_proof, opened.recovery_proof, holder_state, opened.result_session_credential)))

    def _catalogue_reply(self, request, verified):
        arguments = self._owner_arguments(request.authority, verified, "command.list")
        with self._owners.reserve(**arguments) as reservation:
            with self._application_gate:
                context = reservation.composer.compose(command_id="command.list")
                projection = self._adapter.invoke(context, "command.list", {})
                return self._result_reply("command.list", self._entries["command.list"].command_version, projection)

    def _prune_journal_if_due(self):
        # The admitted INVOKE worker owns this step until actual return. Claim
        # only scheduling metadata under the service mutex, never database or
        # policy work. A slow pass cannot overlap another scheduled pass.
        with self._lock:
            now = monotonic()
            if self._journal_prune_running or now < self._journal_prune_after:
                return
            self._journal_prune_running = True
            self._journal_prune_after = now + _JOURNAL_PRUNE_SECONDS
        try:
            self._journal.prune_live(self._owners.retained_owner_ids,
                                     max_items=_JOURNAL_PRUNE_BATCH)
        finally:
            with self._lock:
                self._journal_prune_running = False

    def _invoke(self, call, request, verified):
        payload, authority = request.payload, request.authority
        if not isinstance(payload, InvocationRequest):
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        command = payload.contract.command_id
        arguments = self._owner_arguments(authority, verified, command)
        # Narrow BUSY catch: never reinterpret an application failure as a
        # duplicate. Enter and exit both contexts on this same real worker.
        with ExitStack() as lifetime:
            try:
                reservation = lifetime.enter_context(self._owners.reserve(**arguments))
            except OwnerLifecycleError as error:
                if error.code != "busy":
                    raise
                with self._owners.borrow(**arguments) as borrowed:
                    self._require_contract(payload, verified)
                    selected = JournalOwner(borrowed.receipt_ownership, borrowed.service_generation,
                                            borrowed.recovery_digest)
                    record = self._journal.lookup(selected, payload.sequence, command,
                        payload.contract.command_version, payload.request_digest)
                    if record is None:
                        raise ServiceRefused(RefusalCode.BUSY)
                    # This only correlates an existing acceptance. A duplicate
                    # INVOKE never retags invocation.read as business output.
                    from .remote_journal import Acceptance
                    self._remember_acceptance(call, Acceptance(record, False))
                return self._operation_reply(record, "pending" if self._is_pending(record) else "unknown")
            self._require_contract(payload, verified)
            self._check_cancelled(call)
            self._prune_journal_if_due()
            self._check_cancelled(call)
            selected = JournalOwner(reservation.receipt_ownership, reservation.service_generation,
                                    reservation.recovery_digest)
            acceptance = self._journal.accept(selected, payload.sequence, command,
                payload.contract.command_version, payload.request_digest)
            self._remember_acceptance(call, acceptance)
            if not acceptance.dispatch:
                return self._operation_reply(acceptance.record,
                    "pending" if self._is_pending(acceptance.record) else "unknown")
            # No cancellation check after commit. Queued accepted work drains
            # under close/shutdown, with the original reservation still held.
            with self._application_gate:
                with self._lock:
                    call._phase = "executing"
                context = reservation.composer.compose(command_id=command,
                    dry_run=payload.dry_run, invocation_id=acceptance.record.invocation_id,
                    operation_id=payload.transport.brain_operation,
                    result_session=payload.transport.result_session)
                projection = self._adapter.invoke(context, command, payload.arguments)
                return self._result_reply(command, payload.contract.command_version, projection,
                                           record=acceptance.record)

    def _require_contract(self, payload, verified):
        # Called only AFTER current actual-command admission, including BUSY's
        # metadata borrow. Do not disclose installed schemas to an unauthorised caller.
        command = payload.contract.command_id
        expected = command_contract(self._entries[command])
        if payload.contract != expected:
            raise ServiceRefused(RefusalCode.CONTRACT_MISMATCH, expected_contract=expected)
        if (verified.surface is EntrySurface.CLI and self._entries[command].retain_output
                and command not in RESULT_STORAGE_OPTIONAL_COMMANDS
                and payload.transport.result_session in (None, "new")):
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)

    def _status(self, authority, payload, verified):
        if not isinstance(payload, StatusRequest):
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        arguments = self._owner_arguments(authority, verified, "invocation.read")
        with self._owners.reserve(**arguments) as current:
            context = current.composer.compose_receipt_read(invocation_id="status-" + str(uuid4()),
                                                            result_session=payload.result_session)
            service = context.authorisation.service
            opening = service.result_delivery_stamp("invocation.read")
            selectors = {"sequence": payload.sequence} if payload.sequence is not None else {"invocation_id": payload.invocation_id}
            try:
                if payload.recovery_owner_id is not None:
                    record = self._journal.recover(payload.recovery_owner_id, authority.recovery_proof,
                        current.receipt_ownership.principal, **selectors)
                else:
                    selected = JournalOwner(current.receipt_ownership, current.service_generation, current.recovery_digest)
                    record = self._journal.select_live(selected, **selectors)
            except JournalError as error:
                if error.code != "expired":
                    raise
                record = None
            if record is None:
                service.check_result_delivery("invocation.read", opening)
                return WireReply(200, encode_response(OperationStateResponse("unknown",
                    payload.sequence, payload.invocation_id)))
            if self._is_pending(record):
                service.check_result_delivery("invocation.read", opening)
                return self._operation_reply(record, "pending")
            # Only this read port adopts verified original receipt ownership.
            # Current consent/authority/effect writer and private owner remain.
            reader = OwnedReceiptStore(self._root, context.clock, record.owner.ownership)
            context = replace(context, receipt_reader=reader)
            projection = self._adapter.invoke(context, "invocation.read", {"invocation_id": record.invocation_id})
            service.check_result_delivery("invocation.read", opening)
            reply = self._result_reply("invocation.read", self._entries["invocation.read"].command_version,
                                       projection, record=record)
            service.check_result_delivery("invocation.read", opening)
            return reply

    def _list_owners(self, request, verified):
        payload = request.payload
        if not isinstance(payload, ListOwnersRequest):
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        inventory = self._owners.list_owners(verified,
            include_other_principals=payload.scope is OwnerScope.ALL)
        summaries = tuple(OwnerSummary(owner.owner_id, owner.owner_kind, owner.state,
            owner.active_operations, owner.effectful) for owner in inventory.owners)
        return WireReply(200, encode_response(OwnersListResponse(payload.scope,
            summaries, inventory.opening_count)))

    def _reclaim_owner(self, request, verified):
        payload = request.payload
        if isinstance(payload, ReclaimOwnerRequest):
            response = self._reclaim_selected_owner(verified, payload.owner_id, payload.scope)
        elif isinstance(payload, ReclaimOwnersRequest):
            # One actual control reservation covers the bounded batch. Each
            # selector independently rechecks current actor/scope and retains
            # the singular owner's cleanup/quota and journal-close semantics.
            response = OwnersReclaimResponse(payload.scope, tuple(
                self._reclaim_selected_owner(verified, owner_id, payload.scope)
                for owner_id in payload.owner_ids))
        else:
            raise ServiceRefused(RefusalCode.INVALID_REQUEST)
        return WireReply(200, encode_response(response))

    def _reclaim_selected_owner(self, verified, owner_id, scope):
        try:
            outcome = self._owners.reclaim(verified, owner_id=owner_id,
                include_other_principals=scope is OwnerScope.ALL)
        finally:
            if not self._owners.is_accepting(owner_id):
                self._journal.close_owner(owner_id)
        return CloseResponse(owner_id, outcome.state)

    def _close(self, authority, verified):
        outcome = self._owners.close(owner_id=authority.owner_id, live_proof=authority.owner_proof,
                                     bearer=authority.bearer, surface=verified.surface)
        return WireReply(200, encode_response(CloseResponse(authority.owner_id, outcome.state)))

    @staticmethod
    def _result_reply(command, version, projection, *, record=None):
        # Preserve real adapter flags, especially successful result.read carrying
        # an originating error envelope. Do not retag that enclosed envelope.
        response = ResultResponse(command, version, canonical_json(projection.structured_content),
            projection.is_error, projection.exit_code, projection.concise_text,
            sequence=None if record is None else record.sequence,
            invocation_id=None if record is None else record.invocation_id,
            request_digest=None if record is None else record.request_digest,
            result_session=projection.result_session_credential)
        return WireReply(200, encode_response(response))

    def stop(self):
        """Stop new work; queued accepted workers remain owned and are NOT killed."""
        with self._lock:
            self._stopping = True
            calls = tuple(self._calls)
        self._owners.stop()
        for call in calls:
            with self._lock:
                preaccept = call._record is None
            if preaccept:
                call._cancel_before_accept.set()

    def wait_workers(self, timeout: float) -> bool:
        """Synchronous host shutdown wait, never call on the ASGI event loop.

        False is not termination. It does not cancel accepted work, prove no
        effects, finish receiver writes, or certify native owner/pin cleanup.
        """
        if type(timeout) not in (int, float) or not 0 <= timeout <= 60:
            raise ValueError("Worker drain wait must be between zero and 60 seconds.")
        with self._changed:
            return self._changed.wait_for(lambda: all(call._worker_done for call in self._calls), timeout)

    def wait_drained(self, timeout: float) -> bool:
        """Host wait for both real workers and attached response ownership to end."""
        if type(timeout) not in (int, float) or not 0 <= timeout <= 60:
            raise ValueError("Service drain wait must be between zero and 60 seconds.")
        with self._changed:
            return self._changed.wait_for(lambda: not self._calls, timeout)

    def shutdown_executors(self):
        """Join only after real workers finish; host separately drains native idle owners."""
        with self._lock:
            if not self._stopping or any(not call._worker_done for call in self._calls):
                raise RuntimeError("Stop and finish real workers before executor shutdown.")
        for executor in self._executors.values():
            executor.shutdown(wait=True, cancel_futures=False)
