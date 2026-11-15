"""Secure host state binding, process custody, real shutdown and native TLS."""

from contextlib import suppress
from dataclasses import replace
import asyncio
import json
from pathlib import Path
import shutil
import socket
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

import config
from _bootstrap import private_files
from _bootstrap.file_lock import MutationLockError
from _command_interface.remote_certificates import create_generated_authority
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.remote_host import (HostConfiguration, HostStateError, RemoteHost,
    initialize_host_state, _OwnedServer)
from _command_interface.remote_owners import OwnerLifecycleError
from _command_interface.remote_contracts import command_contract
from brain_connection import EntrySurface
from brain_connection._protocol import (ConnectionOperation as Operation, RequestAuthority,
    DecodedRequest, InvocationRequest, StatusRequest, ResultResponse, decode_response)
from remote_test_support import hosted


@pytest.fixture
def host_inputs(hosted):
    (hosted.root / "README.md").write_text("# Managed host fixture\n")
    parent = hosted.tmp / "managed-host"
    private_files.create_dir(parent)
    material = create_generated_authority(parent / "authority", vault_root=hosted.root,
        resource_id=hosted.resource, endpoint="https://127.0.0.1:8443/brain",
        confirmed_names=("127.0.0.1",))
    configuration = HostConfiguration.capture(vault_root=hosted.root, profile=material.profile,
        bind_address="127.0.0.1", port=8443, authority_directory=material.authority_directory,
        certificate_generation=material.generation_id, confirmed_names=("127.0.0.1",))
    directory = parent / "service"
    initialize_host_state(directory, configuration)
    _, binding = config.authenticate_operator_binding("local-one", hosted.raw)
    CredentialRegistry(directory / "credentials").issue(hosted.credentials["one"], binding)
    return SimpleNamespace(hosted=hosted, directory=directory, configuration=configuration, material=material)


def host_request(host, inputs, operation, opened, payload):
    return DecodedRequest(operation, RequestAuthority(host.configuration.profile.resource_id,
        inputs.hosted.credentials["one"].bearer, EntrySurface.MCP,
        opened.owner_id, opened.live_proof), payload)


def finish_host(host):
    # Tests release their own barriers before this real drain; no force cleanup.
    for _attempt in range(130):
        if host.finish(.05):
            return
    pytest.fail("real host retained a worker, response or native owner")


def test_host_state_has_fixed_root_resource_and_exclusive_process_lifetime(host_inputs):
    host = RemoteHost.open(host_inputs.directory)
    try:
        original = host.generation
        assert host.configuration.root_identity == (host_inputs.hosted.root.stat().st_dev,
                                                    host_inputs.hosted.root.stat().st_ino)
        assert host.configuration.profile.resource_id == host_inputs.hosted.resource
        with pytest.raises(MutationLockError):
            RemoteHost.open(host_inputs.directory)
        assert host._generation_directory.is_dir()
    finally:
        finish_host(host)
    assert not list((host_inputs.directory / "generations").iterdir())
    replacement = RemoteHost.open(host_inputs.directory)
    try:
        assert replacement.generation != original
        assert replacement.configuration == host_inputs.configuration
    finally:
        finish_host(replacement)


def test_host_root_replacement_is_refused_without_recapturing_identity(host_inputs):
    root = host_inputs.hosted.root
    moved = root.with_name(root.name + "-original")
    root.rename(moved)
    root.mkdir()
    (root / ".brain-core").mkdir()
    (root / ".brain-core/VERSION").write_text("0.0.0\n")
    try:
        with pytest.raises(HostStateError, match="identity changed"):
            RemoteHost.open(host_inputs.directory)
        assert not list((host_inputs.directory / "generations").iterdir())
    finally:
        shutil.rmtree(root)  # Exact test-created replacement only.
        moved.rename(root)


@pytest.mark.parametrize("kind", ["unknown-entry", "undrained", "symlink"])
def test_host_never_adopts_or_deletes_unknown_generation_state(host_inputs, kind):
    directory = host_inputs.directory / "generations"
    if kind == "unknown-entry":
        path = directory / "operator-kept-file"
        path.write_text("preserve")
    elif kind == "undrained":
        path = directory / str(uuid4())
        private_files.create_dir(path)
        private_files.create_secret(path / "generation.json", b'{}')
    else:
        path = directory / str(uuid4())
        path.symlink_to(host_inputs.material.authority_directory, target_is_directory=True)
    before = set(directory.iterdir())
    with pytest.raises((HostStateError, ValueError, OSError)):
        RemoteHost.open(host_inputs.directory)
    assert set(directory.iterdir()) == before
    assert path.exists() or path.is_symlink()


def test_host_finished_worker_still_holds_generation_for_attached_receiver(host_inputs):
    call = None
    host = RemoteHost.open(host_inputs.directory)
    try:
        opened = host.owners.open(bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        payload = InvocationRequest.create(1, command_contract(host.service._entries["vault.read-config"]), {})
        call = host.service.submit(host_request(host, host_inputs, Operation.INVOKE, opened, payload))
        assert call._reply.result(timeout=3) is not None
        assert host.service.wait_workers(0)
        assert not host.service.wait_drained(0)
        assert host.finish(0) is False
        assert host._generation_directory.exists()
        with pytest.raises(MutationLockError):
            RemoteHost.open(host_inputs.directory)
        call.sent()
        assert host.service.wait_drained(0)
    finally:
        if call is not None:
            call.detach()
        finish_host(host)


def test_host_real_mutation_and_old_receipt_recovery_survive_clean_new_generation(host_inputs):
    call = None
    host = RemoteHost.open(host_inputs.directory)
    try:
        source = host_inputs.hosted.root / "README.md"
        from _portable.vault_files import read_vault_file
        before = read_vault_file(host_inputs.hosted.root, source.name)
        opened = host.owners.open(bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        arguments = {"document": {"resource": "file", "reference": source.name},
            "expected_revision": before.revision, "operation": "append",
            "content": {"source": "inline", "content": "\nmanaged-host-once\n"}}
        payload = InvocationRequest.create(1, command_contract(host.service._entries["document.write-body"]), arguments)
        call = host.service.submit(host_request(host, host_inputs, Operation.INVOKE, opened, payload))
        reply = call._reply.result(timeout=3)
        result = decode_response(Operation.INVOKE, reply.body)
        assert isinstance(result, ResultResponse) and not result.is_error
        old_generation, old_id = host.generation, result.invocation_id
        call.sent()
    finally:
        if call is not None:
            call.detach()
        finish_host(host)
    assert source.read_text().count("managed-host-once") == 1
    current = RemoteHost.open(host_inputs.directory)
    try:
        assert current.generation != old_generation
        with pytest.raises(OwnerLifecycleError):
            with current.owners.reserve(owner_id=opened.owner_id, live_proof=opened.live_proof,
                    bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
                    command_id="vault.read-config"):
                pytest.fail("old live owner reopened")
        fresh = current.owners.open(bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        authority = RequestAuthority(host_inputs.hosted.resource,
            host_inputs.hosted.credentials["one"].bearer, EntrySurface.MCP,
            fresh.owner_id, fresh.live_proof, opened.recovery_proof)
        request = DecodedRequest(Operation.STATUS, authority,
            StatusRequest(invocation_id=old_id, recovery_owner_id=opened.owner_id))
        selected = current.service.submit(request)
        try:
            reply = selected._reply.result(timeout=3)
            result = decode_response(Operation.STATUS, reply.body)
            assert isinstance(result, ResultResponse)
            assert result.invocation_id == old_id
            assert result.envelope["result"]["outcome"]["receipt"]["state"] == "committed"
        finally:
            selected.sent()
    finally:
        finish_host(current)
    assert source.read_text().count("managed-host-once") == 1


def test_host_tls_configuration_uses_actual_pinned_secure_sdk_contract(host_inputs):
    import ssl
    from _command_interface.remote_http_protocol import BrainH11Protocol
    original = ssl._create_default_https_context
    host = RemoteHost.open(host_inputs.directory)
    try:
        configuration = host.server_configuration()
        configuration.load()
        assert issubclass(configuration.http_protocol_class, BrainH11Protocol)
        assert configuration.ssl.minimum_version == ssl.TLSVersion.TLSv1_2
        assert configuration.host == "127.0.0.1" and configuration.port == 8443
        assert configuration.workers == 1 and not configuration.reload
        assert configuration.interface == "asgi3" and configuration.lifespan == "off"
        assert configuration.ws == "none" and configuration.http2 is False
        assert not configuration.proxy_headers and not configuration.forwarded_allow_ips
        assert configuration.limit_concurrency == 64 and configuration.backlog == 128
        assert configuration.h11_max_incomplete_event_size == 16384
        assert configuration.access_log is False
        assert ssl._create_default_https_context is original
    finally:
        finish_host(host)


def test_host_actual_native_server_stops_before_releasing_service_state(host_inputs):
    import ssl
    host = RemoteHost.open(host_inputs.directory)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    async def run():
        server = _OwnedServer(host)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(.01)
            context = ssl.create_default_context(cadata=host.configuration.profile.certificate)
            reader, writer = await asyncio.open_connection("127.0.0.1", sock.getsockname()[1],
                ssl=context, server_hostname="127.0.0.1")
            try:
                # Endpoint authority is configured independently of the fixture's
                # prebound socket. Forwarded headers never supply host identity.
                writer.write(b"GET /brain/v1/resource HTTP/1.1\r\nHost: 127.0.0.1:8443\r\nConnection: close\r\n\r\n")
                await writer.drain()
                data = await asyncio.wait_for(reader.read(), 2)
                assert data.startswith(b"HTTP/1.1 200")
                assert host_inputs.hosted.resource.encode() in data
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            sock.close()
    try:
        asyncio.run(run())
        assert host._closed
        assert not list((host_inputs.directory / "generations").iterdir())
    finally:
        if not host._closed:
            finish_host(host)


@pytest.mark.parametrize("complete_late_handshake", [False, True])
def test_host_shutdown_retains_pre_tls_connections_until_actual_native_close(host_inputs, monkeypatch, complete_late_handshake):
    import ssl
    host = RemoteHost.open(host_inputs.directory)
    application = host.application
    calls = []
    async def observed(scope, receive, send):
        calls.append(scope)
        await application(scope, receive, send)
    host.application = observed
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    async def run():
        server = _OwnedServer(host)
        server.config.timeout_graceful_shutdown = .01
        late_protocol = asyncio.Event()
        protocol = server.config.http
        native_connection_made = protocol.connection_made
        def observed_connection_made(self, transport):
            native_connection_made(self, transport)
            late_protocol.set()
        monkeypatch.setattr(protocol, "connection_made", observed_connection_made)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        writer = None
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(0)
            listener = server.servers[0]
            reader, writer = await asyncio.open_connection("127.0.0.1", sock.getsockname()[1])
            async with asyncio.timeout(2):
                while listener._active_count == 0:
                    await asyncio.sleep(0)
            assert not server.server_state.connections and not server.server_state.tasks
            second_wait = asyncio.Event()
            native_wait = listener.wait_closed
            waits = 0
            async def observed_wait():
                nonlocal waits
                waits += 1
                if waits == 2:
                    second_wait.set()
                await native_wait()
            monkeypatch.setattr(listener, "wait_closed", observed_wait)
            server.should_exit = True
            await asyncio.wait_for(second_wait.wait(), 2)
            assert not task.done() and not host._closed and not server._network_closed
            with pytest.raises(MutationLockError):
                RemoteHost.open(host_inputs.directory)
            if complete_late_handshake:
                context = ssl.create_default_context(cadata=host.configuration.profile.certificate)
                with suppress(ConnectionError, ssl.SSLError):
                    await asyncio.wait_for(writer.start_tls(context, server_hostname="127.0.0.1"), 2)
                    writer.write(b"GET /brain/v1/resource HTTP/1.1\r\nHost: 127.0.0.1:8443\r\n\r\n")
                    await writer.drain()
                    assert await asyncio.wait_for(reader.read(), 2) == b""
                await asyncio.wait_for(late_protocol.wait(), 2)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            await asyncio.wait_for(task, 3)
            assert host._closed and server._network_closed and not calls
            assert late_protocol.is_set() is complete_late_handshake
        finally:
            if writer is not None:
                writer.close()
            server.should_exit = True
            await asyncio.wait_for(task, 3)
            sock.close()
    try:
        asyncio.run(run())
    finally:
        if not host._closed:
            finish_host(host)


def test_host_idle_cleanup_makes_progress_without_waiting_for_idle_owners(host_inputs, monkeypatch):
    host = RemoteHost.open(host_inputs.directory)
    try:
        for _ in range(5):
            host.owners.open(bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        native_wait = host.owners.wait_drained
        def observed_wait(timeout):
            if host.owners._owners:
                assert timeout == 0, "idle owners have no worker that could satisfy a positive wait"
            return native_wait(timeout)
        with monkeypatch.context() as patch:
            patch.setattr(host.owners, "wait_drained", observed_wait)
            for remaining in range(4, -1, -1):
                assert host.finish(1) is (remaining == 0)
                assert len(host.owners._owners) == remaining
    finally:
        finish_host(host)


def test_host_requires_patched_python_network_wait_semantics_before_state_claim(host_inputs, monkeypatch):
    from _command_interface import remote_host
    monkeypatch.setattr(remote_host, "sys", SimpleNamespace(version_info=(3, 12, 0)))
    with pytest.raises(HostStateError, match="Python 3.12.1"):
        RemoteHost.open(host_inputs.directory)
    assert not list((host_inputs.directory / "generations").iterdir())


def test_host_cleanup_failure_leaves_proof_and_next_start_removes_only_proven_drained_generation(host_inputs, monkeypatch):
    from _command_interface import remote_host
    host = RemoteHost.open(host_inputs.directory)
    generation = host._generation_directory
    native = remote_host._remove_drained_generation
    def fail_before_removal(*_args):
        raise OSError("fixture cleanup interruption")
    monkeypatch.setattr(remote_host, "_remove_drained_generation", fail_before_removal)
    with pytest.raises(OSError):
        host.finish(0)
    assert generation.is_dir()
    assert (generation / "generation.json").is_file()
    assert (generation / "drained.json").is_file()
    assert host.service.wait_drained(0) and host.owners.wait_drained(0)
    with pytest.raises(MutationLockError):
        RemoteHost.open(host_inputs.directory)
    # Model process lock loss only AFTER the actual finished worker/receiver and
    # native drain proofs above. Production never treats a missing lock as proof.
    host._lock_owner.close()
    monkeypatch.setattr(remote_host, "_remove_drained_generation", native)
    replacement = RemoteHost.open(host_inputs.directory)
    try:
        assert not generation.exists()
    finally:
        finish_host(replacement)


def test_host_state_creation_refuses_inside_brain_before_any_creation(host_inputs):
    target = host_inputs.hosted.root / ".brain" / "remote-private-state"
    assert not target.exists()
    with pytest.raises((ValueError, OSError)):
        initialize_host_state(target, host_inputs.configuration)
    assert not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode checks require their native filesystem")
def test_host_unsafe_lock_and_configuration_are_not_permission_repaired(host_inputs):
    lock = host_inputs.directory / "service.lock"
    lock.chmod(0o644)
    with pytest.raises(OSError):
        RemoteHost.open(host_inputs.directory)
    assert lock.stat().st_mode & 0o777 == 0o644
    lock.chmod(0o600)  # Exact fixture-owned restoration, never production repair.
    configuration = host_inputs.directory / "config.json"
    configuration.chmod(0o644)
    try:
        with pytest.raises(OSError):
            RemoteHost.open(host_inputs.directory)
        assert configuration.stat().st_mode & 0o777 == 0o644
    finally:
        configuration.chmod(0o600)


def test_host_pending_shutdown_keeps_active_worker_and_process_lock(host_inputs, monkeypatch):
    entered, release = Event(), Event()
    call = None
    host = RemoteHost.open(host_inputs.directory)
    try:
        source = host_inputs.hosted.root / "README.md"
        from _portable.vault_files import read_vault_file
        before = read_vault_file(host_inputs.hosted.root, source.name)
        opened = host.owners.open(bearer=host_inputs.hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        composer = host.owners._owners[opened.owner_id].composer
        native = composer.compose
        def pause(*args, **kwargs):
            if kwargs["command_id"] == "document.write-body":
                entered.set()
                assert release.wait(5)
            return native(*args, **kwargs)
        monkeypatch.setattr(composer, "compose", pause)
        arguments = {"document": {"resource": "file", "reference": source.name},
            "expected_revision": before.revision, "operation": "append",
            "content": {"source": "inline", "content": "\nowned-until-real-finish\n"}}
        payload = InvocationRequest.create(1, command_contract(host.service._entries["document.write-body"]), arguments)
        call = host.service.submit(host_request(host, host_inputs, Operation.INVOKE, opened, payload))
        assert entered.wait(3)
        assert call.accepted_reply() is not None
        call.detach()
        assert host.finish(0) is False
        assert not host._closed and host._generation_directory.exists()
        assert not (host._generation_directory / "drained.json").exists()
        with pytest.raises(MutationLockError):
            RemoteHost.open(host_inputs.directory)
    finally:
        release.set()
        if call is not None:
            call.detach()
        finish_host(host)
    assert source.read_text().count("owned-until-real-finish") == 1
