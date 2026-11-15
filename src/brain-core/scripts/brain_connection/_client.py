"""One live remote owner with durable intent, exact correlation and no automatic replay."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from ._credentials import EntrySurface, RemoteCredential
from ._profile import ConnectionProfile
from ._protocol import (
    CommandContract, ConnectionOperation as Op, InvocationRequest,
    InvocationTransport, OpenRequest, StatusRequest, OpenResponse, ResultResponse,
    OperationStateResponse, CloseResponse, WireError, decode_response, encode_object,
)
from ._recovery_records import (
    RecoveryRecords, RecoveryRecordError, OwnerRecoveryRecord, InvocationIntent,
)
from ._transport import EndpointConnection, ConnectionFailure


# These exact protocol codes are emitted only before journal.accept by the
# concrete coordinator. Ambiguous storage/sequence/availability failures are
# deliberately excluded. A STATUS refusal never uses this exception.
_FIRST_PREACCEPT_REFUSALS = frozenset({
    "contract_mismatch", "authentication", "permission", "unsupported_remote",
    "resource_mismatch", "busy",
})


class ClientFailure(RuntimeError):
    """A fixed local diagnostic; never expose proofs, arguments or backend text."""

    def __init__(self, code, *, outcome_unknown=False):
        self.code = code
        self.outcome_unknown = outcome_unknown
        super().__init__({
            "lifetime": "This client cannot open or resume another remote owner.",
            "closed": "Remote client is closing or closed; explicitly create a fresh client after closure.",
            "not_open": "Explicitly open a fresh remote owner before making this call.",
            "busy": "A foreground remote operation is still owned; inspect status or close this owner.",
            "control_busy": "Both remote control operations are still owned; wait for one before another control call.",
            "acceptance_unresolved": "Acceptance is unresolved; inspect status, or close and drain this owner before explicitly creating a fresh client. Do not replay the command.",
            "protocol": "Remote response does not match this client operation; inspect status without replaying it.",
            "persistence": "Private recovery publication failed; inspect the selected recovery records before proceeding. Do not replay an uncertain command.",
        }[code])


class RemoteClient:
    """One immutable endpoint/credential and one fresh logical live owner.

    A socket reconnect retains this owner's in-memory proof. A new instance
    always OPENs afresh; recovery files never restore live authority or a sequence
    allocator. CLI OPEN's holder is persisted before business calls. MCP holder
    selection remains explicit on each invocation, matching the local adapter.
    """

    def __init__(self, profile: ConnectionProfile, credential: RemoteCredential,
                 records: RecoveryRecords):
        if not isinstance(records, RecoveryRecords):
            raise TypeError("A remote client requires its private recovery owner.")
        self._endpoint = EndpointConnection(profile, credential)
        self._profile, self._credential, self._records = profile, credential, records
        self._phase = "new"
        self._owner = None
        self._owner_record = None
        self._normal_lock = asyncio.Lock()
        self._acceptance_lock = asyncio.Lock()
        self._control_tasks = set()
        self._normal_task = None
        self._next_sequence = 1
        self._unresolved = None
        self._last_intent = None
        self._disposing = False

    @property
    def entry_surface(self) -> EntrySurface:
        """Expose the immutable credential audience without exposing its material."""
        return self._credential.surface

    @property
    def owner_record(self) -> OwnerRecoveryRecord | None:
        """Explicit private recovery handle; never contains the live proof."""
        return self._owner_record

    @property
    def last_intent(self) -> InvocationIntent | None:
        """One bounded locator for explicit follow-up, not a cached result/body."""
        return self._last_intent

    @property
    def unresolved_intent(self) -> InvocationIntent | None:
        """Return only the exact intent whose acceptance has not yet been settled."""
        return self._unresolved

    @property
    def next_sequence(self) -> int:
        """Expose the live allocator; private records never restore this state."""
        return self._next_sequence

    def _require_owner(self, *, controls=False):
        allowed = {"open", "closing", "setup_failed"} if controls else {"open"}
        if self._disposing or self._phase in {"closed", "disposed"}:
            raise ClientFailure("closed")
        if self._owner is None or self._phase not in allowed:
            raise ClientFailure("not_open")
        return self._owner

    def _proofs(self, owner):
        return {"owner_id": owner.owner_id, "owner_proof": owner.live_proof}

    async def _wire(self, operation, payload=None, **proofs):
        value = await self._endpoint.request(operation, payload, **proofs)
        try:
            # EndpointConnection already enforces byte limits and strict JSON.
            # The second boundary establishes the closed typed protocol union.
            return decode_response(operation, encode_object(value))
        except WireError:
            raise ClientFailure("protocol", outcome_unknown=operation is Op.INVOKE) from None

    def _operation_finished(self, task):
        if self._normal_task is task:
            self._normal_task = None
        else:
            self._control_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # Observe detached failures without retaining output.

    async def _normal(self, work):
        async with self._normal_lock:
            if self._disposing:
                raise ClientFailure("closed")
            if self._normal_task is not None:
                raise ClientFailure("busy", outcome_unknown=self._unresolved is not None)
            task = asyncio.create_task(work())
            self._normal_task = task
            task.add_done_callback(self._operation_finished)
        # Foreground cancellation leaves one actual operation strongly owned.
        # It cannot release the allocator for a second mutation or lose OPEN's
        # private publication while its filesystem thread is still running.
        return await asyncio.shield(task)

    async def _control(self, work):
        if self._disposing:
            raise ClientFailure("closed")
        if len(self._control_tasks) >= 2:
            raise ClientFailure("control_busy", outcome_unknown=self._unresolved is not None)
        task = asyncio.create_task(work())
        self._control_tasks.add(task)
        task.add_done_callback(self._operation_finished)
        return await asyncio.shield(task)

    async def open(self, *, result_session=None) -> OwnerRecoveryRecord:
        """Explicitly create this instance's sole owner, persisting it before use."""
        return await self._normal(lambda: self._open(result_session))

    async def _open(self, result_session):
        if self._phase != "new":
            raise ClientFailure("lifetime")
        payload = OpenRequest(self._credential.surface, result_session)
        self._phase = "opening"
        try:
            response = await self._wire(Op.OPEN_OWNER, payload.to_wire())
        except (ConnectionFailure, ClientFailure, WireError, asyncio.CancelledError):
            # A lost OPEN response cannot recover its once-issued secrets.
            # A new owner requires a deliberate new client, never another OPEN.
            self._phase = "open_unknown"
            raise
        expected_kind = self._credential.surface.owner_kind
        if not isinstance(response, OpenResponse) or response.owner_kind != expected_kind:
            self._phase = "open_unknown"
            raise ClientFailure("protocol")
        if (result_session is not None
                and (response.holder_state != "available"
                     or response.result_session not in (None, result_session))):
            self._phase = "open_unknown"
            raise ClientFailure("protocol")
        known_holder = response.result_session if result_session is None else result_session
        if (self._credential.surface is EntrySurface.CLI
                and response.holder_state == "available" and known_holder is None):
            self._phase = "open_unknown"
            raise ClientFailure("protocol")
        self._owner = response
        self._phase = "setup_failed"
        try:
            record = await asyncio.to_thread(self._records.remember_owner,
                profile=self._profile, surface=self._credential.surface,
                original_credential_id=self._credential.credential_id,
                service_generation=response.service_generation,
                owner_id=response.owner_id, recovery_proof=response.recovery_proof,
                result_session=known_holder)
        except (RecoveryRecordError, OSError):
            # Keep the real live owner in memory for explicit CLOSE. No business
            # call is allowed, and no successful durable publication is claimed.
            raise ClientFailure("persistence") from None
        self._owner_record = record
        if self._phase != "setup_failed" or self._disposing:
            raise ClientFailure("closed")
        self._phase = "open"
        return record

    @staticmethod
    def _contract(value, *, command_id=None):
        if (not isinstance(value, CommandContract)
                or command_id is not None and value.command_id != command_id):
            raise TypeError("Use the installed canonical contract for this operation.")
        return value

    @staticmethod
    def _result(response, contract):
        if (not isinstance(response, ResultResponse)
                or response.command_id != contract.command_id
                or response.command_version != contract.command_version):
            raise ClientFailure("protocol", outcome_unknown=True)
        envelope = response.envelope
        # result.read alone may carry a retained source's identity and status.
        # The real adapter must validate its selector/origin provenance using
        # the existing canonical navigation validator before displaying it.
        if contract.command_id != "result.read" and (
                envelope["command"] != contract.command_id
                or envelope["command_version"] != contract.command_version):
            raise ClientFailure("protocol", outcome_unknown=True)
        return response

    def _transport(self, selected):
        selected = InvocationTransport() if selected is None else selected
        if not isinstance(selected, InvocationTransport):
            raise TypeError("Use typed invocation transport controls.")
        if self._credential.surface is EntrySurface.CLI:
            known = self._owner_record.result_session
            if selected.result_session is None:
                selected = replace(selected, result_session=known)
            elif selected.result_session != known:
                raise ValueError("A CLI job cannot replace its OPEN-selected holder.")
        return selected

    async def invoke(self, contract: CommandContract, arguments: dict, *,
                     transport: InvocationTransport | None = None, dry_run=False):
        """Publish one exact intent, send once, return the actual typed wire frame."""
        self._contract(contract)
        # Freeze caller-owned arguments before scheduling the owned task.
        captured = InvocationRequest.create(1, contract, arguments,
            transport=InvocationTransport() if transport is None else transport, dry_run=dry_run)
        return await self._normal(lambda: self._invoke(captured))

    async def _invoke(self, captured):
        owner = self._require_owner()
        if self._unresolved is not None:
            raise ClientFailure("acceptance_unresolved", outcome_unknown=True)
        request = InvocationRequest.create(self._next_sequence, captured.contract, captured.arguments,
            transport=self._transport(captured.transport), dry_run=captured.dry_run)
        record = self._owner_record
        try:
            intent = await asyncio.to_thread(self._records.remember_intent, record,
                sequence=request.sequence, command_id=request.contract.command_id,
                command_version=request.contract.command_version,
                request_schema_digest=request.contract.request_schema_digest,
                result_schema_digest=request.contract.result_schema_digest,
                request_digest=request.request_digest,
                result_session=request.transport.result_session
                    if request.transport.result_session != "new" else None)
        except (RecoveryRecordError, OSError):
            raise ClientFailure("persistence") from None
        # CLOSE can run while the private writer waits. A successful intent file
        # does not override closure or entitle this prepared command to send.
        self._require_owner()
        self._unresolved = self._last_intent = intent
        try:
            response = await self._wire(Op.INVOKE, request.to_wire(), **self._proofs(owner))
        except ConnectionFailure as error:
            # This call began with no earlier unresolved attempt. A complete
            # first preaccept refusal permits a NEW explicit corrected intent,
            # not an automatic resend. Later STATUS failures never clear it.
            if (not error.outcome_unknown or error.code in _FIRST_PREACCEPT_REFUSALS):
                if self._unresolved == intent:
                    self._unresolved = None
            raise
        if isinstance(response, ResultResponse):
            self._result(response, request.contract)
            self._holder_response(response, request.transport.result_session)
        elif not isinstance(response, OperationStateResponse):
            raise ClientFailure("protocol", outcome_unknown=True)
        await self._learn(record, intent, response)
        return response

    async def _learn(self, record, intent, response):
        sequence, invocation, digest = response.sequence, response.invocation_id, response.request_digest
        if digest is None:
            if (not isinstance(response, OperationStateResponse) or response.state != "unknown"
                    or sequence != intent.sequence or invocation is not None):
                raise ClientFailure("protocol", outcome_unknown=True)
            return
        if sequence != intent.sequence or digest != intent.request_digest:
            raise ClientFailure("protocol", outcome_unknown=True)
        async with self._acceptance_lock:
            try:
                await asyncio.to_thread(self._records.remember_acceptance, intent, owner=record,
                    sequence=sequence, invocation_id=invocation, request_digest=digest)
            except (RecoveryRecordError, OSError):
                raise ClientFailure("persistence", outcome_unknown=True) from None
            if record == self._owner_record and self._unresolved == intent:
                if self._next_sequence != intent.sequence:
                    raise RuntimeError("Remote allocator changed without resolving its exact intent.")
                self._next_sequence += 1
                self._unresolved = None

    def _holder_response(self, response, supplied):
        issued = response.result_session
        if issued is None:
            return
        if self._credential.surface is EntrySurface.CLI:
            if issued != self._owner_record.result_session:
                raise ClientFailure("protocol", outcome_unknown=True)
        elif supplied not in (None, "new") and issued != supplied:
            raise ClientFailure("protocol", outcome_unknown=True)
        # MCP forwards actual once-issued metadata without selecting it for a
        # later invocation. The caller retains its existing brain_session role.

    async def catalogue(self, contract: CommandContract):
        """Canonical default command.list page; no discovery prerequisite for INVOKE."""
        self._contract(contract, command_id="command.list")
        return await self._normal(lambda: self._catalogue(contract))

    async def _catalogue(self, contract):
        owner = self._require_owner()
        response = self._result(await self._wire(Op.CATALOGUE, **self._proofs(owner)), contract)
        self._holder_response(response, None)
        return response

    async def status(self, contract: CommandContract, *, intent: InvocationIntent | None = None,
                     owner_record: OwnerRecoveryRecord | None = None, result_session=None):
        """Own an explicit recovery lookup through its final private publication."""
        self._contract(contract, command_id="invocation.read")
        return await self._control(lambda: self._status(contract, intent, owner_record, result_session))

    async def _status(self, contract, intent, owner_record, result_session):
        owner = self._require_owner(controls=True)
        selected = self._owner_record if owner_record is None else owner_record
        intent = self._unresolved if intent is None else intent
        if not isinstance(selected, OwnerRecoveryRecord) or not isinstance(intent, InvocationIntent):
            raise ValueError("Select the exact private owner and invocation intent to inspect.")
        # Re-read the explicitly selected private files, never scan by a
        # public invocation ID or bind recovery to an obsolete key ID.
        selected_file = await asyncio.to_thread(self._records.select_owner, selected.record_id,
            resource_id=self._profile.resource_id, surface=self._credential.surface)
        selected_intent = await asyncio.to_thread(self._records.select_intent,
            intent.record_id, owner=selected_file)
        if selected_file != selected or selected_intent != intent:
            raise RecoveryRecordError()
        old = selected != self._owner_record
        payload = StatusRequest(sequence=intent.sequence,
            recovery_owner_id=selected.owner_id if old else None, result_session=result_session)
        proofs = self._proofs(owner)
        if old:
            proofs["recovery_proof"] = selected.recovery_proof
        response = await self._wire(Op.STATUS, payload.to_wire(), **proofs)
        if isinstance(response, ResultResponse):
            self._result(response, contract)
            if response.result_session is not None:
                raise ClientFailure("protocol", outcome_unknown=True)
        elif not isinstance(response, OperationStateResponse):
            raise ClientFailure("protocol", outcome_unknown=True)
        await self._learn(selected, intent, response)
        return response

    async def close_owner(self) -> CloseResponse:
        """Own one idempotent close observation; draining is not closed."""
        return await self._control(self._close_owner)

    async def _close_owner(self):
        owner = self._require_owner(controls=True)
        self._phase = "closing"
        response = await self._wire(Op.CLOSE_OWNER, {}, **self._proofs(owner))
        if not isinstance(response, CloseResponse) or response.owner_id != owner.owner_id:
            raise ClientFailure("protocol", outcome_unknown=True)
        if response.state == "closed":
            self._phase = "closed"
        # Keep the immutable intent/recovery handle in every state. Closure is
        # not an original execution result and never authorises replay.
        return response

    async def aclose(self):
        """Join all actual owned operations before disposal, without an implicit CLOSE."""
        self._disposing = True
        tasks = tuple(self._control_tasks)
        if self._normal_task is not None:
            tasks += (self._normal_task,)
        # Operation awaiters retain their own results/errors. This join settles
        # ownership, not execution outcomes or recovery of a lost response.
        await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)
        await self._endpoint.aclose()
        self._owner = None
        self._phase = "disposed"
