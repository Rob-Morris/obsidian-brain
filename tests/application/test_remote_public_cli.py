"""Actual installed CLI → verified managed runtime → native TLS/service routes.

No client vault, forged sentinel, mocked runtime probe or direct worker call is
used. Scope is the public one-shot route, not remote session supervision.
"""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "cli") not in sys.path:
    sys.path.insert(0, str(REPO / "cli"))
from _distribution import install_from_source
from _bootstrap import private_files
from _bootstrap.connection_reference import ConnectionReference
from brain_connection import ConnectionProfile, EntrySurface, write_credential
from brain_connection._recovery_records import RecoveryRecords
from _command_interface.remote_http import RemoteHTTPApplication
from connection_test_support import TestAuthority, http_native_tls
from remote_test_support import hosted, service_host
from remote_admin_test_support import administration

RUNTIME_FIXTURE = REPO / "tests/fixtures/installed_client_runtime.py"


@pytest.fixture
def installed_client(tmp_path, monkeypatch):
    client = tmp_path / "isolated client"
    client.mkdir()
    home = client / "home"
    home.mkdir()
    config, state = home / ".config", home / ".local/state"
    for root in (config, state):
        root.mkdir(parents=True)
        private_files.create_dir(root / "brain")
        private_files.create_dir(root / "brain/connections")
    # install_from_source's registration/approval lock must target the isolated
    # client home, as its real installed process will; no host policy is touched.
    with monkeypatch.context() as setup:
        setup.setenv("HOME", str(home))
        setup.setenv("USERPROFILE", str(home))
        setup.setenv("XDG_CONFIG_HOME", str(config))
        installed = install_from_source(REPO,
            client / "prefix/bin" / ("brain.cmd" if os.name == "nt" else "brain"),
            bootstrap_python=Path(sys.executable))
    outside = client / "outside"
    outside.mkdir()
    workspace = client / "workspace"
    (workspace / ".brain/local").mkdir(parents=True)
    (workspace / ".brain/local/workspace.yaml").write_text(
        "schema_version: 1\nbrain: remote\nslug: remote-project\n")
    environment = {key: os.environ[key] for key in (
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TMP", "TEMP", "TMPDIR") if key in os.environ}
    environment.update({"HOME": str(home), "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(config), "XDG_STATE_HOME": str(state),
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.defpath,
        "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
    runtime = subprocess.run([sys.executable, "-I", str(RUNTIME_FIXTURE), str(installed.distribution_root)],
        env=environment, cwd=outside, capture_output=True, text=True, timeout=60)
    assert runtime.returncode == 0, runtime.stdout[-4000:] + runtime.stderr[-4000:]
    managed = Path(runtime.stdout.strip())
    assert managed.is_file() and managed.parent.parent.is_relative_to(home / ".brain/venvs")
    return SimpleNamespace(root=client, home=home, config=config, state=state, outside=outside,
        workspace=workspace, environment=environment, installed=installed, managed=managed)


def install_reference(client, profile, credential):
    reference = ConnectionReference(str(uuid4()), client.config, client.state)
    private_files.create_secret(reference.profile_path, profile.to_json().encode())
    private_files.create_dir(reference.private_directory)
    private_files.create_dir(reference.private_directory / "recovery")
    write_credential(reference.private_directory / "cli.credential.json", credential)
    # The independent connection.import command is not under test. This fixed
    # explicit fixture installs the canonical registry/default formats.
    (client.config / "brain/vaults").write_text(
        "# brain registry v2\nremote\tremote\t" + reference.registry_value + "\n")
    (client.config / "brain/default").write_text("remote\n")
    return reference


async def invoke(client, *argv, cwd=None, environment=None):
    result = await asyncio.to_thread(subprocess.run,
        [str(client.installed.cli_binary), *argv], cwd=cwd or client.outside,
        env=client.environment if environment is None else environment,
        capture_output=True, text=True, timeout=45)
    # Keep any unexpected failure bounded without hiding private stdout which
    # is an explicitly requested application result in this isolated fixture.
    assert len(result.stdout.encode()) < 2 * 1024 * 1024
    return result


def success(result):
    assert result.returncode == 0, result.stderr[-4000:] + result.stdout[-4000:]
    return json.loads(result.stdout)


def selector(result):
    owner = re.search(r"owner-record:([0-9a-f-]{36})", result.stderr)
    intent = re.search(r"intent:([0-9a-f-]{36})", result.stderr)
    assert owner and intent, result.stderr[-4000:]
    return owner.group(1), intent.group(1)


def no_client_vault(client):
    # The installed CLI ships an installer template; it is not a selected client vault.
    assert set(client.root.rglob(".brain-core")) == {
        client.installed.distribution_root / "template-vault/.brain-core"}
    assert not (client.outside / ".brain").exists()
    assert not (client.home / ".brain/config.yaml").exists()


def test_public_connection_import_check_use_and_remove_through_installed_helper(
        installed_client, service_host, tmp_path):
    client, fixture = installed_client, service_host
    authority = TestAuthority.create()
    paths = []
    def app_for_port(port):
        receiver = RemoteHTTPApplication(fixture.service, profile=ConnectionProfile(
            fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        async def app(scope, receive, send):
            paths.append(scope["raw_path"])
            await receiver(scope, receive, send)
        return app
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "generated-ca",
                authority.pem, authority.fingerprint)
            connection_id = str(uuid4())
            reference = ConnectionReference(connection_id, client.config, client.state)
            exported = client.outside / "exported-profile.json"
            exported.write_text(profile.to_json())
            secrets = client.outside / "private-export"
            private_files.create_dir(secrets)
            credential = fixture.hosted.issue_cli()
            write_credential(secrets / "cli.json", credential)
            import_request = {"connection_id": connection_id, "brain_id": "remote",
                "profile_file": str(exported), "expected_fingerprint": profile.fingerprint,
                "cli_credential_file": str(secrets / "cli.json")}
            imported = success(await invoke(client, "connection", "import", "--json", "--request-json", json.dumps(import_request)))
            assert imported["command"] == "connection.import"
            assert imported["result"]["profile_created"] and imported["result"]["registry_changed"]
            assert paths == [] and reference.profile_path.exists()
            assert reference.credential_path(EntrySurface.CLI).exists()
            assert not (client.config / "brain/default").exists()
            plain = success(await invoke(client, "connection", "check", "--json", "--request-json",
                json.dumps({"connection_id": connection_id})))
            assert plain["result"]["tls_resource_verified"] and not plain["result"]["read_verified"]
            assert paths == [b"/brain/v1/resource"]
            checked = success(await invoke(client, "connection", "check", "--json", "--request-json",
                json.dumps({"connection_id": connection_id, "authenticated_surface": "cli", "verify_no_grant_denial": True})))
            assert checked["result"]["read_verified"] and checked["result"]["no_grant_denial_verified"]
            assert checked["result"]["close_state"] == "closed"
            selected = success(await invoke(client, "set-default", "--json", "--request-json", '{"brain_id":"remote"}'))
            assert selected["command"] == "brain.set-default"
            read = await invoke(client, "vault", "read-file", "--json", "--request-json", '{"path":"README.md"}')
            assert success(read)["command"] == "vault.read-file"
            owner_id, _intent_id = selector(read)
            records = RecoveryRecords(reference.recovery_directory)
            assert records.select_owner(owner_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)
            unknown = reference.private_directory / "operator-evidence.txt"
            unknown.write_text("preserve")
            removal_request = json.dumps({"connection_id": connection_id})
            removed = success(await invoke(client, "connection", "remove", "--json", "--request-json", removal_request))
            assert removed["result"]["remote_owner_closure_verified"] and removed["result"]["default_cleared"]
            assert removed["result"]["profile_removed"] and removed["result"]["recovery_preserved"]
            assert not reference.profile_path.exists() and not reference.credential_path(EntrySurface.CLI).exists()
            assert unknown.read_text() == "preserve" and reference.recovery_directory.exists()
            assert not (client.config / "brain/default").exists()
            before = len(paths)
            repeated = success(await invoke(client, "connection", "remove", "--json", "--request-json", removal_request))
            assert not repeated["result"]["profile_removed"] and not repeated["result"]["remote_owner_closure_verified"]
            assert len(paths) == before
            assert not fixture.hosted.manager._owners
            for result in (imported, plain, checked, removed, repeated):
                assert credential.secret not in json.dumps(result)
            no_client_vault(client)
    asyncio.run(run())


def test_public_installed_explicit_workspace_default_discovery_and_uncertain_write_recovery(
        installed_client, service_host, tmp_path):
    client, fixture = installed_client, service_host
    authority = TestAuthority.create()
    routes = []
    receiver = None
    lose_next_invocation = False
    async def app(scope, receive, send):
        nonlocal lose_next_invocation
        routes.append(scope["raw_path"])
        lose = scope["raw_path"] == b"/brain/v1/invocations" and lose_next_invocation
        if lose:
            lose_next_invocation = False
            async def lost_projection(message):
                # The actual canonical service completes/journals the business
                # effect. Only this fixture's transport projection is lost.
                if message["type"] == "http.response.start":
                    headers = [(key, value) for key, value in message.get("headers", []) if key.lower() != b"content-length"]
                    await send({**message, "headers": [*headers, (b"content-length", b"1")]})
                elif message["type"] == "http.response.body":
                    await send({**message, "body": b"{", "more_body": False})
            await receiver(scope, receive, lost_projection)
        else:
            await receiver(scope, receive, send)
    def app_for_port(port):
        nonlocal receiver
        receiver = RemoteHTTPApplication(fixture.service,
            profile=ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
        return app
    async def run():
        nonlocal lose_next_invocation
        async with http_native_tls(tmp_path, app, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "generated-ca",
                authority.pem, authority.fingerprint)
            credential = fixture.hosted.issue_cli()
            reference = install_reference(client, profile, credential)
            # Every selection is a real fresh installed process and owner;
            # neither workspace metadata nor default selection makes a vault.
            selections = ((["--brain", "remote"], client.outside),
                (["--workspace", str(client.workspace)], client.outside), ([], client.outside))
            for arguments, cwd in selections:
                read = await invoke(client, *arguments, "vault", "read-file", "--json",
                    "--request-json", '{"path":"README.md"}', cwd=cwd)
                body = success(read)
                assert body["command"] == "vault.read-file" and body["status"] == "ok"
                assert "Service fixture" in body["result"]["content"]
                selector(read)
            assert b"/brain/v1/catalogue" not in routes
            assert routes.count(b"/brain/v1/invocations") == 3
            # Known business calls do not require discovery. Actual composed
            # public discovery subsequently uses installed remote schemas.
            listed = success(await invoke(client, "--brain", "remote", "command", "list",
                "--owner", "application", "--query", "vault.read-file", "--page-size", "2", "--json"))
            assert listed["schema"] == "brain.local-command-list/2"
            assert any(value["command_id"] == "vault.read-file" for value in listed["entries"])
            assert listed["connection_owner_record_id"]
            described = success(await invoke(client, "--brain", "remote", "command", "describe",
                "document.write-body", "--owner", "application", "--json"))
            assert described["schema"] == "brain.local-command-description/1"
            assert described["command_id"] == "document.write-body"
            detail = described.get("payload")
            if detail is not None:
                # Canonical description carries request_schema_json, which
                # bounded delivery may preserve as a detail reference.
                schema = detail["request_schema_json"]
                if isinstance(schema, str):
                    assert json.loads(schema)["type"] == "object"
                else:
                    assert isinstance(schema, dict) and "detail_reference" in schema
            else:
                assert described["delivery"]["availability"] == "unavailable"
                assert described["delivery"]["result_id"]
            assert described["connection_owner_record_id"]
            lose_next_invocation = True
            mutation = fixture.invocation(marker="public-cli-exactly-once\n")
            lost = await invoke(client, "--brain", "remote", "document", "write-body", "--json",
                "--request-json", json.dumps(mutation.arguments))
            assert lost.returncode != 0 and lost.stdout == ""
            owner_id, intent_id = selector(lost)
            assert fixture.note.read_text().count("public-cli-exactly-once") == 1
            before = routes.count(b"/brain/v1/invocations")
            inspected = success(await invoke(client, "--brain", "remote", "invocation", "read", "--json",
                "--connection-owner", owner_id, "--connection-intent", intent_id))
            assert inspected["command"] == "invocation.read"
            assert inspected["result"]["outcome"]["receipt"]["state"] == "committed"
            assert routes.count(b"/brain/v1/invocations") == before
            records = RecoveryRecords(reference.private_directory / "recovery")
            owner = records.select_owner(owner_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)
            intent = records.select_intent(intent_id, owner=owner)
            accepted = records.select_acceptance(intent.record_id, owner=owner)
            source = success(await invoke(client, "--brain", "remote", "result", "read", "--json",
                "--connection-owner", owner_id, "--request-json", json.dumps({"invocation_id": accepted.invocation_id})))
            assert source["command"] == "document.write-body" and source["status"] == "ok"
            assert fixture.note.read_text().count("public-cli-exactly-once") == 1
            # A second source is an actual domain conflict. Navigation keeps
            # the original error body but retains navigation's successful exit.
            conflict_args = {**fixture.invocation().arguments, "expected_revision": "sha256:" + "0" * 64}
            failed = await invoke(client, "--brain", "remote", "document", "write-body", "--json",
                "--request-json", json.dumps(conflict_args))
            assert failed.returncode != 0 and json.loads(failed.stdout)["status"] == "error"
            failed_owner_id, failed_intent_id = selector(failed)
            failed_owner = records.select_owner(failed_owner_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)
            failed_intent = records.select_intent(failed_intent_id, owner=failed_owner)
            failed_accepted = records.select_acceptance(failed_intent.record_id, owner=failed_owner)
            original_error = success(await invoke(client, "--brain", "remote", "result", "read", "--json",
                "--connection-owner", failed_owner_id,
                "--request-json", json.dumps({"invocation_id": failed_accepted.invocation_id})))
            assert original_error["command"] == "document.write-body" and original_error["status"] == "error"
            assert original_error["error"]["code"] == "conflict"
            assert fixture.note.read_text().count("public-cli-exactly-once") == 1
            assert not fixture.hosted.manager._owners
            no_client_vault(client)
            for output in (lost, failed):
                assert credential.secret not in output.stderr + output.stdout
                assert credential.bearer not in output.stderr + output.stdout
    asyncio.run(run())


def test_public_installed_refusals_stop_before_any_open_business_io_or_fallback(
        installed_client, service_host, tmp_path):
    client, fixture = installed_client, service_host
    authority = TestAuthority.create()
    routes = []
    receiver = None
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
            credential = fixture.hosted.issue_cli()
            reference = install_reference(client, profile, credential)
            read = ["vault", "read-file", "--json", "--request-json", '{"path":"README.md"}']
            program_ran = client.outside / "unexpected-supervised-program"
            matrix = (
                ["--vault", profile.endpoint, *read],
                ["--vault", reference.registry_value, *read],
                ["--brain", "missing-alias", *read],
                ["--brain", "remote", "session", "run", "--", sys.executable, "-c",
                 "from pathlib import Path;Path(" + repr(str(program_ran)) + ").write_text('ran')"],
                ["--brain", "remote", "workspace", "register", "--request-json", "{}"],
                ["--brain", "remote", "--operator-key", "private-local-key", *read],
                ["--brain", "remote", "--result-session-file", str(client.outside / "not-a-local-holder"), *read],
                ["--brain", "remote", "result", "read", "--json", "--request-json", '{"result_id":"not-ambient"}'],
                ["--brain", "remote", "--connection-owner", str(uuid4()), "--connection-intent", str(uuid4()), *read],
                ["--brain", "remote", "invocation", "read", "--json", "--connection-owner", str(uuid4()),
                 "--connection-intent", str(uuid4())],
                ["--brain", "remote", "not-installed", "command", "--json"],
                ["version", "--connection-owner", str(uuid4())],
            )
            original_note = fixture.note.read_bytes()
            for arguments in matrix:
                refused = await invoke(client, *arguments)
                assert refused.returncode != 0, (arguments, refused.stdout)
                assert "private-local-key" not in refused.stdout + refused.stderr
                assert routes == [], (arguments, routes, refused.stderr)
                assert not fixture.hosted.manager._owners
                assert fixture.note.read_bytes() == original_note and not program_ran.exists()
            private_credential = reference.private_directory / "cli.credential.json"
            saved_credential = private_credential.with_name("held.credential.json")
            private_credential.rename(saved_credential)
            try:
                refused = await invoke(client, "--brain", "remote", *read)
                assert refused.returncode != 0 and routes == []
            finally:
                saved_credential.rename(private_credential)
            # A damaged/missing selected profile is never a URL-as-local-Path
            # or local-default fallback, and cannot reach RESOURCE/OPEN.
            saved_profile = reference.profile_path.read_bytes()
            reference.profile_path.write_bytes(b'{"endpoint":"http://public.invalid"}')
            try:
                refused = await invoke(client, "--brain", "remote", *read)
                assert refused.returncode != 0 and routes == []
            finally:
                reference.profile_path.write_bytes(saved_profile)
            held_profile = reference.profile_path.with_suffix(".held")
            reference.profile_path.rename(held_profile)
            try:
                refused = await invoke(client, "--brain", "remote", *read)
                assert refused.returncode != 0 and routes == []
            finally:
                held_profile.rename(reference.profile_path)
            # Remove the only real verified runtime from canonical discovery.
            # No fake sentinel/probe is used; ordinary startup must refuse.
            runtime_root = client.managed.parent.parent
            held_runtime = client.home / ".brain/held-client-runtime"
            runtime_root.rename(held_runtime)
            try:
                refused = await invoke(client, "--brain", "remote", *read)
                assert refused.returncode != 0 and routes == []
            finally:
                held_runtime.rename(runtime_root)
            # Old opaque remote registry rows cannot be adopted as endpoints.
            registry = client.config / "brain/vaults"
            saved_registry = registry.read_text()
            registry.write_text("remote\tremote\t" + profile.endpoint + "\n")
            try:
                refused = await invoke(client, "--brain", "remote", *read)
                assert refused.returncode != 0 and routes == []
            finally:
                registry.write_text(saved_registry)
            # Installed-client runtime selection ignores local-vault launcher
            # override before lookup, not merely after preparing child env.
            poisoned = {**client.environment, "BRAIN_VENV_LAUNCHER": "/missing/local-vault-python"}
            accepted = success(await invoke(client, "--brain", "remote", *read, environment=poisoned))
            assert accepted["command"] == "vault.read-file"
            assert routes.count(b"/brain/v1/owners") == 1 and routes.count(b"/brain/v1/invocations") == 1
            assert not fixture.hosted.manager._owners
            no_client_vault(client)
    asyncio.run(run())


def test_installed_host_administration_uses_selected_helper_and_requires_verified_runtime(
        installed_client, administration):
    """Cross the real installed launcher/helper/runtime boundary without systemd."""
    from _common._venv import DEPS_SENTINEL_NAME
    from _command_interface.remote_credentials import CredentialRegistry, RemoteCredentialError
    from brain_connection import read_credential
    client, fixture = installed_client, administration
    root = fixture.hosted.root
    assert (root / '.brain-core/brain_mcp/requirements.txt').read_bytes() == (
        client.installed.distribution_root / 'src/brain-core/brain_mcp/requirements.txt').read_bytes()
    key_file = fixture.parent / 'installed-administrator.key'
    private_files.create_secret(key_file, b'local-one\n')
    output = fixture.parent / 'installed-issued-cli.json'
    common = {'operator_key_file': str(key_file), 'state_directory': str(fixture.directory)}
    captured = []

    async def admin(*words, request, dry_run=False):
        result = await invoke(client, '--vault', str(root), 'remote', *words,
            '--request-json', json.dumps(request), '--json', *(['--dry-run'] if dry_run else []))
        captured.append(result.stdout + result.stderr)
        return result

    async def run():
        checked = success(await admin('check', request=common))
        assert checked['command'] == 'remote.check'
        assert checked['result']['facts']['resource_id'] == fixture.hosted.resource
        assert checked['result']['facts']['certificate_status'] == 'valid'
        issue = {**common, 'operator_id': 'two', 'surface': 'cli', 'output_path': str(output)}
        preview = success(await admin('credential', 'issue', request=issue, dry_run=True))
        assert preview['command'] == 'remote-credential.issue'
        assert preview['result']['kind'] == 'preview' and not output.exists()
        applied = success(await admin('credential', 'issue', request={
            **issue, 'expected_revision': preview['result']['revision']}))
        credential = read_credential(output, resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)
        assert applied['result']['facts']['status'] == 'issued'
        assert applied['result']['facts']['credential_id'] == credential.credential_id
        registry = CredentialRegistry(fixture.directory / 'credentials')
        assert registry.verify(credential.bearer, resource_id=fixture.hosted.resource,
            surface=EntrySurface.CLI).binding.operator_id == 'two'
        revoke = {**common, 'credential_id': credential.credential_id}
        revoke_preview = success(await admin('credential', 'revoke', request=revoke, dry_run=True))
        assert not registry.inspect_registration(credential.credential_id).revoked
        revoked = success(await admin('credential', 'revoke', request={
            **revoke, 'expected_revision': revoke_preview['result']['revision']}))
        assert revoked['command'] == 'remote-credential.revoke'
        assert revoked['result']['facts']['status'] == 'revoked'
        with pytest.raises(RemoteCredentialError) as caught:
            registry.verify(credential.bearer, resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)
        assert caught.value.code == 'revoked' and output.is_file()

        # With readiness withdrawn, runtime refusal precedes even a bad key-file
        # handoff. The helper must not provision or silently use bare Python.
        sentinel = client.managed.parent.parent / DEPS_SENTINEL_NAME
        retained = sentinel.with_name(sentinel.name + '.retained-test-evidence')
        sentinel.rename(retained)
        try:
            unavailable = await admin('check', request={**common,
                'operator_key_file': str(fixture.parent / 'missing-administrator.key')})
            assert unavailable.returncode != 0
            refusal = json.loads(unavailable.stdout)
            assert refusal['error']['code'] == 'capability_unavailable'
            assert not sentinel.exists()
            assert not (fixture.parent / 'missing-administrator.key').exists()
        finally:
            retained.rename(sentinel)
        assert all('local-one' not in text and credential.bearer not in text for text in captured)

    asyncio.run(run())
