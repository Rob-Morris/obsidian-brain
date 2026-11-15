"""Shared client recovery against the real canonical service over native TLS."""

import asyncio

import pytest
import uvicorn

from brain_connection import ConnectionProfile, RemoteClient, ConnectionFailure, EntrySurface
from brain_connection._protocol import ResultResponse
from brain_connection._recovery_records import RecoveryRecords
from _bootstrap import private_files
from _command_interface.remote_contracts import command_contract
from _command_interface.remote_http import RemoteHTTPApplication
from connection_test_support import TestAuthority, http_native_tls
from remote_test_support import hosted, service_host


@pytest.mark.parametrize("discard_business_response", [False, True])
def test_real_client_durable_acceptance_receipt_and_output_recovery(service_host, tmp_path, monkeypatch, discard_business_response):
    fixture = service_host
    authority = TestAuthority.create()
    receiver = None
    invocations = []
    servers = []
    native_server = uvicorn.Server
    def server(config):
        selected = native_server(config)
        servers.append(selected)
        return selected
    monkeypatch.setattr(uvicorn, "Server", server)

    async def app(scope, receive, send):
        business = scope["raw_path"] == b"/brain/v1/invocations"
        if business:
            invocations.append(scope)
        async def selected_send(event):
            if business and len(invocations) == 1 and discard_business_response and event["type"] == "http.response.body":
                raise OSError("controlled response-body connection loss")
            await send(event)
        await receiver(scope, receive, selected_send)

    def app_for_port(port):
        nonlocal receiver
        profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https")
        receiver = RemoteHTTPApplication(fixture.service, profile=profile)
        return app

    directory = tmp_path / "client-records"
    private_files.create_dir(directory)
    records = RecoveryRecords(directory)
    credential = fixture.hosted.issue_cli()
    contract = lambda name: command_contract(fixture.service._entries[name])

    async def run():
        async with http_native_tls(tmp_path, app, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain",
                "generated-ca", certificate=authority.pem, ca_fingerprint=authority.fingerprint)
            client = RemoteClient(profile, credential, records)
            try:
                opened = await client.open()
                assert records.select_owner(opened.record_id, resource_id=profile.resource_id,
                    surface=EntrySurface.CLI) == opened
                connections = tuple(servers[0].server_state.connections)
                assert connections
                for connection in connections:
                    connection.timeout_keep_alive_handler()
                assert all(connection.transport.is_closing() for connection in connections)
                prepared = fixture.invocation()
                if discard_business_response:
                    with pytest.raises(ConnectionFailure) as lost:
                        await client.invoke(prepared.contract, prepared.arguments)
                    assert lost.value.outcome_unknown
                    assert client.unresolved_intent == client.last_intent and client.next_sequence == 1
                else:
                    result = await client.invoke(prepared.contract, prepared.arguments)
                    assert isinstance(result, ResultResponse) and not result.is_error
                    assert client.unresolved_intent is None and client.next_sequence == 2
                original = client.last_intent
                status = await client.status(contract("invocation.read"), intent=original)
                assert status.command_id == "invocation.read" and not status.is_error
                assert status.envelope["result"]["outcome"]["receipt"]["state"] == "committed"
                assert client.next_sequence == 2 and client.unresolved_intent is None
                accepted = records.select_acceptance(original.record_id, owner=opened)
                assert accepted.invocation_id == status.invocation_id
                assert accepted.request_digest == original.request_digest
                assert len(invocations) == 1 and fixture.note.read_text().count("exactly-once") == 1
                recovered = await client.invoke(contract("result.read"), {"invocation_id": accepted.invocation_id})
                assert not recovered.is_error and recovered.envelope["command"] == "document.write-body"
                assert recovered.envelope["delivery"]["result_id"]
                assert fixture.note.read_text().count("exactly-once") == 1
                assert (await client.close_owner()).state == "closed"
                fixture.hosted.registry.revoke(credential.credential_id)
                fresh = RemoteClient(profile, fixture.hosted.issue_cli(), records)
                try:
                    next_owner = await fresh.open(result_session=opened.result_session)
                    assert next_owner.owner_id != opened.owner_id
                    assert next_owner.result_session == opened.result_session
                    assert next_owner.original_credential_id != opened.original_credential_id
                    old = await fresh.status(contract("invocation.read"), intent=original, owner_record=opened)
                    assert old.invocation_id == accepted.invocation_id and not old.is_error
                    assert fresh.next_sequence == 1
                    assert (await fresh.close_owner()).state == "closed"
                finally:
                    await fresh.aclose()
            finally:
                await client.aclose()
    asyncio.run(run())
