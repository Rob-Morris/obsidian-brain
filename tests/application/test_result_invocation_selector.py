"""Holder-scoped result recovery by exact originating invocation."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import json
import hashlib
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from command_application import context_for
from _application.adapter import ApplicationAdapter
from _application.delivery_failure import DeliveryFailure
from _application.projection import minimal_request_payload, request_schema
from _application.registry import current_application_catalogue, current_request_resolver
from _application.result.read import ResultReadRequest, decode
from _application.result_navigation import build_view
from _application.results import Ok
from _command_interface.result_delivery import ResultDeliverySession
from _command_interface.result_store import FileResultStore, ResultStoreError
from brain_mcp._command_adapter import _tool_result


def origin_digest(value):
    return 'sha256:' + hashlib.sha256(value.encode('utf-8')).hexdigest()


@pytest.fixture
def retained(tmp_path):
    root = tmp_path / 'Brain'
    root.mkdir()
    store = FileResultStore(root, 'brain', 'reader')
    credential = store.issue()
    session = ResultDeliverySession(store, credential)
    context = SimpleNamespace(authorisation=SimpleNamespace(service=SimpleNamespace(
        check_result_delivery=lambda *args: None)))
    def publish(invocation='original', command='test.read', payload=None):
        envelope = {'schema': 'brain.command-result/1', 'command': command,
            'command_version': 1, 'status': 'ok', 'warnings': [],
            'result': {'content': ''.join(f'line {i}\n' for i in range(1000))} if payload is None else payload}
        view = build_view(envelope)
        key = session._view_key(view.unit, view.page_size)
        ticket = store.admit(session.owner, command, invocation)
        result_id = store.publish(session.owner, ticket, envelope,
            {'command_id': command, 'default_view': key})
        session._save(result_id, key, view, None)
        return result_id
    return SimpleNamespace(root=root, store=store, credential=credential, session=session,
        context=context, publish=publish)


@pytest.mark.parametrize('payload', [
    {}, {'result_id': None}, {'invocation_id': None},
    {'result_id': 'a' * 64, 'invocation_id': 'original'},
    {'result_id': ''}, {'result_id': False}, {'invocation_id': ''},
    {'invocation_id': False},
    {'invocation_id': 'x' * 1025}, {'invocation_id': '\ud800'},
])
def test_invalid_selectors_refuse_before_delivery_io(command_vault_clone, payload):
    def forbidden(*_args, **_kwargs):
        pytest.fail('invalid selector reached result delivery')
    context = replace(context_for(command_vault_clone.vault_root),
                      result_delivery=SimpleNamespace(read=forbidden))
    result = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        context, 'result.read', payload)
    assert result.is_error and result.structured_content['error']['code'] == 'invalid_request'


def test_python_positional_parameters_and_explicit_minimal_example_remain_valid():
    result_id = 'a' * 64
    request = ResultReadRequest(result_id, 2, 'cursor', 64, 'lines', 'all', '@outcome', 12)
    assert (request.result_id, request.page, request.continuation, request.page_size,
            request.page_unit, request.max_pages, request.detail, request.anchor) == (
            result_id, 2, 'cursor', 64, 'lines', 'all', '@outcome', 12)
    assert request.invocation_id is None
    assert decode({'invocation_id': 'original'}).invocation_id == 'original'
    example = minimal_request_payload(ResultReadRequest)
    assert decode(example).result_id == result_id
    schema = request_schema(ResultReadRequest)
    assert 'invocation_id' in schema['properties']
    assert ResultReadRequest.COMMAND_VERSION == 3


def test_holder_resumes_by_exact_invocation_then_legacy_id_and_cursor(retained):
    result_id = retained.publish()
    resumed = ResultDeliverySession(FileResultStore(retained.root, 'brain', 'reader'), retained.credential)
    first = resumed.read(retained.context, ResultReadRequest(invocation_id='original'))
    assert first['delivery']['result_id'] == result_id
    assert first['delivery']['originating_invocation_digest'] == origin_digest('original')
    legacy = resumed.read(retained.context, ResultReadRequest(result_id))
    assert first['result'] == legacy['result']
    token = first['delivery']['continuation']
    assert token
    following = resumed.read(retained.context,
        ResultReadRequest(invocation_id='original', continuation=token))
    assert following['delivery']['result_id'] == result_id
    assert following['delivery']['page'] > first['delivery']['page']


@pytest.mark.parametrize('state', ['missing', 'pending', 'superseded', 'cleared', 'ambiguous'])
def test_nonpublished_or_nonunique_invocation_is_unavailable(retained, state):
    if state == 'pending':
        retained.store.admit(retained.session.owner, 'test.read', 'original')
    elif state != 'missing':
        retained.publish()
        if state == 'superseded':
            retained.store.admit(retained.session.owner, 'test.read', 'newer')
        elif state == 'cleared':
            retained.store.clear(retained.session.owner)
        else:
            retained.publish(command='test.other')  # Same ID across two slots is ambiguous.
    with pytest.raises(DeliveryFailure) as caught:
        retained.session.read(retained.context, ResultReadRequest(invocation_id='original'))
    assert caught.value.reason == 'result_unavailable'
    assert 'do not replay' in caught.value.message


def test_wrong_holder_and_principal_do_not_resolve_known_invocation(retained):
    retained.publish()
    other_holder = ResultDeliverySession(retained.store, retained.store.issue())
    with pytest.raises(DeliveryFailure):
        other_holder.read(retained.context, ResultReadRequest(invocation_id='original'))
    foreign = FileResultStore(retained.root, 'brain', 'another-principal')
    with pytest.raises(ResultStoreError) as caught:
        ResultDeliverySession(foreign, retained.credential)
    assert caught.value.code == 'invalid_credential'


def test_lookup_uses_only_holder_slots_not_bodies_or_namespace_inventory(retained, monkeypatch):
    expected = retained.publish()
    def forbidden(*_args, **_kwargs):
        pytest.fail('locator lookup opened a body or scanned other namespaces')
    monkeypatch.setattr(retained.store, 'load', forbidden)
    monkeypatch.setattr(retained.store, 'metadata', forbidden)
    assert retained.store.result_id_for_invocation(retained.session.owner, 'original') == expected


def test_supersession_after_resolution_never_reads_replacement(retained, monkeypatch):
    retained.publish()
    resolved, release = Event(), Event()
    locate = retained.store.result_id_for_invocation
    def paused(*args):
        result_id = locate(*args)
        resolved.set()
        if not release.wait(5):
            raise RuntimeError('fixture locator was not released')
        return result_id
    monkeypatch.setattr(retained.store, 'result_id_for_invocation', paused)
    with ThreadPoolExecutor(max_workers=1) as workers:
        reading = workers.submit(retained.session.read, retained.context,
                                 ResultReadRequest(invocation_id='original'))
        try:
            assert resolved.wait(3)
            retained.publish(invocation='replacement', payload={'content': 'replacement private body'})
        finally:
            release.set()
        with pytest.raises(DeliveryFailure):
            reading.result(timeout=5)


def test_invocation_selector_does_not_rebind_foreign_continuation(retained):
    first = retained.publish(invocation='one', command='test.one')
    frame = retained.session.read(retained.context, ResultReadRequest(first))
    retained.publish(invocation='two', command='test.two')
    with pytest.raises(ValueError, match='Continuation is invalid'):
        retained.session.read(retained.context,
            ResultReadRequest(invocation_id='two', continuation=frame['delivery']['continuation']))


def test_unresolved_navigation_failure_never_labels_invocation_as_result_id(command_vault_clone):
    base = context_for(command_vault_clone.vault_root)
    store = FileResultStore(base.selected_brain.vault_root, base.selected_brain.brain_id,
                            base.authorisation.service.identity.principal)
    session = ResultDeliverySession(store, store.issue())
    projection = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        replace(base, result_delivery=session), 'result.read', {'invocation_id': 'missing-original'})
    envelope = projection.structured_content
    assert projection.is_error and envelope['command'] == 'result.read'
    assert envelope['command_version'] == 3
    assert envelope['delivery'].get('result_id') is None
    assert 'missing-original' not in str(_tool_result(projection))
    assert envelope['error']['effects'] == 'none'


def test_custom_port_can_refuse_new_selector_without_fabricating_locator(command_vault_clone):
    def unavailable(_context, request):
        assert request.result_id is None and request.invocation_id == 'known-invocation'
        raise DeliveryFailure('result_unavailable', 'This port cannot resolve the invocation selector.')
    base = replace(context_for(command_vault_clone.vault_root),
                   result_delivery=SimpleNamespace(read=unavailable, credential=None))
    projection = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        base, 'result.read', {'invocation_id': 'known-invocation'})
    assert projection.is_error
    assert projection.structured_content['delivery'].get('result_id') is None


@pytest.mark.parametrize('disclosure', ['ordinary', 'source-revoked', 'different-exceptional-owner'])
def test_real_lost_read_response_known_holder_preserves_source_disclosure(
        command_vault_clone, monkeypatch, disclosure):
    root = command_vault_clone.vault_root
    target = 'Designs/project~command-fixture/Command Fixture Design.md'
    secret = 'known-holder-lost-response-source-body'
    (root / target).write_text((root / target).read_text() + '\n' + secret)
    catalogue = current_application_catalogue()
    original = next(entry for entry in catalogue.entries if entry.command_id == 'artefact.read')
    calls = []
    def source(context, request):
        calls.append(request)
        return original.executor(context, request)
    catalogue = replace(catalogue, entries=tuple(replace(entry, executor=source,
        output_owner_bound=disclosure == 'different-exceptional-owner') if entry is original else entry
        for entry in catalogue.entries))
    origin = 'lost-read-' + uuid4().hex
    base = context_for(root, profile='operator', catalogue=catalogue, invocation_id=origin)
    store = FileResultStore(root, base.selected_brain.brain_id, base.authorisation.service.identity.principal)
    credential = store.issue()  # Client knows holder BEFORE originating call.
    adapter = ApplicationAdapter(catalogue, current_request_resolver())
    result = adapter.invoke(replace(base, result_delivery=ResultDeliverySession(store, credential)),
                            'artefact.read', {'reference': target})
    assert isinstance(result.result, Ok)
    del result  # Lost response: retain neither projection nor its result ID.
    if disclosure == 'source-revoked':
        base.authorisation.service.reduce(commands=('artefact.read',))
    elif disclosure == 'different-exceptional-owner':
        base = context_for(root, profile='operator', catalogue=catalogue)
    navigation = replace(base, invocation_id='recover-' + uuid4().hex,
                         result_delivery=ResultDeliverySession(store, credential))
    recovered = adapter.invoke(navigation, 'result.read', {'invocation_id': origin})
    assert len(calls) == 1  # Recovery never reran the originating read here.
    if disclosure == 'ordinary':
        assert recovered.structured_content['command'] == 'artefact.read'
        assert secret in str(recovered.structured_content['result'])
        assert recovered.structured_content['delivery']['result_id']
    else:
        assert recovered.is_error
        assert secret not in str(recovered.structured_content)


def test_current_result_read_permission_still_denies_before_selector_lookup(command_vault_clone):
    def forbidden(*_args, **_kwargs):
        pytest.fail('denied result.read reached delivery')
    base = context_for(command_vault_clone.vault_root, allowed_commands={'command.list', 'command.describe'})
    result = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        replace(base, result_delivery=SimpleNamespace(read=forbidden)),
        'result.read', {'invocation_id': 'original'})
    assert result.is_error and result.structured_content['error']['code'] == 'authority_denied'


def test_public_composer_unicode_control_origin_can_recover_lost_output(command_vault_clone):
    from brain_application.local import LocalContextComposer

    composer = LocalContextComposer(vault_root=command_vault_clone.vault_root)
    try:
        initial = composer.compose(command_id='session.start', result_session='new')
        credential = initial.result_delivery.credential
        origin = '😀' * 128
        source = composer.compose(command_id='command.list', invocation_id=origin,
                                  result_session=credential)
        adapter = ApplicationAdapter(composer.catalogue, current_request_resolver())
        projection = adapter.invoke(source, 'command.list', {'page_size': 1})
        assert isinstance(projection.result, Ok)
        del projection
        current = composer.compose(command_id='result.read', result_session=credential)
        recovered = adapter.invoke(current, 'result.read', {'invocation_id': origin})
        assert not recovered.is_error
        assert recovered.structured_content['command'] == 'command.list'
    finally:
        composer.close()


def test_cli_source_envelope_validation_accepts_only_verified_selected_invocation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'cli'))
    from _local_cli.execution import validate_application_envelope
    envelope = {'schema': 'brain.command-result/1', 'command': 'test.read', 'command_version': 1,
        'status': 'ok', 'result': {'content': 'retained body'},
        'delivery': {'result_id': 'a' * 64, 'originating_invocation_digest': origin_digest('original')}}
    validate_application_envelope(envelope, 'result.read', 0, command_version=3,
                                  invocation_id='original')
    # Legacy result-ID navigation needs no newly added provenance field.
    legacy = {**envelope, 'delivery': {'result_id': 'a' * 64}}
    validate_application_envelope(legacy, 'result.read', 0, command_version=3, result_id='a' * 64)
    for delivery in ({'result_id': 'a' * 64},
                     {'result_id': 'a' * 64, 'originating_invocation_digest': origin_digest('different')},
                     {'originating_invocation_digest': origin_digest('original')}):
        with pytest.raises(RuntimeError, match='retained result identity changed'):
            validate_application_envelope({**envelope, 'delivery': delivery}, 'result.read', 0,
                                          command_version=3, invocation_id='original')
    with pytest.raises(RuntimeError, match='retained result identity changed'):
        validate_application_envelope(envelope, 'result.read', 0, command_version=3,
                                      result_id='a' * 64, invocation_id='original')
    for invalid in (False, '', 'x' * 1025, '\ud800'):
        with pytest.raises(RuntimeError, match='retained result identity changed'):
            validate_application_envelope(envelope, 'result.read', 0, command_version=3,
                                          invocation_id=invalid)


@pytest.mark.parametrize('origin', ['x' * 1024, '\x00' * 1024, '😀' * 256, '\\' * 1024, ' ' * 1024],
                         ids=['ascii', 'control', 'unicode', 'escape', 'spaces'])
def test_invocation_provenance_fits_actual_mcp_response_budgets(retained, origin):
    from brain_mcp._result_content import result_text_wire, tool_result_fits

    retained.publish(invocation=origin, payload={'content': '\x00\\"雪' * 4000})
    frame = retained.session.read(retained.context, ResultReadRequest(invocation_id=origin))
    assert frame['delivery']['originating_invocation_digest'] == origin_digest(origin)
    assert 'originating_invocation_id' not in frame['delivery']
    assert tool_result_fits({'structuredContent': frame,
        'content': result_text_wire('result.read: ok', frame), 'isError': False})


@pytest.mark.parametrize('route', ['execution', 'discovery'])
def test_real_selected_brain_cli_recovers_lost_response_by_invocation(
        command_vault_clone, tmp_path, monkeypatch, route):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'cli'))
    from _bootstrap import private_files
    from _command_interface.direct import DirectContextComposer
    from _common._venv import run_managed
    from _local_cli import main
    from _local_cli.discovery import ComposedCommandEntry
    from _local_cli.execution import ApplicationProcessInvoker, SelectedBrainProcess

    root = command_vault_clone.vault_root
    catalogue = current_application_catalogue()
    origin = 'lost-cli-' + uuid4().hex
    composer = DirectContextComposer(vault_root=root, catalogue=catalogue)
    try:
        initial = composer.compose(command_id='session.start', result_session='new')
        credential = initial.result_delivery.credential
        assert credential
        session_file = tmp_path / 'private-holder'
        private_files.create_secret(session_file, credential.encode())
        context = composer.compose(command_id='artefact.read', invocation_id=origin,
                                   result_session=credential)
        projection = ApplicationAdapter(catalogue, current_request_resolver()).invoke(
            context, 'artefact.read', {'reference': 'Designs/project~command-fixture/Command Fixture Design.md'})
        assert isinstance(projection.result, Ok)
        expected = projection.structured_content['result']
        del projection

        if route == 'execution':
            def runner(argv, *, role, **options):
                # Supply only the private-holder transport fixture. The real
                # child command, store and CLI envelope validator still execute.
                return run_managed([*argv, '--result-session-file', str(session_file)],
                    role=role, timeout=15, **options)
            entry = ComposedCommandEntry('application', catalogue.schema, catalogue.fingerprint,
                'result.read', ResultReadRequest.COMMAND_VERSION, 'Read retained output.', {})
            recovered = ApplicationProcessInvoker(SelectedBrainProcess(root, Path(sys.executable).resolve()),
                runner).invoke(entry, {'invocation_id': origin}).structured_content
        else:
            monkeypatch.setattr(main, 'command_python', lambda *_args: Path(sys.executable).resolve())
            managed = main.managed_command
            def bounded_command(*args, **kwargs):
                child = managed(*args, **kwargs)
                return SimpleNamespace(run=lambda **options: child.run(timeout=15, **options))
            monkeypatch.setattr(main, 'managed_command', bounded_command)
            selected = SimpleNamespace(vault_root=root,
                command_script=root / '.brain-core/scripts/command.py', workspace=None)
            recovered = main._invoke_application(selected, 'result.read', {'invocation_id': origin},
                SimpleNamespace(operator_key=None), dependency_tier='portable',
                result_session_file=str(session_file))
        assert recovered['command'] == 'artefact.read'
        assert recovered['result'] == expected
        assert recovered['delivery']['originating_invocation_digest'] == origin_digest(origin)
        assert recovered['delivery']['result_id']
        assert credential not in json.dumps(recovered)
    finally:
        composer.close()
