"""Real remote owner, journal and service fixtures shared across boundary suites."""
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4
import shutil
import pytest
import config
from brain_connection import EntrySurface, RemoteCredential
from brain_connection._protocol import (ConnectionOperation as Operation, RequestAuthority,
    DecodedRequest, InvocationRequest, decode_response, decode_refusal)
from _application.registry import current_application_catalogue
from _bootstrap import private_files
from _command_interface.remote_authorisation import RemoteAuthorisationResolver
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.remote_journal import RemoteOperationJournal
from _command_interface.remote_owners import RemoteOwners
from _command_interface.remote_service import RemoteService
from _command_interface.remote_contracts import command_contract
from _common import hash_key
from _common._yaml import dump_mapping_text


@pytest.fixture
def hosted(command_vault_clone, tmp_path, request):
    tmp_path = tmp_path.resolve()
    root = command_vault_clone.vault_root
    catalogue = current_application_catalogue()
    raw = {"vault": {"profiles": {"remote-full": {"allow": [e.command_id for e in catalogue.entries]}},
        "operators": [{"id": name, "profile": "remote-full", "auth": {"type": "key", "hash": hash_key("local-" + name)}}
                      for name in ("one", "two")]}}
    path = root / ".brain/config.yaml"
    path.write_text(dump_mapping_text(raw))
    credentials_dir = tmp_path / "credentials"
    private_files.create_dir(credentials_dir)
    registry = CredentialRegistry(credentials_dir)
    resource, generation = str(uuid4()), str(uuid4())
    credentials = {}
    for name in ("one", "two"):
        credential = RemoteCredential.generate(resource, EntrySurface.MCP)
        _, binding = config.authenticate_operator_binding("local-" + name, raw)
        registry.issue(credential, binding)
        credentials[name] = credential
    private_parent = tmp_path / generation
    private_files.create_dir(private_parent)
    resolver = RemoteAuthorisationResolver(vault_root=root, resource_id=resource,
        service_generation=generation, catalogue=catalogue, credentials=registry)
    manager = RemoteOwners(resolver=resolver, private_parent=private_parent,
                          **getattr(request, "param", {}))
    def open_owner(name="one"):
        return manager.open(bearer=credentials[name].bearer, surface=EntrySurface.MCP)
    @contextmanager
    def reserve(opened, command="vault.read-file", *, name="one", bearer=None):
        with manager.reserve(owner_id=opened.owner_id, live_proof=opened.live_proof,
                bearer=credentials[name].bearer if bearer is None else bearer,
                surface=EntrySurface.MCP, command_id=command) as reservation:
            yield reservation
    def close_owner(opened, name="one"):
        return manager.close(owner_id=opened.owner_id, live_proof=opened.live_proof,
            bearer=credentials[name].bearer, surface=EntrySurface.MCP)
    def issue_cli(name="one"):
        credential = RemoteCredential.generate(resource, EntrySurface.CLI)
        _, binding = config.authenticate_operator_binding("local-" + name, raw)
        registry.issue(credential, binding)
        return credential
    yield SimpleNamespace(root=root, raw=raw, path=path, resource=resource, generation=generation,
        resolver=resolver, manager=manager, credentials=credentials, parent=private_parent,
        registry=registry, open=open_owner, reserve=reserve, close=close_owner,
        issue_cli=issue_cli, tmp=tmp_path)
    manager.stop()
    manager.drain_idle(limit=128)
    # Tests of honest cleanup failure deliberately retain evidence. Remove only
    # their captured fixture-owned exact paths; never scan other temp owners.
    for entry in tuple(manager._owners.values()):
        entry.authority.owner.close(lock_timeout=1)
        shutil.rmtree(entry.authority.owner.private_directory, ignore_errors=True)
    for entry in tuple(manager._cleanup.values()):
        entry.owner.close(lock_timeout=1)
        shutil.rmtree(entry.owner.private_directory, ignore_errors=True)



@pytest.fixture
def service_host(hosted):
    directory = hosted.tmp / "service-journal"
    private_files.create_dir(directory)
    journal = RemoteOperationJournal(directory, hosted.resource, hosted.generation)
    service = RemoteService(resolver=hosted.resolver, owners=hosted.manager, journal=journal)
    note = hosted.root / "README.md"
    note.write_text("# Service fixture\n")
    def request(operation, opened=None, payload=None, *, name="one", surface=EntrySurface.MCP,
                bearer=None, recovery_proof=None):
        authority = RequestAuthority(hosted.resource,
            hosted.credentials[name].bearer if bearer is None else bearer, surface,
            None if opened is None else opened.owner_id,
            None if opened is None else opened.live_proof, recovery_proof)
        return DecodedRequest(operation, authority, payload)
    def invocation(sequence=1, *, marker="exactly-once\n", command="document.write-body", arguments=None):
        if arguments is None:
            from _portable.vault_files import read_vault_file
            source = read_vault_file(hosted.root, note.name)
            arguments = {"document": {"resource": "file", "reference": note.name},
                "expected_revision": source.revision, "operation": "append",
                "content": {"source": "inline", "content": marker}}
        entry = service._entries[command]
        return InvocationRequest.create(sequence, command_contract(entry), arguments)
    yield SimpleNamespace(service=service, journal=journal, hosted=hosted, note=note,
                          request=request, invocation=invocation)
    # Every test releases its own barriers in finally BEFORE this real join.
    service.stop()
    assert service.wait_workers(5), "service fixture left a real worker blocked"
    with service._lock:
        calls = tuple(service._calls)
    for call in calls:
        call.detach()
    service.shutdown_executors()
    journal.close()


def service_receive(service, request):
    call = service.submit(request)
    try:
        reply = call._reply.result(timeout=5)
        assert reply is not None
        if reply.status != 200:
            return decode_refusal(request.operation, reply.status, reply.body)
        return decode_response(request.operation, reply.body)
    finally:
        call.sent()


def service_wait_accepted(call):
    with call._service._changed:
        assert call._service._changed.wait_for(
            lambda: call._record is not None or call._worker_done, timeout=3)
        assert call._record is not None
        return call._record
