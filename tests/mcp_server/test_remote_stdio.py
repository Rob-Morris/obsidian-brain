"""controlled forwarding and real stdio/native-TLS canonical-service checks."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import httpx2
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server import MCPServer

from _application.projection import project_identity
from _application.registry import current_application_catalogue, current_request_resolver
from _bootstrap import private_files
from _bootstrap.result_metadata import retained_invocation_digest
from _command_interface.remote_contracts import command_contract
from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential, RemoteClient, write_credential
from brain_connection import _transport
from brain_connection._protocol import (
    ConnectionOperation as Op, OpenResponse, ResourceResponse, ResultResponse,
    OperationStateResponse, CloseResponse, Refusal, RefusalCode,
    decode_request, encode_response, encode_refusal,
)
from brain_connection._recovery_records import RecoveryRecords
from brain_connection._secrets import generate_secret
from brain_mcp._command_adapter import register_application_tools
from brain_mcp.remote_stdio import create_remote_mcp, serve_selected_remote_stdio
from brain_mcp._result_content import tool_result_fits
from connection_test_support import ControlledBody, TestAuthority, http_native_tls
from remote_test_support import hosted, service_host


HOLDER = "a" * 64
CATALOGUE = current_application_catalogue()
ENTRIES = {entry.command_id: entry for entry in CATALOGUE.entries}
REPO = Path(__file__).resolve().parents[2]
CHILD = REPO / "tests/fixtures/remote_stdio_server.py"


def result(request, *, envelope=None, result_session=None):
    envelope = envelope or {"schema": "brain.command-result/1", "command": request.contract.command_id,
        "command_version": request.contract.command_version, "status": "ok", "warnings": [],
        "result": {"path": "README.md", "content": "read once", "revision": "sha256:" + "1" * 64}}
    return ResultResponse(request.contract.command_id, request.contract.command_version,
        json.dumps(envelope), False, 0, request.contract.command_id + ": ok",
        sequence=request.sequence, invocation_id="server-" + str(request.sequence),
        request_digest=request.request_digest, result_session=result_session)


def reply(value):
    return httpx2.Response(200, headers={"content-type": "application/json"},
        stream=ControlledBody(encode_response(value)))


class Peer:
    def __init__(self, profile):
        self.profile = profile
        self.requests, self.invocations, self.statuses = [], [], []
        self.opened, self.closed = [], []
        self.invoke_reply = self.status_reply = None

    async def __call__(self, request):
        operation = Op(request.url.path.removeprefix("/"))
        decoded = decode_request(operation, request.headers.raw, request.content,
            expected_resource_id=self.profile.resource_id)
        self.requests.append(decoded)
        if operation is Op.RESOURCE:
            return reply(ResourceResponse(self.profile.resource_id))
        if operation is Op.OPEN_OWNER:
            assert decoded.payload.requested_surface is EntrySurface.MCP
            selected = OpenResponse("mcp-" + uuid4().hex, "mcp-instance", "generation",
                generate_secret(), generate_secret())
            self.opened.append(selected)
            return reply(selected)
        if operation is Op.CLOSE_OWNER:
            self.closed.append(decoded.authority.owner_id)
            return reply(CloseResponse(decoded.authority.owner_id, "closed"))
        if operation is Op.STATUS:
            self.statuses.append(decoded)
            if self.status_reply is not None:
                return await self.status_reply(decoded.payload)
            return reply(OperationStateResponse("unknown", decoded.payload.sequence, None))
        assert operation is Op.INVOKE, "tool forwarding must not require CATALOGUE/discovery"
        selected = decoded.payload
        assert selected.contract == command_contract(ENTRIES[selected.contract.command_id])
        self.invocations.append(selected)
        if self.invoke_reply is not None:
            return await self.invoke_reply(selected)
        return reply(result(selected))


@pytest.fixture
def selected(tmp_path, monkeypatch):
    profile = ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    credential = RemoteCredential.generate(profile.resource_id, EntrySurface.MCP)
    directory = tmp_path / "records"
    private_files.create_dir(directory)
    records = RecoveryRecords(directory)
    peer = Peer(profile)
    client = httpx2.AsyncClient
    monkeypatch.setattr(_transport, "AsyncClient", lambda **_options:
        client(transport=httpx2.MockTransport(peer), trust_env=False))
    remote = RemoteClient(profile, credential, records)
    server = create_remote_mcp(remote)
    return server, remote, peer, records, profile, credential


def test_upstream_uses_exact_local_granular_declarations_and_no_new_control_tools(selected):
    server, client, peer, *_ = selected
    local = MCPServer("local-declarations")
    def prohibited(**_metadata):
        pytest.fail("static declaration composed a local InvocationContext")
    register_application_tools(local, catalogue=CATALOGUE, resolver=current_request_resolver(),
        context_factory=prohibited, invocation_guard=lambda: None)
    async def run():
        try:
            upstream = [tool.model_dump(by_alias=True, exclude_none=True) for tool in await server.list_tools()]
            baseline = [tool.model_dump(by_alias=True, exclude_none=True) for tool in await local.list_tools()]
            assert upstream == baseline
            assert not {"brain_invoke", "brain_remote_status", "brain_proxy_status"} & {tool["name"] for tool in upstream}
            assert peer.requests == []
        finally:
            await client.aclose()
    asyncio.run(run())


def test_one_fresh_mcp_owner_and_known_command_without_discovery_or_local_context(selected):
    server, client, peer, _, _, credential = selected
    async def run():
        async with server.settings.lifespan(server) as life:
            first = await server.call_tool("vault_read-file", {"path": "README.md"})
            second = await server.call_tool("vault_read-config", {})
            assert not first.is_error and not second.is_error
            assert first.structured_content["command"] == "vault.read-file"
            assert client.next_sequence == 3
            assert life.close_state == "unconfirmed"
        assert life.close_state == "closed"
    asyncio.run(run())
    assert len(peer.opened) == 1 and peer.closed == [peer.opened[0].owner_id]
    assert [value.contract.command_id for value in peer.invocations] == ["vault.read-file", "vault.read-config"]
    assert all(request.authority is None or request.authority.credential_surface is EntrySurface.MCP for request in peer.requests)


@pytest.mark.parametrize("tool,arguments", [
    ("session_start", {"brain_operation": "forbidden"}),
    ("vault_read-file", {"path": "README.md", "brain_operation": "\ud800"}),
    ("result_read", {"result_id": "known"}),
    ("vault_read-file", {"path": "README.md", "brain_session": "new"}),
    ("vault_read-file", {"path": "README.md", "unknown": "field"}),
])
def test_shared_reserved_and_request_validation_never_sends_invalid_input(selected, tool, arguments):
    server, _, peer, *_ = selected
    async def run():
        async with server.settings.lifespan(server):
            result = await server.call_tool(tool, arguments)
            assert result.is_error and result.structured_content is None
    asyncio.run(run())
    assert peer.invocations == []


def test_outer_cancellation_retains_actual_forwarder_and_global_serial_slot(selected):
    server, client, peer, *_ = selected
    async def run():
        entered, release, next_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def held(request):
            if len(peer.invocations) == 1:
                entered.set()
                await release.wait()
            return reply(result(request))
        peer.invoke_reply = held
        async with server.settings.lifespan(server):
            first = asyncio.create_task(server.call_tool("vault_read-file", {"path": "README.md"}))
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            async def next_call():
                next_started.set()
                return await server.call_tool("vault_read-config", {})
            second = asyncio.create_task(next_call())
            try:
                await asyncio.wait_for(next_started.wait(), 2)
                assert not second.done() and len(peer.invocations) == 1
            finally:
                release.set()
            observed = await asyncio.wait_for(second, 3)
            assert not observed.is_error and client.next_sequence == 3
    asyncio.run(run())
    assert [request.sequence for request in peer.invocations] == [1, 2]



def test_direct_lifespan_cancellation_joins_open_before_close_and_private_publication(selected, monkeypatch):
    server, client, peer, records, profile, *_ = selected
    async def run():
        opened, release, close_attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_request, original_close = client._endpoint.request, client.close_owner
        async def blocked_open(operation, *args, **kwargs):
            response = await original_request(operation, *args, **kwargs)
            if operation is Op.OPEN_OWNER:
                opened.set()
                await release.wait()
            return response
        async def close():
            close_attempted.set()
            return await original_close()
        monkeypatch.setattr(client._endpoint, "request", blocked_open)
        monkeypatch.setattr(client, "close_owner", close)
        async def use_lifespan():
            async with server.settings.lifespan(server):
                pytest.fail("cancelled startup must not admit tool calls")
        lifetime = asyncio.create_task(use_lifespan())
        try:
            await asyncio.wait_for(opened.wait(), 2)
            assert len(peer.opened) == 1 and client.owner_record is None
            for _ in range(3):
                lifetime.cancel()
                await asyncio.sleep(0)
                assert not close_attempted.is_set(), "CLOSE must wait for actual OPEN/publication"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(lifetime, 3)
            assert peer.closed == [peer.opened[0].owner_id]
            assert client.owner_record is not None
            assert records.select_owner(client.owner_record.record_id,
                resource_id=profile.resource_id, surface=EntrySurface.MCP) == client.owner_record
            assert client._endpoint._client.is_closed
        finally:
            release.set()
            await asyncio.gather(lifetime, return_exceptions=True)
            await client.aclose()
    asyncio.run(run())


def test_repeated_direct_shutdown_cancellation_joins_actual_forwarder_before_close(selected):
    server, client, peer, *_ = selected
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(request):
            entered.set()
            await release.wait()
            return reply(result(request))
        peer.invoke_reply = blocked
        context = server.settings.lifespan(server)
        life = await context.__aenter__()
        call = asyncio.create_task(server.call_tool("vault_read-file", {"path": "README.md"}))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            closing = asyncio.create_task(context.__aexit__(None, None, None))
            await asyncio.sleep(0)
            for _ in range(3):
                closing.cancel()
                await asyncio.sleep(0)
                assert not closing.done() and peer.closed == []
            release.set()
            observed = await asyncio.wait_for(call, 3)
            assert not observed.is_error
            await asyncio.wait_for(closing, 3)
            assert life.close_state == "closed" and peer.closed == [peer.opened[0].owner_id]
            assert client._endpoint._client.is_closed
        finally:
            release.set()
            await asyncio.gather(call, *(() if closing is None else (closing,)), return_exceptions=True)
            await client.aclose()
    asyncio.run(run())


def test_repeated_direct_shutdown_cancellation_joins_actual_close_and_pool_disposal(selected, monkeypatch):
    server, client, peer, *_ = selected
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        original_request = client._endpoint.request
        async def blocked_close(operation, *args, **kwargs):
            response = await original_request(operation, *args, **kwargs)
            if operation is Op.CLOSE_OWNER:
                entered.set()
                await release.wait()
            return response
        monkeypatch.setattr(client._endpoint, "request", blocked_close)
        context = server.settings.lifespan(server)
        life = await context.__aenter__()
        closing = asyncio.create_task(context.__aexit__(None, None, None))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            for _ in range(3):
                closing.cancel()
                await asyncio.sleep(0)
                assert not closing.done() and not client._endpoint._client.is_closed
            release.set()
            await asyncio.wait_for(closing, 3)
            assert life.close_state == "closed" and peer.closed == [peer.opened[0].owner_id]
            assert client._endpoint._client.is_closed
        finally:
            release.set()
            await asyncio.gather(closing, return_exceptions=True)
            await client.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("mapped,state", [(False, "unknown"), (True, "unknown"), (True, "pending")])
def test_unknown_and_pending_remain_sdk_infrastructure_errors(selected, mapped, state):
    server, client, peer, *_ = selected
    async def uncertain(request):
        return reply(OperationStateResponse(state, request.sequence,
            "accepted-id" if mapped else None, request.request_digest if mapped else None))
    peer.invoke_reply = uncertain
    async def run():
        async with server.settings.lifespan(server):
            observed = await server.call_tool("vault_read-file", {"path": "README.md"})
            assert observed.is_error and observed.structured_content is None
            text = " ".join(block.text for block in observed.content)
            assert ("recorded as" in text) is mapped
            assert client.next_sequence == (2 if mapped else 1)
            assert (client.unresolved_intent is None) is mapped
    asyncio.run(run())
    assert len(peer.invocations) == 1


@pytest.mark.parametrize("status_permission", [True, False])
def test_lost_response_only_reconciles_current_status_and_does_not_send_new_or_original_call(selected, status_permission):
    server, client, peer, *_ = selected
    async def lost(_request):
        raise httpx2.ReadError("controlled lost response")
    async def status(request):
        if not status_permission:
            return httpx2.Response(403, headers={"content-type": "application/json"},
                stream=ControlledBody(encode_refusal(Refusal(RefusalCode.PERMISSION))))
        original = peer.invocations[0]
        return reply(OperationStateResponse("unknown", request.sequence, "original-id", original.request_digest))
    peer.invoke_reply, peer.status_reply = lost, status
    async def run():
        async with server.settings.lifespan(server):
            original = await server.call_tool("vault_read-file", {"path": "README.md"})
            assert original.is_error and original.structured_content is None
            requested = await server.call_tool("vault_read-config", {})
            assert requested.is_error and requested.structured_content is None
            assert "new call was not sent" in " ".join(block.text for block in requested.content)
            assert len(peer.invocations) == 1 and len(peer.statuses) == 1
            if status_permission:
                peer.invoke_reply = None
                next_explicit = await server.call_tool("vault_read-config", {})
                assert not next_explicit.is_error
                assert [request.contract.command_id for request in peer.invocations] == ["vault.read-file", "vault.read-config"]
            else:
                assert client.unresolved_intent is not None
    asyncio.run(run())


@pytest.mark.parametrize("valid_origin", [True, False])
def test_source_error_navigation_keeps_real_flags_and_requires_exact_origin(selected, valid_origin):
    server, _, peer, *_ = selected
    original_id = "original-error-id"
    source = {"schema": "brain.command-result/1", "command": "document.write-body", "command_version": 3,
        "status": "error", "warnings": [], "result": None,
        "error": {"code": "conflict", "message": "original failed"},
        "delivery": {"result_id": "source-result", "originating_invocation_digest":
            retained_invocation_digest(original_id if valid_origin else "other-id")}}
    async def navigation(request):
        return reply(result(request, envelope=source))
    peer.invoke_reply = navigation
    async def run():
        async with server.settings.lifespan(server):
            observed = await server.call_tool("result_read", {"invocation_id": original_id, "brain_session": HOLDER})
            if valid_origin:
                assert not observed.is_error and observed.structured_content == source
                assert observed.structured_content["status"] == "error"
            else:
                assert observed.is_error and observed.structured_content is None
    asyncio.run(run())


def test_direct_stdio_uses_canonical_final_budget_guard_and_preserves_once_issued_holder(selected):
    server, _, peer, *_ = selected
    async def oversized(request):
        base = result(request, result_session=HOLDER)
        return reply(replace(base, envelope_json=json.dumps({**base.envelope,
            "result": {"path": "README.md", "content": "x" * 20000, "revision": "sha256:" + "1" * 64}})))
    peer.invoke_reply = oversized
    async def run():
        async with server.settings.lifespan(server):
            observed = await server.call_tool("vault_read-file", {"path": "README.md"})
            assert not observed.is_error and observed.structured_content["status"] == "ok"
            assert observed.structured_content["result"] is None
            assert observed.structured_content["result_session"]["credential"] == HOLDER
            assert tool_result_fits(observed.model_dump(by_alias=True, mode="json", exclude_none=True))
    asyncio.run(run())


def test_cli_scoped_client_is_refused_before_upstream_open(selected):
    _, mcp_client, peer, records, profile, _ = selected
    cli = RemoteClient(profile, RemoteCredential.generate(profile.resource_id, EntrySurface.CLI), records)
    async def run():
        try:
            with pytest.raises(ValueError, match="MCP-scoped"):
                create_remote_mcp(cli)
            assert peer.requests == []
        finally:
            await cli.aclose()
            await mcp_client.aclose()
    asyncio.run(run())


def prepare_reference(tmp_path, monkeypatch, profile, credential):
    from _bootstrap.connection_reference import ConnectionReference
    config, state = tmp_path / "client-config", tmp_path / "client-state"
    config.mkdir()
    private_files.create_dir(state)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    reference = ConnectionReference.new()
    reference.profile_path.parent.mkdir(parents=True)
    private_files.create_secret(reference.profile_path, profile.to_json().encode())
    current = state
    for component in ("brain", "connections", reference.connection_id, "recovery"):
        current = current / component
        private_files.create_dir(current)
    write_credential(reference.private_directory / "mcp.credential.json", credential)
    return reference


@pytest.mark.parametrize("conflict", [False, True])
def test_real_stdio_tls_canonical_effect_source_recovery_and_fresh_process_owner(service_host, tmp_path, monkeypatch, conflict):
    fixture = service_host
    authority = TestAuthority.create()
    paths = []
    def app_for_port(port):
        from _command_interface.remote_http import RemoteHTTPApplication
        profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https")
        receiver = RemoteHTTPApplication(fixture.service, profile=profile)
        async def app(scope, receive, send):
            paths.append(scope["raw_path"])
            await receiver(scope, receive, send)
        return app
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain",
                "generated-ca", certificate=authority.pem, ca_fingerprint=authority.fingerprint)
            credential = fixture.hosted.credentials["one"]
            reference = prepare_reference(tmp_path, monkeypatch, profile, credential)
            home = tmp_path / "client-home"
            home.mkdir()
            environment = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(reference.configuration_root),
                "XDG_STATE_HOME": str(reference.private_state_root),
                "REMOTE_STDIO_TEST_CONNECTION_ID": reference.connection_id}
            params = StdioServerParameters(command=sys.executable, args=[str(CHILD)], env=environment, cwd=tmp_path)
            prepared = fixture.invocation(marker="mcp-exactly-once\n")
            arguments = prepared.arguments
            if conflict:
                arguments["expected_revision"] = "sha256:" + "0" * 64
            async with asyncio.timeout(45):
                async with stdio_client(params) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        listed = []
                        cursor = None
                        while True:
                            from mcp.types import PaginatedRequestParams
                            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                            listed.extend(page.tools)
                            cursor = page.next_cursor
                            if cursor is None:
                                break
                        assert {tool.name for tool in listed} == {
                            project_identity(entry.command_id).mcp_tool for entry in CATALOGUE.entries
                            if any(projection.value == "mcp" for projection in entry.eligible_projections)}
                        assert paths == [b"/brain/v1/resource", b"/brain/v1/owners"]
                        source = await session.call_tool("document_write-body", arguments)
                        assert source.is_error is conflict
                        frame = source.structured_content
                        holder = frame["result_session"]["credential"]
                        recovered = await session.call_tool("result_read", {
                            "result_id": frame["delivery"]["result_id"], "brain_session": holder})
                        assert not recovered.is_error
                        assert recovered.structured_content["command"] == "document.write-body"
                        assert recovered.structured_content["status"] == ("error" if conflict else "ok")
                        wire = json.dumps(recovered.model_dump(by_alias=True, mode="json", exclude_none=True))
                        assert credential.secret not in wire and credential.bearer not in wire
            assert fixture.note.read_text().count("mcp-exactly-once") == (0 if conflict else 1)
            first_records = list((reference.private_directory / "recovery").glob("*.owner.json"))
            assert len(first_records) == 1
            original = json.loads(first_records[0].read_bytes())
            assert not fixture.hosted.manager._owners
            async with asyncio.timeout(45):
                async with stdio_client(params) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        await session.list_tools()
            owners = [json.loads(path.read_bytes()) for path in (reference.private_directory / "recovery").glob("*.owner.json")]
            assert len(owners) == 2 and len({owner["owner_id"] for owner in owners}) == 2
            assert original in owners and all("live_proof" not in owner for owner in owners)
            assert not fixture.hosted.manager._owners
            assert paths.count(b"/brain/v1/invocations") == 2
    asyncio.run(run())



def test_pre_lifespan_failure_still_owns_pool_disposal_through_direct_cancellation(selected, tmp_path, monkeypatch):
    from brain_mcp import remote_stdio
    _, existing, _, _, profile, credential = selected
    reference = prepare_reference(tmp_path, monkeypatch, profile, credential)
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        allocated = []
        def failed_registration(client, **_startup):
            allocated.append(client)
            original = client.aclose
            async def dispose():
                entered.set()
                await release.wait()
                await original()
            monkeypatch.setattr(client, "aclose", dispose)
            raise ValueError("controlled registration failure")
        monkeypatch.setattr(remote_stdio, "create_remote_mcp", failed_registration)
        serving = asyncio.create_task(serve_selected_remote_stdio(reference,
            expected_profile_fingerprint=profile.fingerprint))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            for _ in range(3):
                serving.cancel()
                await asyncio.sleep(0)
                assert not serving.done() and not allocated[0]._endpoint._client.is_closed
            release.set()
            with pytest.raises(ValueError, match="controlled registration failure"):
                await asyncio.wait_for(serving, 3)
            assert allocated[0]._endpoint._client.is_closed
        finally:
            release.set()
            await asyncio.gather(serving, return_exceptions=True)
            await existing.aclose()
    asyncio.run(run())
