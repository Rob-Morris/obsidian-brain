"""Actual service admission, acceptance, worker lifetime and receipt recovery."""

from copy import deepcopy
from threading import Event
from dataclasses import replace
import pytest
from brain_connection import EntrySurface
from brain_connection._secrets import generate_secret, secret_digest
from _application.preparation import canonical_json, content_digest
from _bootstrap import private_files
from _bootstrap.consent_state import StoreClosedError
from _command_interface.remote_journal import JournalOwner, RemoteOperationJournal
from _common._yaml import dump_mapping_text
from remote_test_support import hosted, service_host, service_receive, service_wait_accepted

from brain_connection._protocol import (
    ConnectionOperation as Operation, RequestAuthority, DecodedRequest,
    OpenRequest, InvocationRequest, InvocationTransport, StatusRequest,
    ResultResponse, OperationStateResponse, RefusalCode, ProtocolLimits,
    ListOwnersRequest, ReclaimOwnerRequest, OwnerScope, OpenResponse,
    decode_response, decode_refusal,
)
from _command_interface.remote_contracts import command_contract
from _command_interface.remote_service import RemoteService, ServiceRefused
from _command_interface.remote_journal import JournalError
from _command_interface.remote_owners import OwnerLifecycleError


@pytest.mark.parametrize("limits", [
    ProtocolLimits(max_headers_bytes=32768), ProtocolLimits(max_envelope_bytes=2097152),
    ProtocolLimits(receive_deadline_seconds=20), ProtocolLimits(max_live_owners=127),
])
def test_service_rejects_misreported_limits_before_worker_allocation(service_host, monkeypatch, limits):
    from _command_interface import remote_service
    monkeypatch.setattr(remote_service, "ThreadPoolExecutor",
        lambda **_: pytest.fail("inconsistent service allocated workers"))
    with pytest.raises(ValueError, match="limits"):
        RemoteService(resolver=service_host.hosted.resolver, owners=service_host.hosted.manager,
            journal=service_host.journal, limits=limits)


def test_service_cli_open_issues_once_and_existing_holder_is_not_reexported(service_host):
    fixture = service_host
    cli = fixture.hosted.issue_cli()
    def open_cli(holder=None, bearer=None):
        return service_receive(fixture.service, fixture.request(Operation.OPEN_OWNER,
            payload=OpenRequest(EntrySurface.CLI, holder), surface=EntrySurface.CLI,
            bearer=cli.bearer if bearer is None else bearer))
    first = open_cli()
    assert isinstance(first, OpenResponse) and first.holder_state == "available"
    assert first.result_session is not None
    second = open_cli(first.result_session)
    assert isinstance(second, OpenResponse) and second.owner_id != first.owner_id
    assert second.holder_state == "available" and second.result_session is None
    assert "result_session" not in second.to_wire()
    before = set(fixture.hosted.manager._owners)
    assert open_cli("f" * 64).code is RefusalCode.INVALID_REQUEST
    assert open_cli(first.result_session, fixture.hosted.issue_cli("two").bearer).code is RefusalCode.INVALID_REQUEST
    assert set(fixture.hosted.manager._owners) == before
    read = InvocationRequest.create(1, command_contract(fixture.service._entries["vault.read-file"]),
        {"path": "README.md"}, transport=InvocationTransport(first.result_session))
    result = service_receive(fixture.service, fixture.request(Operation.INVOKE, second, read,
        surface=EntrySurface.CLI, bearer=cli.bearer))
    assert isinstance(result, ResultResponse) and not result.is_error


@pytest.mark.parametrize("hosted", [{"max_owners": 2, "max_principal_owners": 1}], indirect=True)
def test_service_ownerless_controls_at_cap_use_reserved_lane_and_close_target_journal(service_host, monkeypatch):
    fixture = service_host
    cli = fixture.hosted.issue_cli()
    opened, other = fixture.hosted.open(), fixture.hosted.open("two")
    with pytest.raises(OwnerLifecycleError) as capacity:
        fixture.hosted.open()
    assert capacity.value.code == "capacity"
    with fixture.hosted.reserve(opened) as reservation:
        old = JournalOwner(reservation.receipt_ownership, reservation.service_generation,
            reservation.recovery_digest)
    final = service_receive(fixture.service, fixture.request(Operation.INVOKE, opened, fixture.invocation()))
    assert isinstance(final, ResultResponse) and not final.is_error
    before = set(fixture.hosted.parent.iterdir())
    entered, release = Event(), Event()
    verify = fixture.hosted.resolver.verify_credential
    def pause(bearer, *, surface):
        if surface is EntrySurface.MCP:
            entered.set()
            assert release.wait(5)
        return verify(bearer, surface=surface)
    monkeypatch.setattr(fixture.hosted.resolver, "verify_credential", pause)
    calls = [fixture.service.submit(fixture.request(Operation.CATALOGUE, opened)) for _ in range(16)]
    try:
        assert entered.wait(2)
        listed = service_receive(fixture.service, fixture.request(Operation.LIST_OWNERS,
            payload=ListOwnersRequest(), surface=EntrySurface.CLI, bearer=cli.bearer))
        assert {item.owner_id for item in listed.owners} == {opened.owner_id}
        assert set(fixture.hosted.parent.iterdir()) == before
        reclaimed = service_receive(fixture.service, fixture.request(Operation.RECLAIM_OWNER,
            payload=ReclaimOwnerRequest(opened.owner_id), surface=EntrySurface.CLI, bearer=cli.bearer))
        assert reclaimed.owner_id == opened.owner_id and reclaimed.state == "closed"
        assert fixture.hosted.manager.is_accepting(other.owner_id)
        with pytest.raises(JournalError) as closed:
            fixture.journal.accept(old, 2, "vault.read-file", 1, content_digest("new-intent"))
        assert closed.value.code == "closed"
    finally:
        release.set()
        for call in calls:
            call._reply.result(timeout=5)
            call.sent()


def test_service_ownerless_control_quota_counts_attached_receivers_and_verifies_scope(service_host):
    fixture = service_host
    cli = fixture.hosted.issue_cli()
    request = fixture.request(Operation.LIST_OWNERS, payload=ListOwnersRequest(),
        surface=EntrySurface.CLI, bearer=cli.bearer)
    calls = []
    try:
        for _ in range(2):
            call = fixture.service.submit(request)
            calls.append(call)
            assert call._reply.result(timeout=5).status == 200
        assert fixture.service._used["control"] == 2
        assert service_receive(fixture.service, request).code is RefusalCode.CAPACITY
        calls.pop().sent()
        assert service_receive(fixture.service, request).scope is OwnerScope.OWN
    finally:
        for call in calls:
            call.sent()
    mismatch = replace(request, authority=replace(request.authority, credential_surface=EntrySurface.MCP))
    assert service_receive(fixture.service, mismatch).code is RefusalCode.AUTHENTICATION
    mcp = fixture.request(Operation.LIST_OWNERS, payload=ListOwnersRequest())
    assert service_receive(fixture.service, mcp).code is RefusalCode.UNSUPPORTED_REMOTE



def test_service_real_effect_duplicate_ack_and_explicit_receipt_lookup(service_host):
    fixture = service_host
    opened = fixture.hosted.open()
    payload = fixture.invocation()
    request = fixture.request(Operation.INVOKE, opened, payload)
    final = service_receive(fixture.service, request)
    assert isinstance(final, ResultResponse) and not final.is_error, final.envelope
    assert final.command_id == "document.write-body"
    assert (final.sequence, final.request_digest) == (1, payload.request_digest)
    duplicate = service_receive(fixture.service, request)
    assert isinstance(duplicate, OperationStateResponse) and duplicate.state == "unknown"
    assert (duplicate.sequence, duplicate.invocation_id, duplicate.request_digest) == (
        final.sequence, final.invocation_id, final.request_digest)
    assert fixture.note.read_text().count("exactly-once") == 1
    status = service_receive(fixture.service,
        fixture.request(Operation.STATUS, opened, StatusRequest(sequence=1)))
    assert isinstance(status, ResultResponse) and status.command_id == "invocation.read"
    assert status.invocation_id == final.invocation_id
    assert status.envelope["result"]["outcome"]["receipt"]["state"] == "committed"
    assert not fixture.service._calls and not fixture.service._principal_used


def test_service_busy_duplicate_and_next_sequence_do_not_reexecute(service_host, monkeypatch):
    fixture, entered, release = service_host, Event(), Event()
    opened = fixture.hosted.open()
    composer = fixture.hosted.manager._owners[opened.owner_id].composer
    native = composer.compose
    def pause(*args, **kwargs):
        if kwargs["command_id"] == "document.write-body":
            entered.set()
            assert release.wait(5)
        return native(*args, **kwargs)
    monkeypatch.setattr(composer, "compose", pause)
    payload = fixture.invocation()
    request = fixture.request(Operation.INVOKE, opened, payload)
    first = fixture.service.submit(request)
    try:
        assert entered.wait(3)
        accepted = service_wait_accepted(first)
        duplicate = service_receive(fixture.service, request)
        assert isinstance(duplicate, OperationStateResponse) and duplicate.state == "pending"
        assert (duplicate.sequence, duplicate.invocation_id, duplicate.request_digest) == (
            accepted.sequence, accepted.invocation_id, accepted.request_digest)
        next_request = fixture.request(Operation.INVOKE, opened, replace(payload, sequence=2))
        assert service_receive(fixture.service, next_request).code is RefusalCode.BUSY
        changed = fixture.invocation(marker="a different request\n")
        conflict = service_receive(fixture.service, fixture.request(Operation.INVOKE, opened, changed))
        assert conflict.code is RefusalCode.SEQUENCE_CONFLICT
        assert first.accepted_reply().status == 202
    finally:
        release.set()
        first._reply.result(timeout=5)
        first.sent()
    assert fixture.note.read_text().count("exactly-once") == 1


def test_service_serial_gate_accepted_queue_survives_detach_close_and_stop(service_host, monkeypatch):
    fixture, entered, release = service_host, Event(), Event()
    first_owner, queued_owner = fixture.hosted.open(), fixture.hosted.open("two")
    first_composer = fixture.hosted.manager._owners[first_owner.owner_id].composer
    second_composer = fixture.hosted.manager._owners[queued_owner.owner_id].composer
    original_first, original_second = first_composer.compose, second_composer.compose
    second_entered = Event()
    def pause_first(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_first(*args, **kwargs)
    def observe_second(*args, **kwargs):
        second_entered.set()
        return original_second(*args, **kwargs)
    monkeypatch.setattr(first_composer, "compose", pause_first)
    monkeypatch.setattr(second_composer, "compose", observe_second)
    observed_reads = []
    adapter_type = type(fixture.service._adapter)
    native_invoke = adapter_type.invoke
    def observe_read(adapter, context, command, arguments):
        projection = native_invoke(adapter, context, command, arguments)
        if adapter is fixture.service._adapter and command == "vault.read-file":
            observed_reads.append(projection)
        return projection
    monkeypatch.setattr(adapter_type, "invoke", observe_read)
    first = fixture.service.submit(fixture.request(Operation.INVOKE, first_owner, fixture.invocation()))
    queued = None
    try:
        assert entered.wait(3)
        queued = fixture.service.submit(fixture.request(Operation.INVOKE, queued_owner,
            fixture.invocation(command="vault.read-file", arguments={"path": "README.md"}), name="two"))
        accepted = service_wait_accepted(queued)
        assert not second_entered.is_set(), "a second canonical execution escaped the one-Brain gate"
        status = service_receive(fixture.service, fixture.request(Operation.STATUS, queued_owner,
            StatusRequest(sequence=1), name="two"))
        assert isinstance(status, OperationStateResponse) and status.state == "pending"
        assert status.invocation_id == accepted.invocation_id
        closed = service_receive(fixture.service,
            fixture.request(Operation.CLOSE_OWNER, queued_owner, name="two"))
        assert closed.state == "draining"
        queued.detach()
        with fixture.service._lock:
            assert queued in fixture.service._calls and fixture.service._used["normal"] == 2
        fixture.service.stop()
        assert not fixture.service.wait_workers(0)
    finally:
        release.set()
        first._reply.result(timeout=5)
        first.sent()
        if queued is not None:
            queued._reply.result(timeout=5)
            queued.detach()
    # Close/stop changes live admission, not the already admitted native lifetime.
    # If current policy still admits it, accepted work reaches the canonical path.
    assert second_entered.is_set()
    assert len(observed_reads) == 1 and not observed_reads[0].is_error
    assert "exactly-once" in observed_reads[0].structured_content["result"]["content"]
    assert fixture.service.wait_workers(0) and not fixture.service._calls


def test_service_principal_quota_is_verified_and_receiver_cannot_release_worker(service_host, monkeypatch):
    fixture, entered, release = service_host, Event(), Event()
    opened = [fixture.hosted.open() for _ in range(5)]
    native = fixture.service._journal.accept
    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return native(*args, **kwargs)
    monkeypatch.setattr(fixture.service._journal, "accept", pause)
    payload = fixture.invocation(command="vault.read-file", arguments={"path": fixture.note.name})
    calls = []
    try:
        for selected in opened[:4]:
            calls.append(fixture.service.submit(fixture.request(Operation.INVOKE, selected, payload)))
        assert entered.wait(3)
        with fixture.service._changed:
            assert fixture.service._changed.wait_for(
                lambda: fixture.service._principal_used.get(("normal", "one"), 0) == 4, timeout=3)
        refused = service_receive(fixture.service, fixture.request(Operation.INVOKE, opened[4], payload))
        assert refused.code is RefusalCode.CAPACITY
        calls[0].detach()
        with fixture.service._lock:
            assert calls[0] in fixture.service._calls
            assert fixture.service._principal_used[("normal", "one")] == 4
    finally:
        release.set()
        for call in calls:
            call._reply.result(timeout=5)
            call.sent()
    assert not fixture.service._calls and not fixture.service._principal_used


def test_service_cancel_before_accept_does_not_commit(service_host, monkeypatch):
    fixture, verified, release = service_host, Event(), Event()
    opened = fixture.hosted.open()
    native = fixture.hosted.resolver.verify_credential
    def pause(*args, **kwargs):
        result = native(*args, **kwargs)
        verified.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr(fixture.hosted.resolver, "verify_credential", pause)
    call = fixture.service.submit(fixture.request(Operation.INVOKE, opened, fixture.invocation()))
    try:
        assert verified.wait(3)
        call.detach()
    finally:
        release.set()
        assert call._reply.result(timeout=5) is None
    assert "exactly-once" not in fixture.note.read_text()
    assert not fixture.service._calls
    with fixture.hosted.reserve(opened) as current:
        selected = JournalOwner(current.receipt_ownership, current.service_generation, current.recovery_digest)
        assert fixture.journal.select_live(selected, sequence=1) is None


def test_service_scope_hint_and_foreign_bearer_never_adopt_or_revoke_owner(service_host):
    fixture = service_host
    opened = fixture.hosted.open()
    payload = fixture.invocation(command="vault.read-file", arguments={"path": fixture.note.name})
    mismatch = fixture.request(Operation.INVOKE, opened, payload, surface=EntrySurface.CLI)
    assert service_receive(fixture.service, mismatch).code is RefusalCode.AUTHENTICATION
    foreign = fixture.request(Operation.INVOKE, opened, payload, name="two")
    assert service_receive(fixture.service, foreign).code is RefusalCode.AUTHENTICATION
    wrong_open = fixture.request(Operation.OPEN_OWNER, payload=OpenRequest(EntrySurface.CLI))
    assert service_receive(fixture.service, wrong_open).code is RefusalCode.AUTHENTICATION
    valid = service_receive(fixture.service, fixture.request(Operation.INVOKE, opened, payload))
    assert isinstance(valid, ResultResponse)
    assert fixture.hosted.manager.is_accepting(opened.owner_id)


def test_service_close_after_owner_removal_is_authenticated_and_idempotent(service_host):
    fixture = service_host
    opened = fixture.hosted.open()
    request = fixture.request(Operation.CLOSE_OWNER, opened)
    assert service_receive(fixture.service, request).state == "closed"
    assert opened.owner_id not in fixture.hosted.manager._owners
    assert service_receive(fixture.service, request).state == "closed"
    bad_scope = fixture.request(Operation.CLOSE_OWNER, opened, surface=EntrySurface.CLI)
    assert service_receive(fixture.service, bad_scope).code is RefusalCode.AUTHENTICATION


def test_service_old_owner_recovery_uses_current_reader_permission_and_separate_proof(service_host):
    fixture = service_host
    old = fixture.hosted.open()
    final = service_receive(fixture.service, fixture.request(Operation.INVOKE, old, fixture.invocation()))
    service_receive(fixture.service, fixture.request(Operation.CLOSE_OWNER, old))
    current = fixture.hosted.open()
    query = StatusRequest(invocation_id=final.invocation_id, recovery_owner_id=old.owner_id)
    request = fixture.request(Operation.STATUS, current, query, recovery_proof=old.recovery_proof)
    found = service_receive(fixture.service, request)
    assert isinstance(found, ResultResponse) and found.command_id == "invocation.read"
    assert found.invocation_id == final.invocation_id
    denied = fixture.request(Operation.STATUS, current, query, recovery_proof=generate_secret())
    assert service_receive(fixture.service, denied).code is RefusalCode.OWNER_UNAVAILABLE
    other = fixture.hosted.open("two")
    foreign = fixture.request(Operation.STATUS, other, query, name="two", recovery_proof=old.recovery_proof)
    assert service_receive(fixture.service, foreign).code is RefusalCode.OWNER_UNAVAILABLE
    changed = deepcopy(fixture.hosted.raw)
    changed["vault"]["profiles"]["remote-full"]["allow"].remove("invocation.read")
    fixture.hosted.path.write_text(dump_mapping_text(changed))
    assert service_receive(fixture.service, request).code is RefusalCode.PERMISSION


def test_service_status_guard_rejects_private_receipt_after_policy_changes(service_host, monkeypatch):
    from _command_interface.receipts import OwnedReceiptStore
    fixture = service_host
    opened = fixture.hosted.open()
    final = service_receive(fixture.service, fixture.request(Operation.INVOKE, opened, fixture.invocation()))
    native = OwnedReceiptStore.read
    changed = deepcopy(fixture.hosted.raw)
    changed["vault"]["profiles"]["remote-full"]["allow"].remove("invocation.read")
    read = []
    def change_after_read(self, reference):
        result = native(self, reference)
        if reference.invocation_id == final.invocation_id:
            read.append(reference)
            fixture.hosted.path.write_text(dump_mapping_text(changed))
        return result
    monkeypatch.setattr(OwnedReceiptStore, "read", change_after_read)
    refused = service_receive(fixture.service,
        fixture.request(Operation.STATUS, opened, StatusRequest(sequence=1)))
    assert read and refused.code is RefusalCode.PERMISSION
    assert not hasattr(refused, "envelope_json")


def test_service_failed_projection_after_commit_returns_original_mapping_without_replay(service_host, monkeypatch):
    from brain_connection._protocol import WireError
    fixture = service_host
    opened = fixture.hosted.open()
    payload = fixture.invocation()
    request = fixture.request(Operation.INVOKE, opened, payload)
    def cannot_frame(*_args, **_kwargs):
        raise WireError("capacity")
    monkeypatch.setattr(fixture.service, "_result_reply", cannot_frame)
    unknown = service_receive(fixture.service, request)
    assert isinstance(unknown, OperationStateResponse) and unknown.state == "unknown"
    assert unknown.request_digest == payload.request_digest
    duplicate = service_receive(fixture.service, request)
    assert duplicate == unknown
    assert fixture.note.read_text().count("exactly-once") == 1


def test_select_live_is_read_only_bound_to_owner_and_expiry(service_host):
    fixture = service_host
    opened = fixture.hosted.open()
    with fixture.hosted.reserve(opened) as admitted:
        selected = JournalOwner(admitted.receipt_ownership, admitted.service_generation, admitted.recovery_digest)
        version = fixture.service._entries["vault.read-file"].command_version
        assert fixture.journal.select_live(selected, sequence=1) is None
        accepted = fixture.journal.accept(selected, 1, "vault.read-file", version, content_digest("fixture"))
        before = (fixture.hosted.tmp / "service-journal/journal.sqlite3").read_bytes()
        assert fixture.journal.select_live(selected, sequence=1) == accepted.record
        assert fixture.journal.select_live(selected, invocation_id=accepted.record.invocation_id) == accepted.record
        assert fixture.journal.select_live(selected, sequence=2) is None
        assert fixture.journal.select_live(selected, invocation_id="absent") is None
        assert (fixture.hosted.tmp / "service-journal/journal.sqlite3").read_bytes() == before
        forged = replace(selected, recovery_digest=secret_digest(generate_secret()))
        with pytest.raises(JournalError) as caught:
            fixture.journal.select_live(forged, sequence=1)
        assert caught.value.code == "conflict"
        fixture.journal._clock = lambda: accepted.record.expires_at
        assert fixture.journal.select_live(selected, sequence=1) is None
        # Expiry cannot free the high-water mark to permit replay.
        with pytest.raises(JournalError) as caught:
            fixture.journal.accept(selected, 1, "vault.read-file", version, content_digest("fixture"))
        assert caught.value.code == "expired"
        fixture.journal.close_owner(opened.owner_id)
        with pytest.raises(JournalError) as caught:
            fixture.journal.select_live(selected, sequence=1)
        assert caught.value.code == "closed"


def test_service_preclose_reservation_late_first_commit_is_finalised_without_polling(service_host, monkeypatch):
    fixture, before_commit, release = service_host, Event(), Event()
    opened = fixture.hosted.open()
    native = fixture.journal.accept
    def pause(*args, **kwargs):
        before_commit.set()
        assert release.wait(5)
        return native(*args, **kwargs)
    monkeypatch.setattr(fixture.journal, "accept", pause)
    payload = fixture.invocation()
    call = fixture.service.submit(fixture.request(Operation.INVOKE, opened, payload))
    try:
        assert before_commit.wait(3)
        closed = service_receive(fixture.service,
            fixture.request(Operation.CLOSE_OWNER, opened))
        assert closed.state == "draining"
        assert not fixture.hosted.manager.is_accepting(opened.owner_id)
    finally:
        release.set()
        final = call._reply.result(timeout=5)
        call.sent()
    assert isinstance(decode_response(Operation.INVOKE, final.body), ResultResponse)
    fresh = fixture.hosted.open()
    with fixture.hosted.reserve(fresh, "invocation.read") as current:
        record = fixture.journal.recover(opened.owner_id, opened.recovery_proof,
            current.receipt_ownership.principal, sequence=1)
    with pytest.raises(JournalError) as caught:
        fixture.journal.lookup(record.owner, 1, record.command_id, record.command_version, record.request_digest)
    assert caught.value.code == "closed"
    assert fixture.note.read_text().count("exactly-once") == 1


def test_service_commit_failure_never_dispatches_and_does_not_consume_sequence(service_host, monkeypatch):
    fixture = service_host
    opened = fixture.hosted.open()
    payload = fixture.invocation()
    request = fixture.request(Operation.INVOKE, opened, payload)
    native = fixture.journal.accept
    def refuse(*_args, **_kwargs):
        raise JournalError("capacity")
    monkeypatch.setattr(fixture.journal, "accept", refuse)
    assert service_receive(fixture.service, request).code is RefusalCode.CAPACITY
    assert "exactly-once" not in fixture.note.read_text()
    monkeypatch.setattr(fixture.journal, "accept", native)
    result = service_receive(fixture.service, request)
    assert isinstance(result, ResultResponse) and result.sequence == 1
    assert fixture.note.read_text().count("exactly-once") == 1
