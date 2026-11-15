"""Bounded explicit batch owner cleanup over real policy/service and native TLS."""

import asyncio
import json
from math import ceil
from pathlib import Path
import sys
from uuid import uuid4

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

import _connection_lifecycle_worker as lifecycle
from _launcher.connection import ConnectionRemoveRequest
from _bootstrap import private_files
from _bootstrap.connection_reference import ConnectionReference
from brain_connection import ConnectionProfile, EntrySurface, write_credential
from brain_connection._protocol import (
    ConnectionOperation as Op, MAX_LIVE_OWNERS, ReclaimOwnerRequest, ReclaimOwnersRequest,
    OwnersReclaimResponse, CloseResponse, OwnerScope, WireError, RefusalCode,
    decode_request, decode_response, encode_object, encode_response,
)
from brain_connection._recovery_records import RecoveryRecords
from brain_connection._secrets import generate_secret
from _command_interface.remote_http import RemoteHTTPApplication
from connection_test_support import TestAuthority, http_native_tls
from remote_test_support import hosted, service_host, service_receive
import vault_registry


RESOURCE = str(uuid4())


def headers():
    return [(b"authorization", ("Bearer credential." + generate_secret()).encode()),
        (b"brain-resource-id", RESOURCE.encode()), (b"brain-credential-surface", b"cli"),
        (b"content-type", b"application/json")]


@pytest.mark.parametrize("payload", [
    {"owner_ids": []}, {"owner_ids": ["same", "same"]},
    {"owner_ids": ["owner-" + str(index) for index in range(MAX_LIVE_OWNERS + 1)]},
    {"owner_ids": "not-an-array"}, {"owner_ids": [[]]},
    {"owner_ids": ["one"], "owner_id": "one"},
    {"owner_ids": ["one"], "scope": "unsupported"},
    {"owner_ids": ["one"], "extra": True},
], ids=["empty", "duplicate", "oversize", "not-array", "invalid-selector", "ambiguous", "scope", "extra"])
def test_batch_reclaim_request_refuses_nonclosed_or_unbounded_input(payload):
    with pytest.raises(WireError):
        decode_request(Op.RECLAIM_OWNER, headers(), encode_object(payload), expected_resource_id=RESOURCE)


def test_batch_request_and_response_preserve_order_and_singular_contract():
    batch = ReclaimOwnersRequest(("second", "first"))
    decoded = decode_request(Op.RECLAIM_OWNER, headers(), encode_object(batch.to_wire()),
                             expected_resource_id=RESOURCE)
    assert decoded.payload == batch
    response = OwnersReclaimResponse(OwnerScope.OWN,
        (CloseResponse("second", "closed"), CloseResponse("first", "draining")))
    assert decode_response(Op.RECLAIM_OWNER, encode_response(response)) == response
    single = ReclaimOwnerRequest("single")
    assert decode_request(Op.RECLAIM_OWNER, headers(), encode_object(single.to_wire()),
                          expected_resource_id=RESOURCE).payload == single
    observed = CloseResponse("single", "closed")
    assert decode_response(Op.RECLAIM_OWNER, encode_response(observed)) == observed
    with pytest.raises(WireError):
        decode_response(Op.CLOSE_OWNER, encode_response(response))


@pytest.mark.parametrize("owners", [[],
    [{"kind": "owner-close", "owner_id": "same", "state": "closed"}] * 2,
    [{"kind": "owner-close", "owner_id": "owner-" + str(index), "state": "closed"}
     for index in range(MAX_LIVE_OWNERS + 1)],
    [{"kind": "owner-close", "owner_id": "one", "state": "running"}],
    [{"kind": "owner-close", "owner_id": "one", "state": "closed", "extra": True}],
], ids=["empty", "duplicate", "oversize", "state", "extra"])
def test_batch_reclaim_response_refuses_partial_or_nonclosed_schema(owners):
    with pytest.raises(WireError) as failure:
        decode_response(Op.RECLAIM_OWNER, encode_object({"kind": "owners-reclaim", "scope": "own", "owners": owners}))
    assert failure.value.code == "protocol"


def test_batch_service_reuses_one_control_and_rechecks_current_actor_between_selectors(service_host, monkeypatch):
    fixture = service_host
    cli = fixture.hosted.issue_cli()
    first, second = fixture.hosted.open(), fixture.hosted.open()
    native = fixture.hosted.manager.reclaim
    seen = []
    def reclaim(credential, *, owner_id, include_other_principals=False):
        with fixture.service._lock:
            assert fixture.service._used["control"] == 1
            assert fixture.service._used["normal"] == 0
            assert sum(fixture.service._principal_used.values()) == 1
        result = native(credential, owner_id=owner_id, include_other_principals=include_other_principals)
        seen.append(owner_id)
        if owner_id == first.owner_id:
            fixture.hosted.registry.revoke(cli.credential_id)
        return result
    monkeypatch.setattr(fixture.hosted.manager, "reclaim", reclaim)
    response = service_receive(fixture.service, fixture.request(Op.RECLAIM_OWNER,
        payload=ReclaimOwnersRequest((first.owner_id, second.owner_id)),
        surface=EntrySurface.CLI, bearer=cli.bearer))
    assert response.code is RefusalCode.AUTHENTICATION
    assert seen == [first.owner_id]
    assert not fixture.hosted.manager.is_accepting(first.owner_id)
    assert fixture.hosted.manager.is_accepting(second.owner_id)
    assert not fixture.service._calls and not fixture.service._principal_used


@pytest.mark.parametrize("scope", [OwnerScope.OWN, OwnerScope.ALL])
def test_batch_reclaim_does_not_borrow_foreign_or_admin_scope(service_host, scope):
    fixture = service_host
    cli = fixture.hosted.issue_cli()
    foreign = fixture.hosted.open("two")
    response = service_receive(fixture.service, fixture.request(Op.RECLAIM_OWNER,
        payload=ReclaimOwnersRequest((foreign.owner_id,), scope),
        surface=EntrySurface.CLI, bearer=cli.bearer))
    expected = RefusalCode.OWNER_UNAVAILABLE if scope is OwnerScope.OWN else RefusalCode.PERMISSION
    assert response.code is expected
    assert fixture.hosted.manager.is_accepting(foreign.owner_id)
    denied = service_receive(fixture.service, fixture.request(Op.RECLAIM_OWNER,
        payload=ReclaimOwnersRequest((foreign.owner_id,))))
    assert denied.code is RefusalCode.UNSUPPORTED_REMOTE
    assert fixture.hosted.manager.is_accepting(foreign.owner_id)


def install(reference_root, monkeypatch, profile, credential):
    home = reference_root / "client-home"
    home.mkdir()
    config, state = home / "config", home / "state"
    for root in (config, state):
        root.mkdir()
        private_files.create_dir(root / "brain")
        private_files.create_dir(root / "brain/connections")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    reference = ConnectionReference.new()
    private_files.create_secret(reference.profile_path, profile.to_json().encode())
    private_files.create_dir(reference.private_directory)
    private_files.create_dir(reference.recovery_directory)
    write_credential(reference.credential_path(EntrySurface.CLI), credential)
    vault_registry._register_connection_action(reference, "batch")
    return reference, RecoveryRecords(reference.recovery_directory)


def remember(records, profile, *, owner_id, credential_id, generation):
    return records.remember_owner(profile=profile, surface=EntrySurface.MCP,
        original_credential_id=credential_id, service_generation=generation,
        owner_id=owner_id, recovery_proof=generate_secret())


def test_native_tls_large_closed_history_has_bounded_control_round_trips(service_host, tmp_path, monkeypatch):
    fixture = service_host
    authority = TestAuthority.create()
    operations = []
    receiver = None
    async def app(scope, receive, send):
        operations.append(scope["raw_path"])
        await receiver(scope, receive, send)
    def application(port):
        nonlocal receiver
        receiver = RemoteHTTPApplication(fixture.service, profile=ConnectionProfile(
            fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        return app
    async def run():
        async with http_native_tls(tmp_path, app, authority=authority, app_factory=application) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain",
                "generated-ca", authority.pem, authority.fingerprint)
            cli = fixture.hosted.issue_cli()
            reference, records = install(tmp_path, monkeypatch, profile, cli)
            live = fixture.hosted.open()
            remember(records, profile, owner_id=live.owner_id,
                credential_id=fixture.hosted.credentials["one"].credential_id, generation=fixture.hosted.generation)
            count = MAX_LIVE_OWNERS * 2 + 1
            for index in range(count):
                remember(records, profile, owner_id="closed-history-" + str(index),
                    credential_id=fixture.hosted.credentials["one"].credential_id, generation=fixture.hosted.generation)
            before = {path.name: path.read_bytes() for path in reference.recovery_directory.iterdir()
                      if path.name != ".recovery.lock"}
            native = fixture.hosted.manager.reclaim
            def reclaim(credential, *, owner_id, include_other_principals=False):
                assert reference.profile_path.exists()
                assert reference.credential_path(EntrySurface.CLI).exists()
                with fixture.service._lock:
                    assert fixture.service._used["control"] == 1
                    assert fixture.service._used["normal"] == 0
                return native(credential, owner_id=owner_id, include_other_principals=include_other_principals)
            monkeypatch.setattr(fixture.hosted.manager, "reclaim", reclaim)
            packet = await asyncio.to_thread(lifecycle.execute_lifecycle, "connection.remove",
                ConnectionRemoveRequest(reference.connection_id), dry_run=False)
            assert packet["status"] == "ok", packet
            assert packet["result"]["recorded_remote_owners_closed"] == count + 1
            assert operations.count(b"/brain/v1/owners/reclaim") == ceil((count + 1) / MAX_LIVE_OWNERS)
            assert operations.count(b"/brain/v1/owners/list") == 2
            assert b"/brain/v1/owners" not in operations and b"/brain/v1/invocations" not in operations
            assert not fixture.hosted.manager.is_accepting(live.owner_id)
            assert not reference.profile_path.exists() and not reference.credential_path(EntrySurface.CLI).exists()
            assert {path.name: path.read_bytes() for path in reference.recovery_directory.iterdir()
                    if path.name != ".recovery.lock"} == before
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["foreign-live", "grant-loss", "reordered-ack", "missing-ack", "scope-ack"])
def test_native_tls_batch_refusal_preserves_local_connection_and_uncertainty(service_host, tmp_path, monkeypatch, failure):
    fixture = service_host
    authority = TestAuthority.create()
    def application(port):
        base = RemoteHTTPApplication(fixture.service, profile=ConnectionProfile(
            fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        async def app(scope, receive, send):
            if scope["raw_path"] != b"/brain/v1/owners/reclaim" or failure not in {
                    "reordered-ack", "missing-ack", "scope-ack"}:
                return await base(scope, receive, send)
            opening = None
            async def changed(message):
                nonlocal opening
                if message["type"] == "http.response.start":
                    opening = message
                elif message["type"] == "http.response.body":
                    value = json.loads(message["body"])
                    assert value["kind"] == "owners-reclaim" and len(value["owners"]) == 2
                    if failure == "reordered-ack":
                        value["owners"].reverse()
                    elif failure == "missing-ack":
                        value["owners"].pop()
                    else:
                        value["scope"] = "all"
                    raw = json.dumps(value).encode()
                    headers = [(key, data) for key, data in opening["headers"] if key.lower() != b"content-length"]
                    await send({**opening, "headers": [*headers, (b"content-length", str(len(raw)).encode())]})
                    await send({**message, "body": raw})
            await base(scope, receive, changed)
        return app
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=application) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain",
                "generated-ca", authority.pem, authority.fingerprint)
            cli = fixture.hosted.issue_cli()
            reference, records = install(tmp_path, monkeypatch, profile, cli)
            native = fixture.hosted.manager.reclaim
            called = []
            if failure == "foreign-live":
                foreign = fixture.hosted.open("two")
                remember(records, profile, owner_id=foreign.owner_id,
                    credential_id=fixture.hosted.credentials["two"].credential_id, generation=fixture.hosted.generation)
            else:
                for _ in range(2):
                    opened = fixture.hosted.open()
                    remember(records, profile, owner_id=opened.owner_id,
                        credential_id=fixture.hosted.credentials["one"].credential_id, generation=fixture.hosted.generation)
                if failure == "grant-loss":
                    def reclaim(credential, *, owner_id, include_other_principals=False):
                        result = native(credential, owner_id=owner_id, include_other_principals=include_other_principals)
                        called.append(owner_id)
                        fixture.hosted.registry.revoke(cli.credential_id)
                        return result
                    monkeypatch.setattr(fixture.hosted.manager, "reclaim", reclaim)
            packet = await asyncio.to_thread(lifecycle.execute_lifecycle, "connection.remove",
                ConnectionRemoveRequest(reference.connection_id), dry_run=False)
            assert packet["status"] == "unknown", packet
            assert packet["failure"] == ("owner_cleanup_unavailable" if failure in {"foreign-live", "grant-loss"} else "protocol")
            assert reference.profile_path.exists() and reference.credential_path(EntrySurface.CLI).exists()
            assert reference.recovery_directory.is_dir()
            assert vault_registry.load_registry_entries()["batch"].value == reference.registry_value
            if failure == "foreign-live":
                assert fixture.hosted.manager.is_accepting(foreign.owner_id)
            elif failure == "grant-loss":
                assert len(called) == 1
                assert len(fixture.hosted.manager._owners) == 1
            else:
                assert not fixture.hosted.manager._owners
    asyncio.run(run())
