"""Canonical CLI job holders and cleanup of unpublished remote OPEN allocations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, local
from types import SimpleNamespace
from uuid import uuid4
import os
import shutil

import pytest

import config
from brain_connection import EntrySurface, RemoteCredential
from _application.adapter import ApplicationAdapter
from _application.registry import current_application_catalogue, current_request_resolver
from _application.results import Ok
from _bootstrap import private_files
from _bootstrap.consent_owner import ConsentOwner
from _bootstrap.consent_state import StoreClosedError
from _bootstrap.owner_attachment import OwnerAttachment
from _command_interface.direct import (CliJobResultSelection, DirectContextComposer,
    DirectContextError, InvalidResultSession)
from _command_interface import remote_owners
from _command_interface.remote_owners import RemoteOwners, OwnerLifecycleError
from _command_interface.remote_authorisation import RemoteAuthorisationResolver, RemoteAuthorityError
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.result_store import FileResultStore, ResultStoreError
from _common import hash_key
from _common._yaml import dump_mapping_text


@pytest.fixture
def hosted(command_vault_clone, tmp_path):
    tmp_path = tmp_path.resolve()
    root = command_vault_clone.vault_root
    catalogue = current_application_catalogue()
    raw = {'vault': {'profiles': {
        'only-read': {'allow': ['vault.read-file']},
        'full': {'allow': [entry.command_id for entry in catalogue.entries]}},
        'operators': [{'id': name, 'profile': profile,
            'auth': {'type': 'key', 'hash': hash_key('local-' + name)}}
            for name, profile in (('one', 'only-read'), ('two', 'full'))]}}
    (root / '.brain/config.yaml').write_text(dump_mapping_text(raw))
    (root / 'README.md').write_text('# Eager holder fixture\n')
    directory = tmp_path / 'credentials'
    private_files.create_dir(directory)
    registry = CredentialRegistry(directory)
    resource, generation = str(uuid4()), str(uuid4())
    credentials = {}
    for name in ('one', 'two'):
        for surface in EntrySurface:
            credential = RemoteCredential.generate(resource, surface)
            _, binding = config.authenticate_operator_binding('local-' + name, raw)
            registry.issue(credential, binding)
            credentials[(name, surface)] = credential
    parent = tmp_path / generation
    private_files.create_dir(parent)
    resolver = RemoteAuthorisationResolver(vault_root=root, resource_id=resource,
        service_generation=generation, catalogue=catalogue, credentials=registry)
    manager = RemoteOwners(resolver=resolver, private_parent=parent)
    def open_owner(name='one', surface=EntrySurface.CLI, **kwargs):
        return manager.open(bearer=credentials[(name, surface)].bearer, surface=surface, **kwargs)
    @contextmanager
    def reserve(opened, command='vault.read-file', *, name='one', surface=EntrySurface.CLI):
        with manager.reserve(owner_id=opened.owner_id, live_proof=opened.live_proof,
                bearer=credentials[(name, surface)].bearer, surface=surface,
                command_id=command) as reservation:
            yield reservation
    def close_owner(opened, name='one', surface=EntrySurface.CLI):
        return manager.close(owner_id=opened.owner_id, live_proof=opened.live_proof,
            bearer=credentials[(name, surface)].bearer, surface=surface)
    def store(name='one'):
        return FileResultStore(root, resource, 'operator:' + name)
    yield SimpleNamespace(root=root, resource=resource, manager=manager, open=open_owner,
                         reserve=reserve, close=close_owner, store=store)
    manager.stop()
    manager.drain_idle(limit=128)
    for item in tuple(manager._cleanup.values()):
        if item.result_selection is not None:
            item.result_selection.discard_unpublished()
        item.owner.close(lock_timeout=1)
        shutil.rmtree(item.owner.private_directory, ignore_errors=True)


def test_cli_open_needs_no_bootstrap_or_discovery_permission(hosted, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail('OPEN executed an application command')
    with monkeypatch.context() as patch:
        patch.setattr(ApplicationAdapter, 'invoke', forbidden)
        opened = hosted.open()
    credential = opened.result_session_credential
    assert isinstance(credential, str) and len(credential) == 64
    assert not opened.result_session_unavailable and credential not in repr(opened)
    hosted.store().authenticate(credential)
    with hosted.reserve(opened) as reservation:
        context = reservation.composer.compose(command_id='vault.read-file')
        assert context.result_delivery.credential is None  # Private inheritance, no reissue.
        result = ApplicationAdapter(reservation.composer.catalogue, current_request_resolver()).invoke(
            context, 'vault.read-file', {'path': 'README.md'})
        assert isinstance(result.result, Ok)
        for command in ('session.start', 'command.list', 'command.describe'):
            with pytest.raises(RemoteAuthorityError):
                reservation.composer.compose(command_id=command)
    assert hosted.close(opened).state == 'closed'
    hosted.store().authenticate(credential)  # Results outlive consent ownership.


def test_existing_holder_new_owner_does_not_reissue_or_adopt_context(hosted):
    first = hosted.open()
    credential = first.result_session_credential
    assert hosted.close(first).state == 'closed'
    second = hosted.open(result_session=credential)
    assert second.owner_id != first.owner_id
    assert second.result_session_credential is None and not second.result_session_unavailable
    with hosted.reserve(second) as reservation:
        context = reservation.composer.compose(command_id='vault.read-file', result_session=credential)
        assert context.authorisation.service.identity.context_id == second.owner_id
        assert context.result_delivery.credential is None
        assert context.authorisation.service.identity.context_id != first.owner_id
    with pytest.raises(ResultStoreError) as caught:
        hosted.open('two', result_session=credential)
    assert caught.value.code == 'invalid_credential'


@pytest.mark.parametrize('credential', ['new', 'not-a-holder', '', 4])
def test_supplied_invalid_holder_never_falls_back_to_allocation(hosted, monkeypatch, credential):
    def forbidden(_self):
        pytest.fail('invalid supplied proof fell back to a new namespace')
    with monkeypatch.context() as patch:
        patch.setattr(FileResultStore, 'issue', forbidden)
        with pytest.raises((InvalidResultSession, ResultStoreError)):
            hosted.open(result_session=credential)
    assert not hosted.manager._owners and hosted.manager.wait_drained(0)


@pytest.mark.parametrize('code', ['capacity_exceeded', 'storage_busy'])
def test_only_new_allocation_refusal_can_leave_diagnostics_owner(hosted, monkeypatch, code):
    def unavailable(_self):
        raise ResultStoreError(code, 'Fixture allocation refusal.')
    with monkeypatch.context() as patch:
        patch.setattr(FileResultStore, 'issue', unavailable)
        opened = hosted.open('two')
        assert opened.result_session_credential is None and opened.result_session_unavailable
        with hosted.reserve(opened, 'runtime.status', name='two') as reservation:
            context = reservation.composer.compose(command_id='runtime.status')
            assert context.result_delivery is None


@pytest.mark.parametrize('code', ['unsafe_path', 'scope_mismatch', 'storage_error', 'unavailable'])
def test_unknown_or_unsafe_storage_failure_is_not_diagnostic_degradation(hosted, monkeypatch, code):
    def unavailable(_self):
        raise ResultStoreError(code, 'Fixture hard failure.')
    with monkeypatch.context() as patch:
        patch.setattr(FileResultStore, 'issue', unavailable)
        with pytest.raises(ResultStoreError) as caught:
            hosted.open()
        assert caught.value.code == code
    assert hosted.manager.wait_drained(0)


def test_unpublished_open_revokes_only_own_new_namespace(hosted, monkeypatch):
    issued = []
    native_issue = FileResultStore.issue
    def tracked(store):
        credential = native_issue(store)
        issued.append(credential)
        return credential
    def fail_publication():
        raise RuntimeError('Fixture failure before manager publication')
    with monkeypatch.context() as patch:
        patch.setattr(FileResultStore, 'issue', tracked)
        patch.setattr(remote_owners, 'generate_secret', fail_publication)
        with pytest.raises(RuntimeError, match='before manager publication'):
            hosted.open()
    assert len(issued) == 1 and hosted.manager.wait_drained(0)
    with pytest.raises(ResultStoreError):
        hosted.store().authenticate(issued[0])
    existing = hosted.store()
    known = existing.issue()
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, 'generate_secret', fail_publication)
        with pytest.raises(RuntimeError, match='before manager publication'):
            hosted.open(result_session=known)
    hosted.store().authenticate(known)  # Supplied holder is never rollback-owned.


def test_mcp_open_and_default_namespace_semantics_remain_unchanged(hosted, monkeypatch):
    def forbidden(_self):
        pytest.fail('MCP OPEN allocated a result namespace')
    with monkeypatch.context() as patch:
        patch.setattr(FileResultStore, 'issue', forbidden)
        opened = hosted.open('two', EntrySurface.MCP)
    assert opened.result_session_credential is None and not opened.result_session_unavailable
    with hosted.reserve(opened, 'session.start', name='two', surface=EntrySurface.MCP) as reservation:
        explicit = reservation.composer.compose(command_id='session.start', result_session='new')
        one = reservation.composer.compose(command_id='vault.read-file')
        two = reservation.composer.compose(command_id='vault.read-file')
        assert explicit.result_delivery.credential
        assert one.result_delivery.credential != two.result_delivery.credential
        assert one.result_delivery.credential and two.result_delivery.credential


@pytest.mark.skipif(os.name != 'posix', reason='Existing local CLI jobs require descriptor inheritance')
def test_local_cli_job_keeps_implicit_suppression_and_explicit_new_conflict(hosted, monkeypatch):
    owner = ConsentOwner(hosted.root, lock_timeout=1)
    composer = DirectContextComposer(vault_root=hosted.root, operator_key='local-two',
        owner_attachment=OwnerAttachment.for_job(owner), owner_initialisation_allowed=True)
    try:
        import _command_interface.result_store as store_module
        def forbidden(*_args, **_kwargs):
            pytest.fail('navigation allocated storage without an inherited holder')
        with monkeypatch.context() as patch:
            patch.setattr(store_module, 'FileResultStore', forbidden)
            with pytest.raises(InvalidResultSession):
                composer.compose(command_id='result.read')
        first = composer.compose(command_id='vault.read-file')
        assert first.result_delivery.credential is None
        navigation = composer.compose(command_id='result.read')
        assert navigation.result_delivery.credential is None
        with pytest.raises(InvalidResultSession):
            composer.compose(command_id='session.start', result_session='new')
        first.result_delivery.store.revoke(first.result_delivery.owner)
        with pytest.raises(InvalidResultSession):
            composer.compose(command_id='vault.read-file')
    finally:
        composer.close()
        owner.close(lock_timeout=1)


@pytest.fixture
def job(tmp_path):
    root = tmp_path / 'brain'
    root.mkdir()
    resource = str(uuid4())
    owner = ConsentOwner(root, lock_timeout=1)
    def selection():
        return CliJobResultSelection(vault_root=root, brain_id=resource,
                                    principal='operator:one', owner_store=owner.store)
    yield SimpleNamespace(root=root, resource=resource, owner=owner, selection=selection)
    owner.close(lock_timeout=1)


def test_real_filesystem_cas_winner_revokes_only_new_loser(job, monkeypatch):
    first_reads = Barrier(2)
    thread = local()
    snapshot = job.owner.store.snapshot
    issued = []
    native_issue = FileResultStore.issue
    def synchronized(keys):
        value = snapshot(keys)
        if not getattr(thread, 'seen', False):
            thread.seen = True
            first_reads.wait(timeout=3)
        return value
    def track(store):
        credential = native_issue(store)
        issued.append(credential)
        return credential
    with monkeypatch.context() as patch:
        patch.setattr(job.owner.store, 'snapshot', synchronized)
        patch.setattr(FileResultStore, 'issue', track)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(job.selection().select, None) for _ in range(2)]
            selected = [future.result(timeout=5) for future in futures]
    assert len(issued) == 2
    assert selected[0].credential == selected[1].credential
    assert sorted(item.created for item in selected) == [False, True]
    store = FileResultStore(job.root, job.resource, 'operator:one')
    store.authenticate(selected[0].credential)
    loser = next(credential for credential in issued if credential != selected[0].credential)
    with pytest.raises(ResultStoreError):
        store.authenticate(loser)


@pytest.mark.parametrize('failure', ['no-winner', 'refused-cas'])
def test_unbound_candidate_has_identified_cleanup_on_cas_failure(job, monkeypatch, failure):
    selection = job.selection()
    def reject(*_args):
        if failure == 'refused-cas':
            raise StoreClosedError('Fixture CAS unavailable')
        return False
    with monkeypatch.context() as patch:
        patch.setattr(job.owner.store, 'compare_exchange', reject)
        with pytest.raises(DirectContextError if failure == 'no-winner' else StoreClosedError):
            selection.select(None)
    candidate = selection.credential
    if failure == 'refused-cas':
        assert selection.cleanup_required
        selection.discard_unpublished()  # Unpublished OPEN's actual rollback owner.
    assert not selection.cleanup_required
    with pytest.raises(ResultStoreError):
        FileResultStore(job.root, job.resource, 'operator:one').authenticate(candidate)


@pytest.mark.parametrize('point', ['partial-mkdir', 'accounting-exit'])
def test_issue_cleans_real_namespace_even_before_credential_return(job, monkeypatch, point):
    store = FileResultStore(job.root, job.resource, 'operator:one')
    created = []
    mkdir = store._mkdir
    transaction = store._accounting.transaction
    armed = [True]
    def tracked(path):
        mkdir(path)
        if path.parent == store._directory:
            created.append(path)
            if point == 'partial-mkdir':
                raise OSError('Fixture mkdir failed after actual creation')
    @contextmanager
    def failed_exit_once():
        with transaction():
            yield
        if point == 'accounting-exit' and armed[0]:
            armed[0] = False
            raise OSError('Fixture accounting exit failed after real writes')
    with monkeypatch.context() as patch:
        patch.setattr(store, '_mkdir', tracked)
        patch.setattr(store._accounting, 'transaction', failed_exit_once)
        with pytest.raises(ResultStoreError):
            store.issue()
    # These physical assertions reproduce the pre-patch leak independently of
    # any new custody field: old issue's mkdir/context-exit scopes miss them.
    assert created and all(not path.exists() for path in created)
    assert not store.has_pending_session_cleanup


def test_tombstone_failure_keeps_exact_custody_until_retry(job, monkeypatch):
    selection = job.selection().select(None)
    store, credential = selection.store, selection.credential
    remove = store._remove
    def fail_tombstone(path):
        if path.name.startswith('.revoked-'):
            raise OSError('Fixture tombstone removal failed')
        return remove(path)
    with monkeypatch.context() as patch:
        patch.setattr(store, '_remove', fail_tombstone)
        with pytest.raises(ResultStoreError):
            selection.discard_unpublished()
        assert selection.cleanup_required and store.has_pending_session_cleanup
    tombstones = tuple(path for path in store._directory.iterdir() if path.name.startswith('.revoked-'))
    assert tombstones and all(path.exists() for path in tombstones)
    selection.discard_unpublished()
    assert not selection.cleanup_required
    assert all(not path.exists() for path in tombstones)
    with pytest.raises(ResultStoreError):
        FileResultStore(job.root, job.resource, 'operator:one').authenticate(credential)


def test_failed_issue_cleanup_retains_manager_capacity_and_physical_evidence(hosted, monkeypatch):
    mkdir = FileResultStore._mkdir
    remove = FileResultStore._remove
    created = []
    def fail_after_create(store, path):
        mkdir(store, path)
        if path.parent == store._directory:
            created.append(path)
            raise OSError('Fixture allocation failed after mkdir')
    def fail_removal(store, path):
        if path.parent == store._directory:
            raise OSError('Fixture own namespace cleanup unavailable')
        return remove(store, path)
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, '_MAX_PRINCIPAL_OWNERS', 1)
        patch.setattr(FileResultStore, '_mkdir', fail_after_create)
        patch.setattr(FileResultStore, '_remove', fail_removal)
        with pytest.raises(ResultStoreError):
            hosted.open()
        assert created and any(path.exists() for path in created)
        assert len(hosted.manager._cleanup) == 1 and not hosted.manager.wait_drained(0)
        record = next(iter(hosted.manager._cleanup.values()))
        assert record.result_selection is not None and record.result_selection.cleanup_required
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open()
        assert caught.value.code == 'capacity'
    record.result_selection.discard_unpublished()
    assert all(not path.exists() for path in created)
    # Physical cleanup alone is not lifecycle acknowledgement: the retained
    # failure record still prevents a false drained/success declaration.
    assert not hosted.manager.wait_drained(0)


def test_normal_multi_issue_and_revoke_contract_is_preserved(job):
    store = FileResultStore(job.root, job.resource, 'operator:one')
    one, two = store.issue(), store.issue()
    first, second = store.authenticate(one), store.authenticate(two)
    store.revoke(first)
    with pytest.raises(ResultStoreError) as caught:
        store.authenticate(one)
    assert caught.value.code == 'invalid_credential'
    store.authenticate(two)
    store.revoke(second)
    with pytest.raises(ResultStoreError) as caught:
        store.revoke(second)
    assert caught.value.code == 'invalid_credential'


def test_colliding_issuance_does_not_adopt_or_remove_existing_namespace(job, monkeypatch):
    import _command_interface.result_store as store_module
    store = FileResultStore(job.root, job.resource, 'operator:one')
    existing = store.issue()
    owner = store.authenticate(existing)
    ticket = store.admit(owner, 'test.read', 'already-published')
    store.publish(owner, ticket, {'content': 'existing result'}, {})
    token_hex = store_module.secrets.token_hex
    def collision(size):
        return existing if size == 32 else token_hex(size)
    with monkeypatch.context() as patch:
        patch.setattr(store_module.secrets, 'token_hex', collision)
        with pytest.raises(ResultStoreError):
            store.issue()
    assert store.load(owner, ticket['result_id'])['envelope'] == {'content': 'existing result'}
    assert not store.has_pending_session_cleanup


def test_setup_rollback_refuses_a_namespace_that_has_source_tickets(job):
    selection = job.selection().select(None)
    owner = selection.store.authenticate(selection.credential)
    ticket = selection.store.admit(owner, 'test.read', 'source-already-entered')
    selection.store.publish(owner, ticket, {'content': 'retained source result'}, {})
    with pytest.raises(ResultStoreError) as caught:
        selection.discard_unpublished()
    assert caught.value.code == 'invalid_input'
    assert selection.store.load(owner, ticket['result_id'])['envelope'] == {'content': 'retained source result'}
    selection.store.revoke(owner)  # Ordinary explicit revocation still supports used namespaces.


def test_manager_publication_failure_rolls_back_eager_namespace(hosted, monkeypatch):
    issued = []
    native_issue = FileResultStore.issue
    def track(store):
        credential = native_issue(store)
        issued.append(credential)
        return credential
    class RejectPublication(dict):
        def __setitem__(self, key, value):
            raise RuntimeError('Fixture manager publication failed')
    with monkeypatch.context() as patch:
        patch.setattr(hosted.manager, '_owners', RejectPublication())
        patch.setattr(FileResultStore, 'issue', track)
        with pytest.raises(RuntimeError, match='manager publication failed'):
            hosted.open()
    assert issued and hosted.manager.wait_drained(0)
    with pytest.raises(ResultStoreError):
        hosted.store().authenticate(issued[0])
