"""One-shot remote CLI/provenance tests; actual worker and shared client."""
import asyncio
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "cli"))
from _remote_cli_worker import prepare_remote_call, execute_one_shot, PreflightError, _write_line
from _local_cli.remote_execution import (
    RemoteRecoverySelector, RemoteExecutionError, decode_process_output, MAX_PROCESS_BYTES,
)
from _bootstrap import private_files
from _common._yaml import dump_mapping_text
from _bootstrap.application_envelope import validate_application_envelope
from _bootstrap.connection_reference import ConnectionReference
from brain_connection import ConnectionProfile, EntrySurface, RemoteClient, write_credential
from brain_connection._recovery_records import RecoveryRecords
from _command_interface.remote_contracts import command_contract
from _command_interface.remote_http import RemoteHTTPApplication
from connection_test_support import TestAuthority, http_native_tls
from remote_test_support import hosted, service_host


def install_client(tmp_path, profile, credential):
    config_root, state_root = tmp_path / "config", tmp_path / "state"
    for root in (config_root, state_root):
        private_files.create_dir(root)
        private_files.create_dir(root / "brain")
        private_files.create_dir(root / "brain/connections")
    reference = ConnectionReference(str(uuid4()), config_root, state_root)
    private_files.create_secret(reference.profile_path, profile.to_json().encode())
    private_files.create_dir(reference.private_directory)
    private_files.create_dir(reference.private_directory / "recovery")
    write_credential(reference.private_directory / "cli.credential.json", credential)
    return reference


def test_installed_metadata_preflight_refuses_unsupported_routes_without_open():
    for command, payload, expected in (
        ("permission.set-profile", {}, "unsupported_launcher"),
        ("not-installed.command", {}, "unknown_command"),
        ("workspace.register", {}, "unsupported_locality"),
        ("result.read", {"result_id": "selected"}, "holder_required"),
    ):
        with pytest.raises(PreflightError) as caught:
            prepare_remote_call(command, payload)
        assert caught.value.code == expected
    for command, args, owner, intent in (
        ("document.write-body", {}, str(uuid4()), str(uuid4())),
        ("invocation.read", {"invocation_id": "conflicting-business-selector"}, str(uuid4()), str(uuid4())),
        ("invocation.read", {}, None, str(uuid4())),
    ):
        with pytest.raises(PreflightError) as caught:
            prepare_remote_call(command, args, result_owner_record_id=owner, intent_record_id=intent)
        assert caught.value.code == "invalid_recovery"


def test_shared_retained_origin_and_real_projection_flags():
    from _bootstrap.result_metadata import retained_invocation_digest
    source = {"schema": "brain.command-result/1", "command": "document.write-body", "command_version": 1,
        "status": "error", "warnings": [], "result": None,
        "error": {"code": "conflict", "message": "source failed"},
        "delivery": {"result_id": "stored", "originating_invocation_digest": retained_invocation_digest("original")}}
    validate_application_envelope(source, "result.read", 0, command_version=3,
                                  invocation_id="original", is_error=False)
    with pytest.raises(RuntimeError):
        validate_application_envelope(source, "result.read", 0, command_version=3,
                                      invocation_id="different", is_error=False)
    with pytest.raises(RuntimeError):
        validate_application_envelope(source, "result.read", 0, result_id="wrong", is_error=False)
    with pytest.raises(RuntimeError):
        validate_application_envelope(source, "result.read", 0, result_id="stored", is_error=True)


def test_managed_entry_does_not_relabel_internal_execution_type_error(tmp_path, monkeypatch):
    import _remote_cli_worker as worker
    async def broken(*_args, **_kwargs):
        raise TypeError("internal execution invariant")
    monkeypatch.setattr(worker, "execute_one_shot", broken)
    packet = {"connection_id": str(uuid4()), "configuration_root": str(tmp_path / "config"),
        "private_state_root": str(tmp_path / "state"), "profile_fingerprint": "sha256:" + "1" * 64,
        "command_id": "vault.read-config", "arguments": {}, "dry_run": False,
        "operation_id": None, "result_owner_record_id": None, "intent_record_id": None}
    with pytest.raises(TypeError, match="internal execution invariant"):
        worker.main(stream=io.StringIO(), input_stream=io.StringIO(json.dumps(packet)))


@pytest.mark.parametrize("crash_after_invoke", [False, True])
def test_actual_cli_worker_known_command_and_lost_child_recover_without_replay(
        service_host, tmp_path, crash_after_invoke):
    fixture = service_host
    authority = TestAuthority.create()
    # A permitted business call does not need discovery or session.start grants.
    restricted = deepcopy(fixture.hosted.raw)
    restricted["vault"]["profiles"]["remote-full"]["allow"] = [name for name in
        restricted["vault"]["profiles"]["remote-full"]["allow"]
        if name not in {"command.list", "command.describe", "session.start"}]
    fixture.hosted.path.write_text(dump_mapping_text(restricted))
    receiver, routes = None, []
    async def app(scope, receive, send):
        routes.append(scope["raw_path"])
        await receiver(scope, receive, send)
    def app_for_port(port):
        nonlocal receiver
        receiver = RemoteHTTPApplication(fixture.service,
            profile=ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        return app
    async def run():
        async with http_native_tls(tmp_path, app, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "generated-ca",
                                        authority.pem, authority.fingerprint)
            reference = install_client(tmp_path, profile, fixture.hosted.issue_cli())
            invocation = fixture.invocation()
            if crash_after_invoke:
                # A fixture-only child runs the actual worker/client. It dies
                # after the real TLS INVOKE response, before final projection.
                code = r'''
import asyncio, json, os, sys
from pathlib import Path
root=Path(sys.argv[1]); sys.path[:0]=[str(root/'cli'),str(root/'src/brain-core/scripts')]
from _remote_cli_worker import prepare_remote_call,execute_one_shot
from _bootstrap.connection_reference import ConnectionReference
from brain_connection import RemoteClient
from brain_connection._protocol import ConnectionOperation as Op
value=json.loads(sys.stdin.read()); reference=ConnectionReference(value['id'],Path(value['config']),Path(value['state']))
native=RemoteClient._wire
async def crash(self,operation,*args,**kwargs):
    result=await native(self,operation,*args,**kwargs)
    if operation is Op.INVOKE: os._exit(27)
    return result
RemoteClient._wire=crash
prepared=prepare_remote_call('document.write-body',value['arguments'])
asyncio.run(execute_one_shot(reference,value['fingerprint'],prepared,stream=sys.stdout))
'''
                request = {"id": reference.connection_id, "config": str(reference.configuration_root),
                    "state": str(reference.private_state_root), "fingerprint": profile.fingerprint,
                    "arguments": invocation.arguments}
                completed = await asyncio.to_thread(subprocess.run,
                    [sys.executable, "-I", "-c", code, str(REPO)], input=json.dumps(request),
                    capture_output=True, text=True, timeout=15)
                with pytest.raises(RemoteExecutionError) as lost:
                    decode_process_output(completed.stdout, command_id="document.write-body",
                        selector=RemoteRecoverySelector(reference.connection_id, profile.fingerprint),
                        exit_code=completed.returncode, stderr=completed.stderr)
                selected = lost.value.selector
                assert selected.owner_record_id and selected.intent_record_id
            else:
                stream = io.StringIO()
                prepared = prepare_remote_call("document.write-body", invocation.arguments)
                final = await execute_one_shot(reference, profile.fingerprint, prepared, stream=stream)
                _write_line(stream, final, limit=MAX_PROCESS_BYTES)
                selected, closing, result = decode_process_output(stream.getvalue(), command_id="document.write-body",
                    selector=RemoteRecoverySelector(reference.connection_id, profile.fingerprint))
                assert closing == "closed" and not result["is_error"] and result["exit_code"] == 0
            records = RecoveryRecords(reference.private_directory / "recovery")
            original_owner = records.select_owner(selected.owner_record_id, resource_id=profile.resource_id,
                                                   surface=EntrySurface.CLI)
            original_intent = records.select_intent(selected.intent_record_id, owner=original_owner)
            assert original_intent.command_id == "document.write-body"
            assert fixture.note.read_text().count("exactly-once") == 1
            assert routes.count(b"/brain/v1/invocations") == 1
            # Explicit private STATUS through a fresh actual CLI owner, no INVOKE.
            stream = io.StringIO()
            prepared = prepare_remote_call("invocation.read", {}, result_owner_record_id=original_owner.record_id,
                                           intent_record_id=original_intent.record_id)
            final = await execute_one_shot(reference, profile.fingerprint, prepared, stream=stream,
                result_owner_record_id=original_owner.record_id, intent_record_id=original_intent.record_id)
            assert final["projection"]["command_id"] == "invocation.read"
            assert final["projection"]["envelope"]["result"]["outcome"]["receipt"]["state"] == "committed"
            assert routes.count(b"/brain/v1/invocations") == 1
            assert fixture.note.read_text().count("exactly-once") == 1
            accepted = records.select_acceptance(original_intent.record_id, owner=original_owner)
            navigation = prepare_remote_call("result.read", {"invocation_id": accepted.invocation_id},
                result_owner_record_id=original_owner.record_id)
            recovered = await execute_one_shot(reference, profile.fingerprint, navigation, stream=io.StringIO(),
                result_owner_record_id=original_owner.record_id)
            assert recovered["projection"]["command_id"] == "result.read"
            assert recovered["projection"]["envelope"]["command"] == "document.write-body"
            assert not recovered["projection"]["is_error"] and recovered["projection"]["exit_code"] == 0
            assert fixture.note.read_text().count("exactly-once") == 1
    asyncio.run(run())


def test_failed_intent_notice_flush_refuses_before_actual_invoke(service_host, tmp_path):
    fixture, authority = service_host, TestAuthority.create()
    receiver, routes = None, []
    async def app(scope, receive, send):
        routes.append(scope["raw_path"])
        await receiver(scope, receive, send)
    def app_for_port(port):
        nonlocal receiver
        receiver = RemoteHTTPApplication(fixture.service,
            profile=ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        return app
    class FailedIntentFlush(io.StringIO):
        def flush(self):
            if '"kind":"intent"' in self.getvalue():
                raise OSError("fixture private notice flush failed")
            return super().flush()
    async def run():
        async with http_native_tls(tmp_path, app, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "generated-ca",
                                        authority.pem, authority.fingerprint)
            reference = install_client(tmp_path, profile, fixture.hosted.issue_cli())
            prepared = prepare_remote_call("document.write-body", fixture.invocation().arguments)
            result = await execute_one_shot(reference, profile.fingerprint, prepared, stream=FailedIntentFlush())
            assert result["failure"] == "persistence" and result["close_state"] == "closed"
            assert not result["outcome_unknown"]
            assert b"/brain/v1/invocations" not in routes
            assert "exactly-once" not in fixture.note.read_text()
            assert not fixture.hosted.manager._owners
    asyncio.run(run())


@pytest.mark.parametrize("case", ["proof-field", "body-field", "intent-first", "wrong-profile", "empty-owner", "duplicate-owner"])
def test_private_notice_protocol_refuses_extra_authority_bad_provenance_and_order(case):
    base = RemoteRecoverySelector(str(uuid4()), "sha256:" + "a" * 64)
    owner = {"kind": "owner", "connection_id": base.connection_id,
             "profile_fingerprint": base.profile_fingerprint, "owner_record_id": str(uuid4())}
    intent = {**owner, "kind": "intent", "intent_record_id": str(uuid4())}
    values = [owner]
    if case == "proof-field":
        owner["live_proof"] = "must-not-be-accepted"
    elif case == "body-field":
        owner["arguments"] = {"private": "body"}
    elif case == "intent-first":
        values = [intent]
    elif case == "wrong-profile":
        owner["profile_fingerprint"] = "sha256:" + "b" * 64
    elif case == "empty-owner":
        owner["owner_record_id"] = None
    else:
        values = [owner, owner]
    text = "".join(json.dumps(value) + "\n" for value in values)
    with pytest.raises(RemoteExecutionError) as refused:
        decode_process_output(text, command_id="document.write-body", selector=base, exit_code=9)
    assert refused.value.code == "protocol"
    assert refused.value.selector.intent_record_id is None
    assert "must-not-be-accepted" not in str(refused.value) and "body" not in str(refused.value)
