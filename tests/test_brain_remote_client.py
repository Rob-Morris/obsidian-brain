"""Remote client persistence, uncertainty, response correlation and owned cancellation."""

import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler
import json
from threading import Event
from uuid import uuid4

import httpx2
import pytest

from _bootstrap import private_files
from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential
from brain_connection import _transport
from brain_connection._client import RemoteClient, ClientFailure
from brain_connection._protocol import (
    CommandContract, ConnectionOperation as Op, InvocationTransport, OpenResponse,
    ResourceResponse, ResultResponse, OperationStateResponse, CloseResponse,
    Refusal, RefusalCode, encode_response, encode_refusal, decode_request,
)
from brain_connection._recovery_records import RecoveryRecords, RecoveryRecordError
from brain_connection._secrets import generate_secret
from connection_test_support import TestAuthority, TLSBrainPeer
from connection_test_support import ControlledBody


DIGEST = "sha256:" + "1" * 64
HOLDER = "a" * 64
BUSINESS = CommandContract("test.write", 1, DIGEST, DIGEST)
STATUS = CommandContract("invocation.read", 1, DIGEST, DIGEST)
CATALOGUE = CommandContract("command.list", 5, DIGEST, DIGEST)


def result(contract, *, sequence=None, invocation_id=None, request_digest=None,
           envelope=None, result_session=None, is_error=False, exit_code=0):
    envelope = envelope or {"schema": "brain.command-result/1",
        "command": contract.command_id, "command_version": contract.command_version,
        "status": "ok", "warnings": [], "result": {}}
    return ResultResponse(contract.command_id, contract.command_version,
        json.dumps(envelope), is_error, exit_code, contract.command_id + ": ok",
        sequence, invocation_id, request_digest, result_session)


def response(value, *, status=200):
    return httpx2.Response(status, headers={"content-type": "application/json"},
        stream=ControlledBody(encode_response(value)))


class ScriptedPeer:
    def __init__(self, profile, records_directory):
        self.profile, self.directory = profile, records_directory
        self.requests, self.invokes, self.statuses = [], [], []
        self.opened = []
        self.invoke_reply = self.status_reply = None
        self.close_states = ["closed"]
        self.close_reply = None
        self.catalogue_holder = None

    def opened_owner(self, surface, supplied=None):
        holder_state = "available" if surface is EntrySurface.CLI else "unselected"
        owner = OpenResponse("owner-" + uuid4().hex,
            "cli-job" if surface is EntrySurface.CLI else "mcp-instance",
            "service-generation", generate_secret(), generate_secret(),
            holder_state, HOLDER if surface is EntrySurface.CLI and supplied is None else None)
        self.opened.append(owner)
        return owner

    async def __call__(self, http_request):
        self.requests.append(http_request)
        operation = Op(http_request.url.path.removeprefix("/"))
        decoded = decode_request(operation, http_request.headers.raw,
            http_request.content, expected_resource_id=self.profile.resource_id)
        if operation is Op.RESOURCE:
            return response(ResourceResponse(self.profile.resource_id))
        if operation is Op.OPEN_OWNER:
            return response(self.opened_owner(decoded.payload.requested_surface, decoded.payload.result_session))
        if operation is Op.INVOKE:
            request = decoded.payload
            self.invokes.append(request)
            # Network entry occurs only after exact durable intent publication.
            owners = list(self.directory.glob("*.owner.json"))
            intents = [json.loads(path.read_bytes()) for path in self.directory.glob("*.intent.json")]
            assert owners and any(value["sequence"] == request.sequence
                and value["request_digest"] == request.request_digest for value in intents)
            if self.invoke_reply is not None:
                return await self.invoke_reply(request)
            return response(result(request.contract, sequence=request.sequence,
                invocation_id="server-" + str(request.sequence), request_digest=request.request_digest))
        if operation is Op.STATUS:
            self.statuses.append(decoded)
            if self.status_reply is not None:
                return await self.status_reply(decoded.payload)
            return response(OperationStateResponse("unknown", decoded.payload.sequence, None))
        if operation is Op.CATALOGUE:
            return response(result(CATALOGUE, result_session=self.catalogue_holder))
        if self.close_reply is not None:
            return await self.close_reply(decoded)
        return response(CloseResponse(decoded.authority.owner_id, self.close_states.pop(0)))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    private_files.create_dir(directory)
    records = RecoveryRecords(directory)
    profile = ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    peer = ScriptedPeer(profile, directory)
    real_client = httpx2.AsyncClient
    monkeypatch.setattr(_transport, "AsyncClient", lambda **_kwargs:
        real_client(transport=httpx2.MockTransport(peer), trust_env=False))
    def client(surface=EntrySurface.CLI, credential=None):
        return RemoteClient(profile, credential or RemoteCredential.generate(profile.resource_id, surface), records)
    return directory, records, profile, peer, client


def test_open_and_intent_are_durable_before_business_without_persisting_live_secrets(setup):
    directory, records, profile, peer, client = setup
    async def run():
        selected = client()
        try:
            owner = await selected.open()
            returned = await selected.invoke(BUSINESS, {"secret_argument": "never-store-business"})
            assert returned.command_id == BUSINESS.command_id
            assert selected.next_sequence == 2 and selected.unresolved_intent is None
            assert records.select_acceptance(selected.last_intent.record_id, owner=owner).invocation_id == "server-1"
            assert owner.result_session == HOLDER
            assert peer.invokes[0].transport.result_session == HOLDER
            assert records.select_owner(owner.record_id, resource_id=profile.resource_id,
                                        surface=EntrySurface.CLI) == owner
            all_records = "\n".join(path.read_text() for path in directory.glob("*.json"))
            assert "never-store-business" not in all_records
            assert peer.opened[0].live_proof not in all_records
        finally:
            await selected.aclose()
    asyncio.run(run())
    assert [request.url.path for request in peer.requests] == ["/v1/resource", "/v1/owners", "/v1/invocations"]


@pytest.mark.parametrize("case", ["missing-issued", "supplied-omitted", "supplied-contradictory"])
def test_cli_open_correlates_an_omitted_holder_only_with_its_explicit_selector(setup, case):
    _, _, _, peer, client = setup
    supplied = None if case == "missing-issued" else "b" * 64
    original = peer.opened_owner
    def selected(surface, existing=None):
        value = original(surface, existing)
        return replace(value, result_session="c" * 64 if case == "supplied-contradictory" else None)
    peer.opened_owner = selected
    async def run():
        selected = client()
        try:
            if case == "supplied-omitted":
                record = await selected.open(result_session=supplied)
                assert record.result_session == supplied
                await selected.invoke(BUSINESS, {})
                assert peer.invokes[0].transport.result_session == supplied
            else:
                with pytest.raises(ClientFailure) as failure:
                    await selected.open(result_session=supplied)
                assert failure.value.code == "protocol" and peer.invokes == []
        finally:
            await selected.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("point", ["owner", "intent"])
def test_failed_private_publication_never_enters_invoke_and_keeps_explicit_close_available(setup, monkeypatch, point):
    _, records, _, peer, client = setup
    method = "remember_owner" if point == "owner" else "remember_intent"
    def fail(*_args, **_kwargs):
        raise RecoveryRecordError("unavailable")
    monkeypatch.setattr(records, method, fail)
    async def run():
        selected = client()
        try:
            with pytest.raises(ClientFailure, match="publication"):
                if point == "owner":
                    await selected.open()
                else:
                    await selected.open()
                    await selected.invoke(BUSINESS, {})
            assert peer.invokes == []
            assert (await selected.close_owner()).state == "closed"
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_lost_invoke_unknown_status_never_advances_or_replays_and_close_drains_explicitly(setup):
    _, _, _, peer, client = setup
    async def lost(_request):
        raise httpx2.ReadError("lost after acceptance may have happened")
    peer.invoke_reply = lost
    peer.close_states = ["draining", "closed"]
    async def run():
        selected = client()
        try:
            await selected.open()
            with pytest.raises(_transport.ConnectionFailure):
                await selected.invoke(BUSINESS, {})
            original = selected.unresolved_intent
            assert original is not None
            observed = await selected.status(STATUS)
            assert observed.state == "unknown" and observed.request_digest is None
            assert selected.next_sequence == 1 and selected.unresolved_intent == original
            with pytest.raises(ClientFailure) as failure:
                await selected.invoke(BUSINESS, {"different": True})
            assert failure.value.code == "acceptance_unresolved"
            assert len(peer.invokes) == 1
            assert (await selected.close_owner()).state == "draining"
            assert selected.unresolved_intent == original
            with pytest.raises(ClientFailure):
                await selected.invoke(BUSINESS, {})
            assert (await selected.close_owner()).state == "closed"
            with pytest.raises(ClientFailure):
                await selected.open()
            assert selected.unresolved_intent == original
            fresh = client()
            try:
                await fresh.open()
                assert fresh.next_sequence == 1
                assert fresh.owner_record.owner_id != selected.owner_record.owner_id
            finally:
                await fresh.aclose()
        finally:
            await selected.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("state", ["pending", "unknown"])
def test_correlated_acceptance_advances_even_without_an_original_outcome(setup, state):
    _, _, _, peer, client = setup
    async def accepted(request):
        return response(OperationStateResponse(state, request.sequence, "original-id", request.request_digest))
    peer.invoke_reply = accepted
    async def run():
        selected = client()
        try:
            await selected.open()
            assert (await selected.invoke(BUSINESS, {})).state == state
            assert selected.next_sequence == 2 and selected.unresolved_intent is None
        finally:
            await selected.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("change", ["sequence", "digest", "command", "version", "envelope"])
def test_mismatched_typed_response_preserves_unresolved_original(setup, change):
    _, _, _, peer, client = setup
    async def wrong(request):
        value = result(request.contract, sequence=request.sequence,
            invocation_id="server-id", request_digest=request.request_digest)
        if change == "sequence":
            value = replace(value, sequence=2)
        elif change == "digest":
            value = replace(value, request_digest="sha256:" + "2" * 64)
        elif change == "command":
            value = replace(value, command_id="other.write")
        elif change == "version":
            value = replace(value, command_version=2)
        else:
            value = replace(value, envelope_json=json.dumps({**value.envelope, "command": "other.write"}))
        return response(value)
    peer.invoke_reply = wrong
    async def run():
        selected = client()
        try:
            await selected.open()
            with pytest.raises(ClientFailure) as failure:
                await selected.invoke(BUSINESS, {})
            assert failure.value.code == "protocol"
            assert selected.next_sequence == 1 and selected.unresolved_intent is not None
            assert len(peer.invokes) == 1
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_first_contract_refusal_permits_only_explicit_corrected_intent_and_old_correlation_refuses(setup):
    _, _, _, peer, client = setup
    async def mismatch(request):
        return httpx2.Response(409, headers={"content-type": "application/json"},
            stream=ControlledBody(encode_refusal(Refusal(RefusalCode.CONTRACT_MISMATCH,
                replace(request.contract, command_version=2)))))
    peer.invoke_reply = mismatch
    async def run():
        selected = client()
        try:
            await selected.open()
            with pytest.raises(_transport.ConnectionFailure):
                await selected.invoke(BUSINESS, {"revision": 1})
            original = selected.last_intent
            assert selected.next_sequence == 1 and selected.unresolved_intent is None
            peer.invoke_reply = None
            await selected.invoke(replace(BUSINESS, command_version=2), {"revision": 2})
            corrected = selected.last_intent
            assert original.record_id != corrected.record_id
            assert original.request_digest != corrected.request_digest
            assert [request.sequence for request in peer.invokes] == [1, 1]
            async def corrected_mapping(_request):
                return response(OperationStateResponse("unknown", 1, "server-1", corrected.request_digest))
            peer.status_reply = corrected_mapping
            with pytest.raises(ClientFailure):
                await selected.status(STATUS, intent=original)
            assert selected.next_sequence == 2
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_cancellation_retains_real_operation_while_independent_status_can_resolve_acceptance(setup):
    _, _, _, peer, client = setup
    async def run():
        entered, finish = asyncio.Event(), asyncio.Event()
        async def held(request):
            entered.set()
            await finish.wait()
            return response(result(request.contract, sequence=1,
                invocation_id="held-original", request_digest=request.request_digest))
        async def pending(_request):
            original = peer.invokes[0]
            return response(OperationStateResponse("pending", 1, "held-original", original.request_digest))
        peer.invoke_reply, peer.status_reply = held, pending
        selected = client()
        await selected.open()
        foreground = asyncio.create_task(selected.invoke(BUSINESS, {}))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            foreground.cancel()
            with pytest.raises(asyncio.CancelledError):
                await foreground
            assert (await selected.status(STATUS)).state == "pending"
            assert selected.next_sequence == 2 and selected.unresolved_intent is None
            with pytest.raises(ClientFailure) as failure:
                await selected.invoke(BUSINESS, {"second": True})
            assert failure.value.code == "busy"
            assert len(peer.invokes) == 1
        finally:
            finish.set()
            await selected.aclose()
        assert selected.next_sequence == 2
    asyncio.run(run())


def test_fresh_client_uses_current_owner_and_explicit_old_recovery_with_reissued_key(setup):
    _, _, profile, peer, client = setup
    async def run():
        original = client()
        await original.open()
        await original.invoke(BUSINESS, {})
        old_owner, old_intent = original.owner_record, original.last_intent
        await original.close_owner()
        await original.aclose()
        current_key = RemoteCredential.generate(profile.resource_id, EntrySurface.CLI)
        current = client(credential=current_key)
        try:
            await current.open()
            assert current.owner_record.original_credential_id != old_owner.original_credential_id
            await current.status(STATUS, owner_record=old_owner, intent=old_intent)
            observed = peer.statuses[-1]
            assert observed.authority.owner_id == current.owner_record.owner_id
            assert observed.payload.recovery_owner_id == old_owner.owner_id
            assert observed.authority.recovery_proof == old_owner.recovery_proof
            assert observed.authority.bearer == current_key.bearer
            assert current.next_sequence == 1
        finally:
            await current.aclose()
    asyncio.run(run())


def test_mcp_once_issued_holder_is_returned_without_ambient_selection_or_bootstrap(setup):
    _, _, _, peer, client = setup
    peer.catalogue_holder = HOLDER
    async def issue(request):
        return response(result(request.contract, sequence=request.sequence,
            invocation_id="mcp-" + str(request.sequence), request_digest=request.request_digest,
            result_session=HOLDER if len(peer.invokes) == 1 else None))
    peer.invoke_reply = issue
    async def run():
        selected = client(EntrySurface.MCP)
        try:
            await selected.open()
            assert selected.owner_record.result_session is None
            assert (await selected.catalogue(CATALOGUE)).result_session == HOLDER
            assert (await selected.invoke(BUSINESS, {})).result_session == HOLDER
            await selected.invoke(BUSINESS, {})
            await selected.invoke(BUSINESS, {}, transport=InvocationTransport(HOLDER))
            assert [request.transport.result_session for request in peer.invokes] == [None, None, HOLDER]
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_navigation_success_keeps_the_original_source_error_for_adapter_provenance_checks(setup):
    _, _, _, peer, client = setup
    navigation = CommandContract("result.read", 3, DIGEST, DIGEST)
    source = {"schema": "brain.command-result/1", "command": "test.write", "command_version": 1,
        "status": "error", "warnings": [], "result": None,
        "error": {"code": "conflict", "message": "original failed"}}
    async def read(request):
        return response(result(request.contract, sequence=request.sequence, invocation_id="read-id",
            request_digest=request.request_digest, envelope=source))
    peer.invoke_reply = read
    async def run():
        selected = client()
        try:
            await selected.open()
            returned = await selected.invoke(navigation, {"invocation_id": "original-id"})
            assert returned.command_id == "result.read" and returned.exit_code == 0 and not returned.is_error
            assert returned.envelope == source
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_later_status_refusal_never_clears_earlier_uncertainty(setup):
    _, _, _, peer, client = setup
    async def lost(_request):
        raise httpx2.ReadError("response lost")
    async def denied(_request):
        return httpx2.Response(403, headers={"content-type": "application/json"},
            stream=ControlledBody(encode_refusal(Refusal(RefusalCode.PERMISSION))))
    peer.invoke_reply, peer.status_reply = lost, denied
    async def run():
        selected = client()
        try:
            await selected.open()
            with pytest.raises(_transport.ConnectionFailure):
                await selected.invoke(BUSINESS, {})
            original = selected.unresolved_intent
            with pytest.raises(_transport.ConnectionFailure):
                await selected.status(STATUS)
            assert selected.unresolved_intent == original and selected.next_sequence == 1
            with pytest.raises(ClientFailure):
                await selected.invoke(BUSINESS, {})
            assert len(peer.invokes) == 1
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_conflicting_second_server_mapping_cannot_replace_durable_original(setup):
    _, records, _, peer, client = setup
    async def run():
        selected = client()
        try:
            await selected.open()
            await selected.invoke(BUSINESS, {})
            original = selected.last_intent
            async def contradictory(_request):
                return response(OperationStateResponse("unknown", 1, "different-server-id", original.request_digest))
            peer.status_reply = contradictory
            with pytest.raises(ClientFailure):
                await selected.status(STATUS, intent=original)
            assert records.select_acceptance(original.record_id, owner=selected.owner_record).invocation_id == "server-1"
            assert selected.next_sequence == 2
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_post_publication_acceptance_failure_recovers_the_locator_without_resending(setup, monkeypatch):
    _, records, _, peer, client = setup
    publish = records.remember_acceptance
    def publish_then_fail(*args, **kwargs):
        publish(*args, **kwargs)
        raise RecoveryRecordError("unavailable")
    monkeypatch.setattr(records, "remember_acceptance", publish_then_fail)
    async def run():
        selected = client()
        try:
            await selected.open()
            with pytest.raises(ClientFailure) as failure:
                await selected.invoke(BUSINESS, {})
            assert failure.value.code == "persistence" and selected.next_sequence == 1
            pending = selected.unresolved_intent
            monkeypatch.setattr(records, "remember_acceptance", publish)
            async def accepted(_request):
                return response(OperationStateResponse("unknown", 1, "server-1", pending.request_digest))
            peer.status_reply = accepted
            await selected.status(STATUS)
            assert selected.next_sequence == 2 and selected.unresolved_intent is None
            assert len(peer.invokes) == 1
        finally:
            await selected.aclose()
    asyncio.run(run())


def test_cancelled_status_publication_is_joined_before_disposal(setup, monkeypatch):
    directory, records, _, peer, client = setup
    entered, release = Event(), Event()
    publish = records.remember_acceptance
    def held(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return publish(*args, **kwargs)
    async def lost(_request):
        raise httpx2.ReadError("controlled lost response")
    peer.invoke_reply = lost
    async def run():
        selected = client()
        closing = None
        await selected.open()
        try:
            with pytest.raises(_transport.ConnectionFailure):
                await selected.invoke(BUSINESS, {})
            intent = selected.unresolved_intent
            async def accepted(_request):
                return response(OperationStateResponse("unknown", 1, "server-held", intent.request_digest))
            peer.status_reply = accepted
            monkeypatch.setattr(records, "remember_acceptance", held)
            foreground = asyncio.create_task(selected.status(STATUS))
            assert await asyncio.to_thread(entered.wait, 2)
            foreground.cancel()
            with pytest.raises(asyncio.CancelledError):
                await foreground
            closing = asyncio.create_task(selected.aclose())
            await asyncio.sleep(0)
            assert not closing.done() and not selected._endpoint._closed
            assert not list(directory.glob("*.accepted.json"))
            with pytest.raises(ClientFailure) as refused:
                await selected.status(STATUS)
            assert refused.value.code == "closed"
            release.set()
            await asyncio.wait_for(closing, 2)
            assert selected.next_sequence == 2 and selected.unresolved_intent is None
            assert records.select_acceptance(intent.record_id, owner=selected.owner_record).invocation_id == "server-held"
            state = (selected.next_sequence, selected._phase,
                [path.read_bytes() for path in directory.glob("*.accepted.json")])
            await asyncio.sleep(0)
            assert state == (selected.next_sequence, selected._phase,
                [path.read_bytes() for path in directory.glob("*.accepted.json")])
        finally:
            release.set()
            if closing is not None:
                await closing
            await selected.aclose()
    asyncio.run(run())


def test_cancelled_close_remains_owned_and_is_joined_before_disposal(setup):
    _, _, _, peer, client = setup
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def held(decoded):
            entered.set()
            await release.wait()
            return response(CloseResponse(decoded.authority.owner_id, "closed"))
        peer.close_reply = held
        selected = client()
        await selected.open()
        closing = None
        foreground = asyncio.create_task(selected.close_owner())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            foreground.cancel()
            with pytest.raises(asyncio.CancelledError):
                await foreground
            closing = asyncio.create_task(selected.aclose())
            await asyncio.sleep(0)
            assert not closing.done() and not selected._endpoint._closed
            release.set()
            await asyncio.wait_for(closing, 2)
            assert selected._phase == "disposed" and selected._owner is None
            await asyncio.sleep(0)
            assert selected._phase == "disposed" and not selected._control_tasks
        finally:
            release.set()
            if closing is not None:
                await closing
            await selected.aclose()
    asyncio.run(run())


def test_cancelled_control_callers_keep_two_slots_and_a_third_fails_without_queueing(setup):
    _, _, _, peer, client = setup
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def lost(_request):
            raise httpx2.ReadError("controlled lost response")
        peer.invoke_reply = lost
        selected = client()
        await selected.open()
        callers = []
        try:
            with pytest.raises(_transport.ConnectionFailure):
                await selected.invoke(BUSINESS, {})
            intent = selected.unresolved_intent
            async def held(_request):
                if len(peer.statuses) == 2:
                    entered.set()
                await release.wait()
                return response(OperationStateResponse("unknown", 1, "server-held", intent.request_digest))
            peer.status_reply = held
            callers = [asyncio.create_task(selected.status(STATUS)) for _ in range(2)]
            await asyncio.wait_for(entered.wait(), 2)
            for caller in callers:
                caller.cancel()
            await asyncio.gather(*callers, return_exceptions=True)
            with pytest.raises(ClientFailure) as full:
                await selected.status(STATUS)
            assert full.value.code == "control_busy" and len(peer.statuses) == 2
            assert len(selected._control_tasks) == 2
        finally:
            release.set()
            await asyncio.gather(*callers, return_exceptions=True)
            await selected.aclose()
        assert selected.next_sequence == 2 and not selected._control_tasks
    asyncio.run(run())


def test_close_during_open_publication_never_reopens_the_client(setup, monkeypatch):
    _, records, _, peer, client = setup
    published, release = Event(), Event()
    publish = records.remember_owner
    def hold(*args, **kwargs):
        record = publish(*args, **kwargs)
        published.set()
        if not release.wait(timeout=3):
            raise RuntimeError("publication coordination timed out")
        return record
    monkeypatch.setattr(records, "remember_owner", hold)
    async def run():
        selected = client()
        opening = asyncio.create_task(selected.open())
        try:
            assert await asyncio.to_thread(published.wait, 2)
            assert (await selected.close_owner()).state == "closed"
            release.set()
            with pytest.raises(ClientFailure):
                await opening
            with pytest.raises(ClientFailure):
                await selected.invoke(BUSINESS, {})
            assert peer.invokes == []
        finally:
            release.set()
            await selected.aclose()
    asyncio.run(run())


def test_caller_mutation_during_intent_publication_cannot_change_sent_arguments(setup, monkeypatch):
    _, records, _, peer, client = setup
    preparing, release = Event(), Event()
    publish = records.remember_intent
    def hold(*args, **kwargs):
        preparing.set()
        if not release.wait(timeout=3):
            raise RuntimeError("intent coordination timed out")
        return publish(*args, **kwargs)
    monkeypatch.setattr(records, "remember_intent", hold)
    async def run():
        selected = client()
        await selected.open()
        supplied = {"nested": {"value": "captured"}}
        invocation = asyncio.create_task(selected.invoke(BUSINESS, supplied))
        try:
            assert await asyncio.to_thread(preparing.wait, 2)
            supplied["nested"]["value"] = "later mutation"
            release.set()
            await invocation
            assert peer.invokes[0].arguments == {"nested": {"value": "captured"}}
        finally:
            release.set()
            await selected.aclose()
    asyncio.run(run())


class TypedTLSBrain(TLSBrainPeer):
    """Actual TLS/HTTP with a fixed wire peer, not an application-service proof."""
    def _handler(self):
        peer = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_GET(self):
                self.reply(ResourceResponse(peer.resource_id))
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                operation = Op(self.path.removeprefix("/"))
                headers = [(name.lower().encode(), value.encode()) for name, value in self.headers.items()]
                decoded = decode_request(operation, headers, raw, expected_resource_id=peer.resource_id)
                if operation is Op.OPEN_OWNER:
                    peer.opened = OpenResponse("tls-owner", "cli-job", "tls-generation",
                        generate_secret(), generate_secret(), "available", HOLDER)
                    self.reply(peer.opened)
                else:
                    request = decoded.payload
                    self.reply(result(request.contract, sequence=request.sequence,
                        invocation_id="tls-invocation", request_digest=request.request_digest))
            def reply(self, value):
                raw = encode_response(value)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        return Handler


def test_real_tls_common_client_and_private_records_roundtrip(tmp_path):
    authority = TestAuthority.create()
    directory = tmp_path / "private"
    private_files.create_dir(directory)
    records = RecoveryRecords(directory)
    with TypedTLSBrain(authority.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(authority))
        credential = RemoteCredential.generate(profile.resource_id, EntrySurface.CLI)
        async def run():
            selected = RemoteClient(profile, credential, records)
            try:
                owner = await selected.open()
                value = await selected.invoke(BUSINESS, {})
                assert value.invocation_id == "tls-invocation" and selected.next_sequence == 2
                assert records.select_acceptance(selected.last_intent.record_id, owner=owner).invocation_id == value.invocation_id
            finally:
                await selected.aclose()
        asyncio.run(run())
        assert peer.handler_errors == []
