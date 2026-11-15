"""Public administration seams: real owners, private packets and managed exec."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import io
import json
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / 'cli'
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from _bootstrap import private_files
from _launcher.contracts import Error, ErrorCode, Ok
from _launcher.remote import RemoteCheckRequest, RemoteCredentialIssueRequest, RemoteServeRequest, execute
from remote_admin_test_support import administration
from remote_test_support import hosted
import remote_admin


def test_real_admin_dispatch_preview_apply_uses_private_file_and_exports_no_secret(administration):
    fixture = administration
    key_file = fixture.parent / 'operator.key'
    private_files.create_secret(key_file, b'local-one\n')
    output = fixture.parent / 'issued-cli.json'
    request = {'operator_key_file': str(key_file), 'state_directory': str(fixture.directory),
        'operator_id': 'two', 'surface': 'cli', 'output_path': str(output)}
    preview = remote_admin.dispatch(fixture.hosted.root, 'remote-credential.issue', request, dry_run=True)
    assert not output.exists()
    assert 'local-one' not in json.dumps(preview['plan'])
    applied = remote_admin.dispatch(fixture.hosted.root, 'remote-credential.issue',
        {**request, 'expected_revision': preview['revision']}, dry_run=False)
    assert output.is_file() and applied['kind'] == 'result'
    from brain_connection import EntrySurface
    from brain_connection._credentials import read_credential
    credential = read_credential(output, resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)
    encoded = json.dumps(applied)
    assert credential.bearer not in encoded and 'local-one' not in encoded


def test_private_entry_rejects_duplicate_fields_and_never_echoes_key(administration, monkeypatch):
    from _bootstrap import remote_host_runtime
    monkeypatch.setattr(remote_host_runtime, 'handoff_host_helper', lambda *_args: None)
    raw = b'{"operator_key_file":"SECRET","operator_key_file":"SECRET2"}'
    monkeypatch.setattr(sys, 'stdin', io.TextIOWrapper(io.BytesIO(raw), encoding='utf-8'))
    output = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', output)
    code = remote_admin.run(['--vault', str(administration.hosted.root), '--command', 'remote.check'])
    assert code == 2 and 'SECRET' not in output.getvalue()
    assert json.loads(output.getvalue())['code'] == 'invalid_request'


def test_launcher_private_packet_keeps_key_and_bearer_out_of_argv(tmp_path, monkeypatch):
    from _common import _venv
    from _bootstrap import remote_host_runtime
    helper = tmp_path / '.brain-core/scripts/remote_admin.py'
    helper.parent.mkdir(parents=True)
    helper.write_text('# fixed helper')
    seen = {}
    def run(argv, **options):
        seen.update(argv=argv, **options)
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({
            'status': 'ok', 'kind': 'preview', 'revision': 'abc', 'plan': {'output_path': str(tmp_path / 'token')}}))
    monkeypatch.setattr(_venv, 'run_managed', run)
    monkeypatch.setattr(remote_host_runtime, 'host_environment', lambda: {'HOME': str(tmp_path)})
    context = SimpleNamespace(current_vault=tmp_path, operator_key=None, launcher_python=Path(sys.executable),
        invocation_id='invocation', dry_run=True)
    request = RemoteCredentialIssueRequest(str(tmp_path / 'key'), str(tmp_path / 'state'), 'two', 'cli', str(tmp_path / 'token'))
    result = execute(context, request)
    assert isinstance(result, Ok)
    assert seen['argv'][-1] == '--dry-run'
    assert str(tmp_path / 'key') not in seen['argv']
    assert '--operator-key' not in seen['argv']
    assert json.loads(seen['input'])['operator_key_file'] == str(tmp_path / 'key')
    assert 'BRAIN_OPERATOR_KEY' not in seen['env']


def test_launcher_maps_retained_partial_state_to_canonical_unknown(tmp_path, monkeypatch):
    from _common import _venv
    from _bootstrap import remote_host_runtime
    helper = tmp_path / '.brain-core/scripts/remote_admin.py'
    helper.parent.mkdir(parents=True)
    helper.write_text('# fixed helper')
    monkeypatch.setattr(remote_host_runtime, 'host_environment', lambda: {})
    monkeypatch.setattr(_venv, 'run_managed', lambda *_args, **_kwargs: SimpleNamespace(returncode=3, stderr='', stdout=json.dumps({
        'status': 'unknown', 'phase': 'registration', 'state_directory': str(tmp_path / 'state'),
        'output_path': str(tmp_path / 'token'), 'credential_id': str(uuid4())})))
    context = SimpleNamespace(current_vault=tmp_path, operator_key=None, launcher_python=Path(sys.executable),
        invocation_id='invocation', dry_run=False)
    result = execute(context, RemoteCredentialIssueRequest(str(tmp_path / 'key'), str(tmp_path / 'state'),
        'two', 'cli', str(tmp_path / 'token'), expected_revision='abc'))
    assert isinstance(result, Error) and result.error.code == ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert result.effects == 'unknown' and result.error.details.recovery_paths == (str(tmp_path / 'state'), str(tmp_path / 'token'))


def test_serve_handoff_executes_same_cli_in_selected_runtime_without_spawning(tmp_path, monkeypatch):
    from _bootstrap import remote_host_runtime
    from _common import _venv
    import _remote_host_runtime
    scripts = tmp_path / 'vault/.brain-core/scripts'
    scripts.mkdir(parents=True)
    (tmp_path / 'distribution/cli').mkdir(parents=True)
    root = scripts.parents[1]
    python = tmp_path / 'managed/bin/python'
    monkeypatch.delenv('BRAIN_REMOTE_SERVE_ROOT', raising=False)
    monkeypatch.setattr(remote_host_runtime, 'host_managed_python', lambda _root: python)
    monkeypatch.setattr(remote_host_runtime, 'host_environment', lambda: {})
    seen = {}
    class ExecObserved(Exception): pass
    class Command:
        def exec(self): raise ExecObserved
    def managed(argv, **options):
        seen.update(argv=argv, **options)
        return Command()
    monkeypatch.setattr(_venv, 'managed_command', managed)
    request = RemoteServeRequest(str(tmp_path / 'state'))
    with pytest.raises(ExecObserved):
        _remote_host_runtime.handoff_remote_serve(SimpleNamespace(vault_root=root), request,
            argv=['--vault', str(root), 'remote', 'serve', '--state', request.state_directory],
            distribution_root=tmp_path / 'distribution')
    assert seen['argv'][:4] == [str(python), '-I', '-B', '-c']
    assert seen['env']['BRAIN_REMOTE_SERVE_ROOT'] == str(root)
    assert seen['argv'][-3:] == ['serve', '--state', request.state_directory]


def test_serve_refuses_unverified_runtime_before_optional_host_import(tmp_path, monkeypatch):
    from _bootstrap import remote_host_runtime
    from _launcher import remote
    monkeypatch.setattr(remote.os if hasattr(remote, 'os') else __import__('os'), 'geteuid', lambda: 1000)
    monkeypatch.setattr(remote_host_runtime, 'in_host_managed_runtime', lambda _root: False)
    context = SimpleNamespace(current_vault=tmp_path, operator_key=None, dry_run=False)
    result = execute(context, RemoteServeRequest(str(tmp_path / 'state')))
    assert isinstance(result, Error) and result.error.code == ErrorCode.CAPABILITY_UNAVAILABLE


def test_public_unit_remove_prepares_private_packet_and_never_launches_root(tmp_path, monkeypatch):
    from dataclasses import dataclass
    import os
    from _common import _venv
    from _bootstrap import remote_host_runtime
    from _launcher.remote import RemoteRemoveRequest
    monkeypatch.setattr(os, 'geteuid', lambda: 1000)
    helper = tmp_path / '.brain-core/scripts/remote_admin.py'
    helper.parent.mkdir(parents=True)
    helper.write_text('# fixed helper')
    @dataclass
    class Context:
        current_vault: Path = tmp_path
        operator_key: str | None = None
        launcher_python: Path = Path(sys.executable)
        dry_run: bool = False
        invocation_id: str = 'unit-preparation'
    plan = {'action': 'remove', 'state_directory': str(tmp_path / 'state'),
        'vault_root': str(tmp_path), 'unit': 'brain-remote-fixture.service'}
    calls = []
    def run(argv, **options):
        calls.append(argv)
        assert '--dry-run' in argv and '_remote_unit.py' not in ' '.join(argv)
        packet = json.loads(options['input'])
        assert packet['mode'] == 'unit-preview' and packet['unit_action'] == 'remove'
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({
            'status': 'ok', 'kind': 'unit-plan', 'revision': 'native-plan', 'plan': plan}))
    monkeypatch.setattr(_venv, 'run_managed', run)
    monkeypatch.setattr(remote_host_runtime, 'host_environment', lambda: {})
    result = execute(Context(), RemoteRemoveRequest(str(tmp_path / 'operator.key'), str(tmp_path / 'state')))
    assert isinstance(result, Ok) and result.result.kind == 'privileged-action-required'
    assert result.committed_effects == () and len(calls) == 1
    facts = result.result.facts
    assert facts['private_preview_packet'] == {'mode': 'preview', 'plan': plan,
        'operator_key_file': str(tmp_path / 'operator.key')}
    assert facts['system_installation_required'] and facts['privileged_entry_argv'] is None
    assert facts['private_host_state_retained']


def test_ordinary_root_launcher_refuses_unit_preparation_before_selected_helper(tmp_path, monkeypatch):
    import os
    from _common import _venv
    from _launcher.remote import RemoteRemoveRequest
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    monkeypatch.setattr(_venv, 'run_managed', lambda *_args, **_kwargs: pytest.fail('ordinary root launcher started helper'))
    context = SimpleNamespace(current_vault=tmp_path, operator_key=None)
    result = execute(context, RemoteRemoveRequest(str(tmp_path / 'operator.key'), str(tmp_path / 'state')))
    assert isinstance(result, Error) and result.error.code == ErrorCode.AUTHORITY_DENIED


def test_public_remote_requests_have_valid_discovery_examples_and_json_schemas():
    from _launcher import remote, remote_owner
    from _launcher.projection import minimal_request_payload, request_schema, result_schema, resolve_request
    requests = (remote.RemoteSetupRequest, remote.RemoteCheckRequest, remote.RemoteRemoveRequest,
        remote.RemoteServeRequest, remote.RemoteCredentialIssueRequest, remote.RemoteCredentialRevokeRequest,
        remote_owner.RemoteOwnerListRequest, remote_owner.RemoteOwnerRevokeRequest)
    for request_type in requests:
        payload = minimal_request_payload(request_type)
        assert type(resolve_request(request_type, payload)) is request_type
        assert request_schema(request_type)['type'] == 'object'
        assert result_schema(request_type.RESULT_TYPE)['type'] == 'object'


def test_private_admin_entry_reports_committed_issue_as_unknown_after_lock_cleanup(administration, monkeypatch):
    from _bootstrap import remote_host_runtime
    from _command_interface import remote_credential_admin
    from _command_interface.remote_credentials import CredentialRegistry
    from brain_connection import EntrySurface, read_credential
    from remote_admin_test_support import fail_after_lock_release
    fixture = administration
    key_file, output_path = fixture.parent / "cleanup-operator.key", fixture.parent / "cleanup-issued.json"
    private_files.create_secret(key_file, b"local-one\n")
    request = {"operator_key_file": str(key_file), "state_directory": str(fixture.directory),
        "operator_id": "two", "surface": "cli", "output_path": str(output_path)}
    preview = remote_admin.dispatch(fixture.hosted.root, "remote-credential.issue", request, dry_run=True)
    packet = {**request, "expected_revision": preview["revision"]}
    monkeypatch.setattr(remote_host_runtime, "handoff_host_helper", lambda *_args: None)
    monkeypatch.setattr(remote_credential_admin, "administration_lock",
        fail_after_lock_release(remote_credential_admin.administration_lock))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(packet).encode()), encoding="utf-8"))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    code = remote_admin.run(["--vault", str(fixture.hosted.root), "--command", "remote-credential.issue"])
    value = json.loads(output.getvalue())
    credential = read_credential(output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)
    assert CredentialRegistry(fixture.directory / "credentials").verify(credential.bearer,
        resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)
    assert code == 3 and value["status"] == "unknown" and value["phase"] == "confirmation"
    assert value["credential_id"] == credential.credential_id and value["output_path"] == str(output_path)
    assert credential.bearer not in output.getvalue() and "modelled" not in output.getvalue()


@pytest.mark.parametrize('unknown', [False, True])
def test_readiness_incomplete_never_projects_a_success_exit(tmp_path, monkeypatch, unknown):
    from _common import _venv
    from _bootstrap import remote_host_runtime
    from _launcher.remote import RemoteSetupRequest
    helper = tmp_path / '.brain-core/scripts/remote_admin.py'
    helper.parent.mkdir(parents=True)
    helper.write_text('# fixed helper')
    monkeypatch.setattr(remote_host_runtime, 'host_environment', lambda: {})
    monkeypatch.setattr(_venv, 'run_managed', lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({
        'status': 'ok', 'kind': 'result', 'result': {'status': 'incomplete',
            'outcome_unknown': unknown, 'close_state': 'unconfirmed',
            'completed_effects': ['remote-check-owner', 'connection-recovery']}})))
    context = SimpleNamespace(current_vault=tmp_path, operator_key=None, launcher_python=Path(sys.executable),
        invocation_id='readiness', dry_run=False)
    result = execute(context, RemoteSetupRequest(mode='readiness', operator_key_file=str(tmp_path / 'key'),
        state_directory=str(tmp_path / 'state'), connection_id=str(uuid4()), expected_revision='preview'))
    assert result.status in {'error', 'partial'} and result.status != 'ok'
    if unknown:
        assert result.error.code == ErrorCode.COMMAND_OUTCOME_UNKNOWN and result.effects == 'unknown'
    else:
        assert result.status == 'partial' and len(result.committed_effects) == 2
