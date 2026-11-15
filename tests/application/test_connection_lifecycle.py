"""Connection lifecycle boundary evidence; all fixtures are explicit and isolated."""
from dataclasses import replace
import asyncio
import errno
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

import vault_registry
from _bootstrap import private_files
from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.connection_installation import load_installed_profile
from _bootstrap.connection_lifetime import connection_lifecycle_lock
import _connection_lifecycle_worker as lifecycle
from _launcher import connection as launcher
from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential, write_credential, read_credential
from brain_connection import _transport
from brain_connection._protocol import (ConnectionOperation as Op, OwnersListResponse, OwnerScope,
    OwnerSummary, CloseResponse, OwnersReclaimResponse, ReclaimOwnersRequest, ResourceResponse, encode_response, decode_request)
from brain_connection._recovery_records import RecoveryRecords, RecoveryRecordError
from brain_connection._secrets import generate_secret
from connection_test_support import ControlledBody, TestAuthority, TLSBrainPeer
from remote_test_support import hosted, service_host


@pytest.fixture
def selected(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    profile = ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    source = tmp_path / "public-profile.json"
    source.write_text(profile.to_json())
    private_source = tmp_path / "private-source"
    private_files.create_dir(private_source)
    credentials = {}
    for surface in EntrySurface:
        credential = RemoteCredential.generate(profile.resource_id, surface)
        path = private_source / (surface.value + ".json")
        write_credential(path, credential)
        credentials[surface] = credential, path
    reference = ConnectionReference.new()
    request = launcher.ConnectionImportRequest(reference.connection_id, "remote", source,
        profile.fingerprint, credentials[EntrySurface.CLI][1], credentials[EntrySurface.MCP][1])
    return SimpleNamespace(tmp=tmp_path, profile=profile, reference=reference,
                           request=request, credentials=credentials)


def install(selected):
    packet = lifecycle.execute_lifecycle("connection.import", selected.request, dry_run=False)
    assert packet["status"] == "ok", packet
    return packet


def test_import_full_profile_confirmation_then_separate_credentials_and_idempotent_retry(selected):
    first = install(selected)
    ref = selected.reference
    assert load_installed_profile(ref) == selected.profile
    for surface, (expected, _) in selected.credentials.items():
        assert read_credential(ref.private_directory / (surface.value + ".credential.json"),
            resource_id=selected.profile.resource_id, surface=surface) == expected
    assert (ref.private_directory / "recovery").is_dir()
    assert not Path(vault_registry.default_path()).exists()
    second = install(selected)
    assert not second["result"]["profile_created"] and not second["result"]["registry_changed"]
    assert second["result"]["credential_surfaces_created"] == [] and second["effects"] == []
    assert first["result"]["credential_surfaces_created"] == ["cli", "mcp"]
    raw = json.dumps(first)
    assert selected.profile.endpoint not in raw
    for credential, _ in selected.credentials.values():
        assert credential.secret not in raw and credential.bearer not in raw


@pytest.mark.parametrize("change", ["fingerprint", "resource", "surface"])
def test_import_mismatch_refuses_before_any_destination_effect(selected, change):
    request = selected.request
    if change == "fingerprint":
        request = replace(request, expected_fingerprint="sha256:" + "0" * 64)
    else:
        credential = RemoteCredential.generate(str(uuid4()) if change == "resource" else selected.profile.resource_id,
            EntrySurface.MCP if change == "surface" else EntrySurface.CLI)
        path = selected.tmp / "private-source" / "mismatched.json"
        write_credential(path, credential)
        request = replace(request, cli_credential_file=path)
    result = lifecycle.execute_lifecycle("connection.import", request, dry_run=False)
    assert result["status"] == "error" and result["effects"] == []
    assert not selected.reference.configuration_root.exists()
    assert not selected.reference.private_state_root.exists()


def test_import_never_replaces_existing_credential_or_trust(selected):
    install(selected)
    original = selected.reference.profile_path.read_bytes()
    credential = RemoteCredential.generate(selected.profile.resource_id, EntrySurface.CLI)
    path = selected.tmp / "private-source" / "replacement.json"
    write_credential(path, credential)
    result = lifecycle.execute_lifecycle("connection.import", replace(selected.request, cli_credential_file=path), dry_run=False)
    assert result["status"] == "error" and result["failure"] == "conflict"
    assert selected.reference.profile_path.read_bytes() == original
    selected_credential = read_credential(selected.reference.private_directory / "cli.credential.json",
        resource_id=selected.profile.resource_id, surface=EntrySurface.CLI)
    assert selected_credential == selected.credentials[EntrySurface.CLI][0]


def test_import_and_remove_refuse_managed_approval_state_before_effects(selected, monkeypatch):
    monkeypatch.setattr(lifecycle, "approvals_present", lambda: True)
    result = lifecycle.execute_lifecycle("connection.import", selected.request, dry_run=False)
    assert result["failure"] == "managed_approvals" and result["effects"] == []
    assert not selected.reference.configuration_root.exists()
    request = launcher.ConnectionRemoveRequest(selected.reference.connection_id)
    result = lifecycle.execute_lifecycle("connection.remove", request, dry_run=False)
    assert result["failure"] == "managed_approvals" and result["effects"] == []


def test_internal_check_invariant_is_not_relabelled_as_invalid_input(selected, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("internal check invariant")
    monkeypatch.setattr(lifecycle, "check_connection", broken)
    with pytest.raises(RuntimeError, match="internal check invariant"):
        lifecycle.execute_lifecycle("connection.check",
            launcher.ConnectionCheckRequest(selected.reference.connection_id), dry_run=False)


class OwnerPeer:
    def __init__(self, profile, known):
        self.profile, self.known = profile, set(known)
        self.owners = {owner: "open" for owner in known}
        self.requests, self.reclaimed = [], []
        self.opening_count = 0
        self.reclaim_state = "closed"
        self.lose_reclaim = False

    async def __call__(self, request):
        operation = Op(request.url.path.removeprefix("/"))
        decoded = decode_request(operation, request.headers.raw, request.content,
                                 expected_resource_id=self.profile.resource_id)
        self.requests.append(decoded)
        if operation is Op.RESOURCE:
            value = ResourceResponse(self.profile.resource_id)
        elif operation is Op.LIST_OWNERS:
            value = OwnersListResponse(OwnerScope.OWN, tuple(OwnerSummary(owner, "mcp-instance", state, 0, False)
                for owner, state in sorted(self.owners.items())), self.opening_count)
        else:
            assert operation is Op.RECLAIM_OWNER
            selected = (decoded.payload.owner_ids if isinstance(decoded.payload, ReclaimOwnersRequest)
                        else (decoded.payload.owner_id,))
            observed = []
            for owner in selected:
                assert owner in self.known
                self.reclaimed.append(owner)
                if self.reclaim_state == "closed":
                    self.owners.pop(owner, None)
                else:
                    self.owners[owner] = self.reclaim_state
                observed.append(CloseResponse(owner, self.reclaim_state))
            if self.lose_reclaim:
                raise httpx2.ReadError("test lost acknowledgement")
            value = (OwnersReclaimResponse(decoded.payload.scope, tuple(observed))
                     if isinstance(decoded.payload, ReclaimOwnersRequest) else observed[0])
        return httpx2.Response(200, headers={"content-type": "application/json"},
            stream=ControlledBody(encode_response(value)))


def recorded_peer(selected, monkeypatch):
    install(selected)
    records = RecoveryRecords(selected.reference.private_directory / "recovery")
    owner = records.remember_owner(profile=selected.profile, surface=EntrySurface.MCP,
        original_credential_id=selected.credentials[EntrySurface.MCP][0].credential_id,
        service_generation="generation", owner_id="selected-owner", recovery_proof=generate_secret())
    peer = OwnerPeer(selected.profile, [owner.owner_id])
    client = httpx2.AsyncClient
    monkeypatch.setattr(_transport, "AsyncClient", lambda **_options:
        client(transport=httpx2.MockTransport(peer), trust_env=False))
    return peer, records, owner


def test_remove_closes_only_recorded_owners_before_slots_and_preserves_recovery_unknown_files(selected, monkeypatch):
    peer, records, owner = recorded_peer(selected, monkeypatch)
    ref = selected.reference
    unknown = ref.private_directory / "do-not-remove"
    unknown.write_text("operator evidence")
    other = ConnectionReference.new()
    # Preserve an unrelated registered row/default; the selected default is
    # exercised separately through its exact registry match below.
    vault_registry._save_registry_entries({**vault_registry.load_registry_entries(),
        "unrelated": vault_registry.RegistryEntry("unrelated", "remote", other.registry_value)})
    Path(vault_registry.default_path()).write_text("remote\n")
    before = {path.name: path.read_bytes() for path in (ref.private_directory / "recovery").iterdir()
              if path.name != ".recovery.lock"}
    result = lifecycle.execute_lifecycle("connection.remove", launcher.ConnectionRemoveRequest(ref.connection_id), dry_run=False)
    assert result["status"] == "ok", result
    assert peer.reclaimed == [owner.owner_id] and not peer.owners
    assert all(request.operation is not Op.OPEN_OWNER for request in peer.requests)
    assert result["result"]["default_cleared"] and result["result"]["recorded_remote_owners_closed"] == 1
    assert not ref.profile_path.exists() and not (ref.private_directory / "cli.credential.json").exists()
    assert unknown.read_text() == "operator evidence"
    assert {path.name: path.read_bytes() for path in (ref.private_directory / "recovery").iterdir()
            if path.name != ".recovery.lock"} == before
    assert set(vault_registry.load_registry_entries()) == {"unrelated"}
    assert not Path(vault_registry.default_path()).exists()
    # A later exact cleanup is a no-network idempotent observation, not a grant.
    count = len(peer.requests)
    again = lifecycle.execute_lifecycle("connection.remove", launcher.ConnectionRemoveRequest(ref.connection_id), dry_run=False)
    assert again["status"] == "ok" and again["effects"] == [] and len(peer.requests) == count
    assert not again["result"]["remote_owner_closure_verified"]


@pytest.mark.parametrize("condition", ["unmatched", "opening", "draining", "cleanup_required", "missing_cli", "lost_reclaim"])
def test_remove_incomplete_closure_preserves_selected_files_and_evidence(selected, monkeypatch, condition):
    peer, records, owner = recorded_peer(selected, monkeypatch)
    if condition == "unmatched":
        peer.owners["other-machine-or-lost-open"] = "open"
    elif condition == "opening":
        peer.opening_count = 1
    elif condition == "missing_cli":
        (selected.reference.private_directory / "cli.credential.json").unlink()
    elif condition == "lost_reclaim":
        peer.lose_reclaim = True
    else:
        peer.reclaim_state = condition
    result = lifecycle.execute_lifecycle("connection.remove", launcher.ConnectionRemoveRequest(selected.reference.connection_id), dry_run=False)
    assert result["status"] in {"error", "partial", "unknown"} and result["failure"]
    if condition == "lost_reclaim":
        assert result["status"] == "unknown"
    assert selected.reference.profile_path.exists()
    assert vault_registry.load_registry_entries()["remote"].value == selected.reference.registry_value
    assert records.select_owner(owner.record_id, resource_id=selected.profile.resource_id, surface=EntrySurface.MCP) == owner
    assert all(value == owner.owner_id for value in peer.reclaimed)


def test_profile_only_check_does_actual_tls_resource_without_credential_loading(selected, tmp_path, monkeypatch):
    authority = TestAuthority.create()
    with TLSBrainPeer(authority.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(authority))
        selected.request.profile_file.write_text(profile.to_json())
        request = replace(selected.request, expected_fingerprint=profile.fingerprint,
                          cli_credential_file=None, mcp_credential_file=None)
        installed = lifecycle.execute_lifecycle("connection.import", request, dry_run=False)
        assert installed["status"] == "ok"
        def forbidden(*_args, **_kwargs):
            pytest.fail("profile-only check read private credentials")
        monkeypatch.setattr(lifecycle, "read_credential", forbidden)
        result = lifecycle.execute_lifecycle("connection.check", launcher.ConnectionCheckRequest(selected.reference.connection_id), dry_run=False)
        assert result["status"] == "ok" and result["result"]["tls_resource_verified"]
        assert not result["result"]["read_verified"] and result["effects"] == []
        assert [(value.method, value.path) for value in peer.requests] == [("GET", "/v1/resource")]
        assert not peer.requests[0].has_private_headers


@pytest.mark.parametrize("operation", [value for value in Op if value is not Op.RESOURCE])
def test_resource_only_connection_refuses_every_authenticated_operation_before_http(selected, monkeypatch, operation):
    seen = []
    async def forbidden(*_args, **_kwargs):
        seen.append(True)
        pytest.fail("credential-free transport performed HTTP")
    async def run():
        async with _transport.EndpointConnection(selected.profile) as connection:
            monkeypatch.setattr(connection, "_exchange", forbidden)
            with pytest.raises(_transport.ConnectionFailure) as error:
                await connection.request(operation)
            assert error.value.code == "authentication" and not error.value.outcome_unknown
    asyncio.run(run())
    assert seen == []


def test_recovery_inventory_is_bounded_and_rejects_foreign_or_unknown_layout(selected, monkeypatch):
    peer, records, owner = recorded_peer(selected, monkeypatch)
    assert records.owners_for_profile(selected.profile) == (owner,)
    with pytest.raises(RecoveryRecordError):
        records.owners_for_profile(replace(selected.profile, endpoint="https://changed.example"))
    unknown = selected.reference.private_directory / "recovery/unknown"
    unknown.write_text("preserve")
    with pytest.raises(RecoveryRecordError):
        records.owners_for_profile(selected.profile)
    assert unknown.read_text() == "preserve"


def test_lifecycle_lock_never_repairs_redirected_or_public_selected_private_directory(selected):
    install(selected)
    ref = selected.reference
    if os.name == "nt":
        pytest.skip("POSIX mode refusal; native Windows privacy is covered by canonical private_files certification")
    ref.private_directory.chmod(0o755)
    with pytest.raises(private_files.PrivateFileError):
        with connection_lifecycle_lock(ref):
            pytest.fail("public UUID directory was adopted")
    assert ref.private_directory.stat().st_mode & 0o777 == 0o755


def test_lifecycle_lock_hardlink_refuses_without_adoption(selected):
    install(selected)
    ref = selected.reference
    path = ref.private_directory / ".lifecycle.lock"
    os.link(path, ref.private_directory / "another-name")
    with pytest.raises(private_files.PrivateFileError):
        with connection_lifecycle_lock(ref):
            pytest.fail("multiply-linked lock was adopted")
    assert path.stat().st_nlink == 2


def test_partial_removal_reports_committed_registry_and_keeps_recovery(selected, monkeypatch):
    peer, records, owner = recorded_peer(selected, monkeypatch)
    Path(vault_registry.default_path()).write_text("remote\n")
    def cannot_clear():
        raise vault_registry.RegistryReadError("fixture failure")
    monkeypatch.setattr(vault_registry, "_clear_default_unlocked", cannot_clear)
    result = lifecycle.execute_lifecycle("connection.remove", launcher.ConnectionRemoveRequest(selected.reference.connection_id), dry_run=False)
    assert result["status"] == "partial" and "connection-registry" in result["effects"]
    assert "machine-default" not in result["effects"]
    assert selected.reference.profile_path.exists()
    assert Path(vault_registry.default_path()).read_text() == "remote\n"
    assert "remote" not in vault_registry.load_registry_entries()
    assert records.select_owner(owner.record_id, resource_id=selected.profile.resource_id, surface=EntrySurface.MCP) == owner


@pytest.mark.parametrize("surface", [EntrySurface.CLI, EntrySurface.MCP])
def test_live_native_tls_check_permitted_read_then_owner_local_no_grant_denial(service_host, selected, tmp_path, monkeypatch, surface):
    from connection_test_support import http_native_tls
    from _command_interface.remote_http import RemoteHTTPApplication
    from _bootstrap.file_lock import exclusive_file_lock, MutationLockError
    fixture = service_host
    authority = TestAuthority.create()
    paths = []
    read_held, release_read = asyncio.Event(), asyncio.Event()
    open_held, release_open = asyncio.Event(), asyncio.Event()
    def app_for_port(port):
        profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https")
        receiver = RemoteHTTPApplication(fixture.service, profile=profile)
        async def app(scope, receive, send):
            paths.append(scope["raw_path"])
            async def held_send(message):
                if (scope["raw_path"] == b"/brain/v1/owners"
                        and message["type"] == "http.response.body" and not open_held.is_set()):
                    open_held.set()
                    await release_open.wait()
                if (scope["raw_path"] == b"/brain/v1/invocations"
                        and message["type"] == "http.response.body" and not read_held.is_set()):
                    read_held.set()
                    await release_read.wait()
                await send(message)
            await receiver(scope, receive, held_send)
        return app
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "generated-ca",
                certificate=authority.pem, ca_fingerprint=authority.fingerprint)
            credential = fixture.hosted.issue_cli() if surface is EntrySurface.CLI else fixture.hosted.credentials["one"]
            credential_path = selected.tmp / "private-source" / "native-credential.json"
            write_credential(credential_path, credential)
            selected.request.profile_file.write_text(profile.to_json())
            request = replace(selected.request, expected_fingerprint=profile.fingerprint,
                cli_credential_file=credential_path if surface is EntrySurface.CLI else None,
                mcp_credential_file=credential_path if surface is EntrySurface.MCP else None)
            installed = lifecycle.execute_lifecycle("connection.import", request, dry_run=False)
            assert installed["status"] == "ok", installed
            checking = asyncio.create_task(asyncio.to_thread(lifecycle.execute_lifecycle, "connection.check",
                launcher.ConnectionCheckRequest(selected.reference.connection_id, surface.value, True), dry_run=False))
            try:
                await asyncio.wait_for(open_held.wait(), 5)
                # The actual removal owner must acquire this exact lock before
                # inspecting owners or deleting any selected private slot.
                with pytest.raises(MutationLockError):
                    with exclusive_file_lock(selected.reference.private_directory / ".lifecycle.lock",
                            timeout=0, follow_symlinks=False, create_parent=False, single_link=True):
                        pytest.fail("removal admitted while actual OPEN is still unpublished")
                assert selected.reference.profile_path.is_file()
                assert selected.reference.credential_path(surface).is_file()
                release_open.set()
                await asyncio.wait_for(read_held.wait(), 5)
                with exclusive_file_lock(selected.reference.private_directory / ".lifecycle.lock",
                        timeout=0, follow_symlinks=False, create_parent=False, single_link=True):
                    pass
            finally:
                release_open.set()
                release_read.set()
                checked = await asyncio.wait_for(checking, 10)
            assert checked["status"] == "ok", checked
            assert checked["result"]["read_verified"] and checked["result"]["no_grant_denial_verified"]
            assert checked["result"]["close_state"] == "closed"
            assert not fixture.hosted.manager._owners
            raw = json.dumps(checked)
            assert credential.secret not in raw and profile.endpoint not in raw and fixture.hosted.root.name not in raw
            # Exactly three business calls: read, reduce this owner's initial
            # read authorisation, denied read. No consent request/bootstrap.
            assert paths.count(b"/brain/v1/invocations") == 3
            assert paths.count(b"/brain/v1/resource") == 1
            records = RecoveryRecords(selected.reference.private_directory / "recovery")
            owners = records.owners_for_profile(profile)
            assert len(owners) == 1
    asyncio.run(run())


@pytest.fixture
def launch_context(selected):
    return SimpleNamespace(distribution_root=selected.tmp / "installed-distribution",
        launcher_python=Path(os.path.abspath(os.sys.executable)), dry_run=False, invocation_id="connection-test")


def test_launcher_missing_runtime_never_provisions_or_starts_child(selected, launch_context, monkeypatch):
    import _remote_runtime
    from _common import _venv
    def missing(*_args, **_kwargs):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(_remote_runtime, "client_managed_python", missing)
    monkeypatch.setattr(_remote_runtime, "provision_client_runtime", lambda *_args, **_kwargs: pytest.fail("implicit provisioning"))
    monkeypatch.setattr(_venv, "managed_command", lambda *_args, **_kwargs: pytest.fail("missing runtime launched child"))
    result = launcher.execute(launch_context, selected.request)
    assert result.status == "error" and result.error.code.value == "capability_unavailable" and result.effects == "none"


def test_launcher_fixed_installed_entry_and_private_stdin_not_secret_argv(selected, launch_context, monkeypatch):
    import _remote_runtime
    from _common import _venv
    monkeypatch.setattr(_remote_runtime, "client_managed_python", lambda *_args, **_kwargs: launch_context.launcher_python)
    monkeypatch.setattr(_remote_runtime, "client_environment", lambda: {"ONLY": "scrubbed"})
    calls = []
    def command(argv, **metadata):
        calls.append((argv, metadata))
        def run(**options):
            assert options["capture_output"] and options["timeout"] == 210
            packet = json.loads(options["input"])
            assert packet["request"]["connection_id"] == selected.reference.connection_id
            assert "profile_file" in packet["request"]
            response = {"schema": "brain.connection-lifecycle/1", "command": "connection.import",
                "status": "ok", "failure": None, "effects": [], "result": {
                    "connection_id": selected.reference.connection_id, "brain_id": "remote",
                    "profile_fingerprint": selected.profile.fingerprint, "profile_created": False,
                    "registry_changed": False, "credential_surfaces_created": [],
                    "credential_surfaces_present": ["cli", "mcp"], "planned": False}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(response).encode(), stderr=b"")
        return SimpleNamespace(run=run)
    monkeypatch.setattr(_venv, "managed_command", command)
    result = launcher.execute(launch_context, selected.request)
    assert result.status == "ok" and isinstance(result.result, launcher.ConnectionImportPayload)
    argv, metadata = calls[0]
    assert argv[-2:] == [str(launch_context.distribution_root / "cli"),
                        str(launch_context.distribution_root / "src/brain-core/scripts")]
    assert metadata == {"role": _venv.ROLE_CLI, "env": {"ONLY": "scrubbed"}}
    for credential, path in selected.credentials.values():
        assert credential.secret not in " ".join(argv) and str(path) not in " ".join(argv)


@pytest.mark.parametrize("response", [b"not JSON", b'{"schema":1,"schema":2}', b"{}", b"x" * (64 * 1024 + 1)],
                         ids=["not-json", "duplicate-fields", "empty-object", "oversize"])
def test_launcher_corrupt_or_oversized_child_result_is_unknown_without_forwarded_output(selected, launch_context, monkeypatch, response):
    import _remote_runtime
    from _common import _venv
    monkeypatch.setattr(_remote_runtime, "client_managed_python", lambda *_args, **_kwargs: launch_context.launcher_python)
    monkeypatch.setattr(_remote_runtime, "client_environment", lambda: {})
    monkeypatch.setattr(_venv, "managed_command", lambda *_args, **_kwargs:
        SimpleNamespace(run=lambda **_options: SimpleNamespace(returncode=0, stdout=response, stderr=b"private backend diagnostic")))
    result = launcher.execute(launch_context, selected.request)
    assert result.status == "error" and result.effects == "unknown"
    assert "private backend diagnostic" not in str(result) and "not JSON" not in str(result)


def test_explicit_owner_list_and_revoke_share_ownerless_managed_client(selected, monkeypatch):
    from _launcher.remote_owner import RemoteOwnerListRequest, RemoteOwnerRevokeRequest
    install(selected)
    peer = OwnerPeer(selected.profile, ['explicit-owner'])
    peer.opening_count = 1
    client = httpx2.AsyncClient
    monkeypatch.setattr(_transport, 'AsyncClient', lambda **_options:
        client(transport=httpx2.MockTransport(peer), trust_env=False))
    listed = lifecycle.execute_lifecycle('remote-owner.list',
        RemoteOwnerListRequest(selected.reference.connection_id), dry_run=False)
    assert listed['status'] == 'ok' and listed['result']['opening_count'] == 1
    assert listed['result']['owners'][0]['owner_id'] == 'explicit-owner'
    preview = lifecycle.execute_lifecycle('remote-owner.revoke',
        RemoteOwnerRevokeRequest(selected.reference.connection_id, 'explicit-owner'), dry_run=True)
    assert preview['status'] == 'ok' and preview['result']['state'] == 'planned' and not peer.reclaimed
    peer.reclaim_state = 'draining'
    applied = lifecycle.execute_lifecycle('remote-owner.revoke', RemoteOwnerRevokeRequest(
        selected.reference.connection_id, 'explicit-owner', expected_revision=preview['result']['revision']), dry_run=False)
    assert applied['status'] == 'ok' and applied['result']['state'] == 'draining'
    assert applied['effects'] == ['remote-owner-reclamation']
    assert all(request.operation in {Op.RESOURCE, Op.LIST_OWNERS, Op.RECLAIM_OWNER} for request in peer.requests)
    assert all(request.authority is None or request.authority.owner_id is None for request in peer.requests)


def test_owner_revoke_lost_acknowledgement_is_unknown_and_never_replayed(selected, monkeypatch):
    from _launcher.remote_owner import RemoteOwnerRevokeRequest
    install(selected)
    peer = OwnerPeer(selected.profile, ['explicit-owner'])
    client = httpx2.AsyncClient
    monkeypatch.setattr(_transport, 'AsyncClient', lambda **_options:
        client(transport=httpx2.MockTransport(peer), trust_env=False))
    request = RemoteOwnerRevokeRequest(selected.reference.connection_id, 'explicit-owner')
    preview = lifecycle.execute_lifecycle('remote-owner.revoke', request, dry_run=True)
    peer.lose_reclaim = True
    result = lifecycle.execute_lifecycle('remote-owner.revoke',
        replace(request, expected_revision=preview['result']['revision']), dry_run=False)
    assert result['status'] == 'unknown' and peer.reclaimed == ['explicit-owner']


def test_native_tls_cli_can_list_and_revoke_own_mcp_owner_without_allocating_an_owner(service_host, selected, tmp_path):
    from _launcher.remote_owner import RemoteOwnerListRequest, RemoteOwnerRevokeRequest
    from connection_test_support import http_native_tls
    from _command_interface.remote_http import RemoteHTTPApplication
    fixture = service_host
    opened = fixture.hosted.open()
    authority = TestAuthority.create()
    paths = []
    def app_for_port(port):
        profile = ConnectionProfile(fixture.hosted.resource, f'https://127.0.0.1:{port}/brain', 'operator-https')
        receiver = RemoteHTTPApplication(fixture.service, profile=profile)
        async def app(scope, receive, send):
            paths.append(scope['raw_path'])
            await receiver(scope, receive, send)
        return app
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f'https://127.0.0.1:{port}/brain', 'generated-ca',
                certificate=authority.pem, ca_fingerprint=authority.fingerprint)
            credential = fixture.hosted.issue_cli()
            credential_path = selected.tmp / 'private-source' / 'native-owner-cli.json'
            write_credential(credential_path, credential)
            selected.request.profile_file.write_text(profile.to_json())
            imported = lifecycle.execute_lifecycle('connection.import', replace(selected.request,
                expected_fingerprint=profile.fingerprint, cli_credential_file=credential_path, mcp_credential_file=None), dry_run=False)
            assert imported['status'] == 'ok'
            listed = await asyncio.to_thread(lifecycle.execute_lifecycle, 'remote-owner.list',
                RemoteOwnerListRequest(selected.reference.connection_id), dry_run=False)
            assert listed['status'] == 'ok' and [owner['owner_id'] for owner in listed['result']['owners']] == [opened.owner_id]
            request = RemoteOwnerRevokeRequest(selected.reference.connection_id, opened.owner_id)
            preview = await asyncio.to_thread(lifecycle.execute_lifecycle, 'remote-owner.revoke', request, dry_run=True)
            assert preview['status'] == 'ok'
            revoked = await asyncio.to_thread(lifecycle.execute_lifecycle, 'remote-owner.revoke',
                replace(request, expected_revision=preview['result']['revision']), dry_run=False)
            assert revoked['status'] == 'ok' and revoked['result']['state'] == 'closed'
            assert not fixture.hosted.manager._owners
            assert b'/brain/v1/owners' not in paths
            assert paths.count(b'/brain/v1/owners/reclaim') == 1
            assert credential.bearer not in json.dumps(revoked)
    asyncio.run(run())
