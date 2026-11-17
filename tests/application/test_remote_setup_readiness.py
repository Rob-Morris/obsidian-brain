"""Shared self-test integration: actual generated TLS and RemoteHost/CLI client."""
from dataclasses import asdict
import asyncio
import json
import os
from types import SimpleNamespace
from uuid import uuid4
from pathlib import Path
import socket
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / 'cli'
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from _bootstrap import private_files
from _bootstrap.connection_reference import ConnectionReference
from _common._yaml import dump_mapping_text
from _command_interface.remote_certificates import create_generated_authority
from _command_interface.remote_credential_admin import LocalCredentialAdministration
from _command_interface.remote_host import HostConfiguration, initialize_host_state, RemoteHost, _OwnedServer
from _command_interface.remote_setup import LocalRemoteSetup
from _launcher.connection import ConnectionImportRequest, ConnectionCheckRequest
from brain_connection import EntrySurface
from remote_admin_test_support import administration
from remote_test_support import hosted
import _connection_lifecycle_worker as lifecycle


@pytest.mark.parametrize('permitted,failing_lock,revoked', [
    (True, None, False), (False, None, False), (True, 'vault_mutation_lock', False),
    (True, 'administration_lock', False), (True, None, True),
], ids=['ready', 'read-denied-incomplete', 'vault-exit-unknown', 'admin-exit-unknown', 'revoked-credential'])
def test_setup_readiness_uses_actual_generated_tls_read_denial_and_closed_owner(administration, tmp_path, monkeypatch, permitted, failing_lock, revoked):
    if os.geteuid() == 0:
        pytest.skip('managed hosting requires a non-root service account')
    fixture = administration
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg-config'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'xdg-state'))
    monkeypatch.setattr(lifecycle, 'approvals_present', lambda: False)
    if not permitted:
        raw = fixture.hosted.raw
        raw['vault']['profiles']['readiness-denied'] = {'allow': []}
        raw['vault']['operators'][1]['profile'] = 'readiness-denied'
        fixture.hosted.path.write_text(dump_mapping_text(raw))
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.listen(16)
    sock.setblocking(False)
    material = create_generated_authority(fixture.parent / 'readiness-authority', vault_root=fixture.hosted.root,
        resource_id=fixture.hosted.resource, endpoint=f'https://127.0.0.1:{port}/brain', confirmed_names=('127.0.0.1',))
    configuration = HostConfiguration.capture(vault_root=fixture.hosted.root, profile=material.profile,
        bind_address='127.0.0.1', port=port, authority_directory=material.authority_directory,
        certificate_generation=material.generation_id, confirmed_names=('127.0.0.1',))
    directory = fixture.parent / 'readiness-service'
    initialize_host_state(directory, configuration)
    credentials = LocalCredentialAdministration(vault_root=fixture.hosted.root, catalogue=fixture.catalogue)
    token_file = fixture.parent / 'readiness-cli.json'
    issue = credentials.plan_issue(state_directory=directory, operator_key='local-one', operator_id='two',
        surface=EntrySurface.CLI, output_path=token_file)
    issued = credentials.apply_issue(issue, operator_key='local-one', expected_revision=issue.revision)
    if revoked:
        revoke = credentials.plan_revoke(state_directory=directory, operator_key='local-one',
            credential_id=issued.credential_id)
        credentials.apply_revoke(revoke, operator_key='local-one', expected_revision=revoke.revision)
    profile_file = directory / 'profile.json'
    private_files.create_secret(profile_file, material.profile.to_json().encode())
    reference = ConnectionReference.new()
    imported = lifecycle.execute_lifecycle('connection.import', ConnectionImportRequest(
        reference.connection_id, 'setup-readiness', profile_file, material.profile.fingerprint,
        cli_credential_file=token_file), dry_run=False)
    assert imported['status'] == 'ok', imported
    # The Linux account/manager/kernel boundary is modeled explicitly here;
    # certificate, state/companion, actual TLS, service and client checks are real.
    from _command_interface import remote_setup, remote_managed
    from _command_interface.remote_managed import LinuxServiceAccount, render_service_unit, unit_name
    from _application.preparation import canonical_json, content_digest
    from _command_interface.remote_host import _record_bytes
    executable = fixture.parent / 'managed-brain'
    executable.write_text('#!/bin/sh\nexit 0\n')
    executable.chmod(0o755)
    info = executable.stat()
    account = LinuxServiceAccount('brainfixture', os.geteuid(), os.getegid(), 'brainfixture', (os.getegid(),),
        fixture.parent, executable, (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    monkeypatch.setattr(remote_setup, '_linux', lambda: None)
    monkeypatch.setattr(remote_setup, 'inspect_service_account', lambda *_args, **_kwargs: account)
    text = render_service_unit(account, resource_id=material.profile.resource_id,
        state_directory=directory, vault_root=fixture.hosted.root)
    revision = content_digest(text.encode())
    private_files.create_secret(directory / 'installation.json', _record_bytes({
        'schema': 'brain.remote-installation/1', 'resource_id': material.profile.resource_id,
        'vault_root': str(configuration.vault_root), 'root_identity': list(configuration.root_identity),
        'account': account.name, 'account_revision': account.revision, 'executable': str(executable),
        'unit': unit_name(material.profile.resource_id), 'unit_revision': revision}))
    process = {'schema': 'brain.managed-process/1', 'resource_id': material.profile.resource_id,
        'unit': unit_name(material.profile.resource_id), 'uid': os.geteuid(), 'boot_id': str(uuid4()),
        'pid': 1234, 'start_ticks': 42, 'control_group': '/system.slice/' + unit_name(material.profile.resource_id),
        'unit_revision': revision}
    monkeypatch.setattr(remote_managed, 'capture_managed_process', lambda **_kwargs: process)
    def running(record, **_kwargs):
        assert record == process
        return content_digest(canonical_json({'modeled-running-proof': record}))
    monkeypatch.setattr(remote_managed, 'require_running_managed_process', running)
    owner = LocalRemoteSetup(vault_root=fixture.hosted.root, catalogue=fixture.catalogue)
    host = RemoteHost.open(directory, managed_unit=unit_name(material.profile.resource_id))
    async def run():
        server = _OwnedServer(host)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(.01)
            plan = owner.plan_readiness(operator_key='local-one', state_directory=directory,
                connection_id=reference.connection_id)
            assert plan.profile_fingerprint == material.profile.fingerprint
            assert plan.service_generation == host.generation
            assert list(reference.recovery_directory.iterdir()) == []
            if revoked:
                checked = await asyncio.to_thread(lifecycle.execute_lifecycle, 'connection.check',
                    ConnectionCheckRequest(reference.connection_id, authenticated_surface='cli'), dry_run=False)
                assert checked['status'] == 'error' and checked['failure'] == 'authentication', checked
                assert checked['effects'] == []
                result = await asyncio.to_thread(owner.apply_readiness, plan,
                    operator_key='local-one', expected_revision=plan.revision)
                assert result.status == 'incomplete' and result.failure == 'authentication'
                assert not result.outcome_unknown and result.close_state == 'not_open'
                assert not host.owners._owners and not list(reference.recovery_directory.glob('*.json'))
                return
            if failing_lock is not None:
                from _command_interface import remote_setup
                from remote_admin_test_support import fail_after_lock_release
                monkeypatch.setattr(remote_setup, failing_lock,
                    fail_after_lock_release(getattr(remote_setup, failing_lock), after=2))
            if failing_lock is not None:
                from _command_interface.remote_setup import RemoteSetupIncomplete
                with pytest.raises(RemoteSetupIncomplete) as caught:
                    await asyncio.to_thread(owner.apply_readiness, plan,
                        operator_key='local-one', expected_revision=plan.revision)
                assert caught.value.phase == 'readiness-cleanup'
                assert set(caught.value.completed) == {'remote-check-owner', 'connection-recovery',
                    'remote-check-authorisation-reduced'}
                assert not host.owners._owners
                return
            result = await asyncio.to_thread(owner.apply_readiness, plan,
                operator_key='local-one', expected_revision=plan.revision)
            if permitted:
                assert result.status == 'remote-ready'
                assert result.tls_resource_verified and result.read_verified and result.no_grant_denial_verified
                assert result.authenticated_surface == 'cli' and result.close_state == 'closed'
                assert not result.outcome_unknown and result.failure is None
            else:
                assert result.status == 'incomplete' and result.failure == 'permission'
                assert not result.read_verified
                assert not result.no_grant_denial_verified
                assert result.close_state == 'closed'
            assert not host.owners._owners
            if permitted:
                companion = host._generation_directory / 'managed-process.json'
                retained = companion.read_bytes()
                companion.unlink()
                try:
                    with pytest.raises((OSError, ValueError)):
                        owner.plan_readiness(operator_key='local-one', state_directory=directory,
                            connection_id=reference.connection_id)
                finally:
                    private_files.create_secret(companion, retained)
            from brain_connection import read_credential
            credential = read_credential(token_file, resource_id=material.profile.resource_id, surface=EntrySurface.CLI)
            assert credential.bearer not in json.dumps(asdict(result))
            assert 'local-one' not in json.dumps(asdict(result))
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            sock.close()
    try:
        asyncio.run(run())
        assert host._closed
    finally:
        if not host._closed:
            for _attempt in range(130):
                if host.finish(.05):
                    break
            assert host._closed
        sock.close()


def test_readiness_preview_refuses_an_unrelated_explicit_connection_before_network(administration, monkeypatch):
    fixture = administration
    from _bootstrap import connection_installation
    from brain_connection import ConnectionProfile
    from uuid import uuid4
    monkeypatch.setattr(connection_installation, 'load_installed_profile', lambda _reference:
        ConnectionProfile(str(uuid4()), 'https://other.example', 'operator-https'))
    owner = LocalRemoteSetup(vault_root=fixture.hosted.root, catalogue=fixture.catalogue)
    with pytest.raises(ValueError):
        owner.plan_readiness(operator_key='local-one', state_directory=fixture.directory,
            connection_id=str(uuid4()))


@pytest.mark.parametrize('state', ['active', 'activating', 'deactivating', 'failed'])
def test_running_managed_proof_requires_actual_current_unit_process(monkeypatch, state):
    import os
    import pwd
    from uuid import uuid4
    from _command_interface import remote_managed as managed
    if os.geteuid() == 0:
        pytest.skip('managed hosting requires a non-root service account')
    resource = str(uuid4())
    name = managed.unit_name(resource)
    boot = str(uuid4())
    record = {'schema': 'brain.managed-process/1', 'resource_id': resource, 'unit': name,
        'uid': os.geteuid(), 'boot_id': boot, 'pid': 1234, 'start_ticks': 42,
        'control_group': '/system.slice/' + name, 'unit_revision': 'sha256:' + '1' * 64}
    values = {'ActiveState': state, 'MainPID': '1234', 'User': pwd.getpwuid(os.geteuid()).pw_name,
        'ControlGroup': record['control_group'], 'FragmentPath': '/etc/systemd/system/' + name}
    monkeypatch.setattr(managed, '_linux', lambda: None)
    monkeypatch.setattr(managed, '_boot_id', lambda: boot)
    monkeypatch.setattr(managed, '_process_start', lambda _pid: 42)
    monkeypatch.setattr(managed, '_unit_properties', lambda _name: values)
    monkeypatch.setattr(managed, '_require_cgroup_v2_mount', lambda: None)
    monkeypatch.setattr(managed, '_process_cgroups', lambda _pid: ['0::' + record['control_group']])
    monkeypatch.setattr(managed, '_unit_fragment', lambda *_args: record['unit_revision'])
    if state != 'active':
        with pytest.raises(managed.ManagedHostError):
            managed.require_running_managed_process(record, resource_id=resource)
        return
    assert managed.require_running_managed_process(record, resource_id=resource).startswith('sha256:')
    values['MainPID'] = '5678'
    with pytest.raises(managed.ManagedHostError):
        managed.require_running_managed_process(record, resource_id=resource)
    values['MainPID'] = '1234'
    monkeypatch.setattr(managed, '_process_cgroups', lambda _pid: ['0::/other-unit'])
    with pytest.raises(managed.ManagedHostError):
        managed.require_running_managed_process(record, resource_id=resource)
