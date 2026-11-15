"""Installed remote MCP handoff, pinned trust and local-route separation."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "cli") not in sys.path:
    sys.path.insert(0, str(REPO / "cli"))

from _bootstrap import private_files, workspace_binding
from _bootstrap.connection_installation import (
    ConnectionInstallationError, install_staged_profile,
    installed_profile_fingerprint, load_installed_profile,
)
from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.file_lock import exclusive_file_lock, MutationLockError
from _distribution import install_from_source
from _remote_mcp import HANDOFF_ENV, encode_handoff, decode_handoff
from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential, stage_profile, write_credential
from brain_mcp import remote_stdio
from connection_test_support import TestAuthority, http_native_tls
from remote_test_support import hosted, service_host


def profile_reference(tmp_path, monkeypatch, profile=None):
    config, state = tmp_path / "client-config", tmp_path / "client-state"
    config.mkdir()
    private_files.create_dir(state)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    reference = ConnectionReference.new()
    selected = profile or ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    install_staged_profile(reference, stage_profile(selected.to_json()), brain_id="remote")
    current = state
    for part in ("brain", "connections", reference.connection_id, "recovery"):
        current = current / part
        private_files.create_dir(current)
    return reference, selected


def test_remote_bootstrap_branches_before_local_runtime_and_scrubs_override(tmp_path, monkeypatch):
    import _mcp_stdio
    import _distribution
    import _remote_runtime
    import _bootstrap.runtime

    reference, _ = profile_reference(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["brain", "mcp", "serve"])
    monkeypatch.setenv("BRAIN_VENV_LAUNCHER", "/foreign/interpreter")
    monkeypatch.setenv("BRAIN_VAULT_ROOT", "/foreign/vault")
    monkeypatch.setenv(HANDOFF_ENV, "inherited frame must never be adopted")
    monkeypatch.setattr(_distribution, "verify_distribution", lambda _root: {})
    monkeypatch.setattr(workspace_binding, "_resolve_installed_target", lambda **_kw:
        workspace_binding.RemoteBrainTarget(reference, None, "workspace_binding"))
    def prohibited(*_args, **_kwargs):
        pytest.fail("remote MCP attempted selected-vault runtime/proxy setup")
    monkeypatch.setattr(_bootstrap.runtime, "target_managed_python", prohibited)
    def runtime(_distribution, *, launcher):
        assert "BRAIN_VENV_LAUNCHER" not in os.environ
        return Path(sys.executable)
    monkeypatch.setattr(_remote_runtime, "client_managed_python", runtime)
    launches = []
    if os.name == "nt":
        from _common import _venv
        def run(command, **_options):
            launches.append((command.executable, command.argv, command.env))
            return subprocess.CompletedProcess(command.argv, 0)
        monkeypatch.setattr(_venv.ManagedCommand, "run", run)
    else:
        monkeypatch.setattr(os, "execve", lambda *args: launches.append(args))
    assert _mcp_stdio.serve() == 0
    (executable, argv, environment), = launches
    assert executable == sys.executable and argv[1:3] == ["-I", "-B"]
    assert Path(argv[3]).name == "_remote_mcp.py" and len(argv) == 4
    assert environment["BRAIN_RUNTIME_ROLE"] == "mcp"
    assert "BRAIN_VENV_LAUNCHER" not in environment and "BRAIN_VAULT_ROOT" not in environment
    actual, fingerprint = decode_handoff(environment[HANDOFF_ENV])
    assert actual == reference and fingerprint == installed_profile_fingerprint(reference)
    assert not list(tmp_path.rglob(".brain-core"))


@pytest.mark.parametrize("change", ["unknown", "duplicate", "relative", "alias-root", "oversized"])
def test_closed_frame_refuses_unpinned_or_redirected_selection(tmp_path, monkeypatch, change):
    reference, _ = profile_reference(tmp_path, monkeypatch)
    raw = encode_handoff(reference, installed_profile_fingerprint(reference))
    frame = json.loads(raw)
    if change == "unknown":
        frame["endpoint"] = "https://unselected.example"
    elif change == "duplicate":
        raw = raw[:-1] + ',"connection_id":' + json.dumps(reference.connection_id) + '}'
    elif change == "relative":
        frame["configuration_root"] = "relative"
    elif change == "alias-root":
        redirect = tmp_path / "alias"
        redirect.symlink_to(reference.configuration_root, target_is_directory=True)
        frame["configuration_root"] = str(redirect)
    else:
        frame["private_state_root"] = "/" + "x" * 9000
    if change != "duplicate":
        raw = json.dumps(frame)
    with pytest.raises(ValueError, match="selection"):
        decode_handoff(raw)


def test_pin_and_managed_parse_share_complete_profile_limit_without_optional_import(tmp_path, monkeypatch):
    reference, selected = profile_reference(tmp_path, monkeypatch)
    fingerprint = installed_profile_fingerprint(reference)
    assert load_installed_profile(reference, expected_fingerprint=fingerprint) == selected
    script = (
        "import sys\n"
        "class RejectOptional:\n"
        " def find_spec(self, fullname, path=None, target=None):\n"
        "  if fullname.split('.')[0] in {'mcp','httpx2','cryptography','truststore'}:\n"
        "   raise RuntimeError('optional dependency before handoff')\n"
        "sys.meta_path.insert(0, RejectOptional())\n"
        f"sys.path[:0] = {[str(REPO/'cli'), str(REPO/'src/brain-core/scripts')]!r}\n"
        "from _bootstrap.connection_reference import ConnectionReference\n"
        "from _bootstrap.connection_installation import installed_profile_fingerprint\n"
        f"from pathlib import Path; ref=ConnectionReference({reference.connection_id!r}, Path({str(reference.configuration_root)!r}), Path({str(reference.private_state_root)!r}))\n"
        f"assert installed_profile_fingerprint(ref)=={fingerprint!r}\n"
    )
    completed = subprocess.run([sys.executable, "-I", "-S", "-c", script],
        capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0 and completed.stdout == "", completed.stderr
    from brain_connection._profile import MAX_PROFILE_BYTES
    reference.profile_path.write_bytes(b"x" * (MAX_PROFILE_BYTES + 1))
    with pytest.raises(ConnectionInstallationError):
        installed_profile_fingerprint(reference)
    with pytest.raises(ConnectionInstallationError):
        load_installed_profile(reference)


@pytest.mark.parametrize("change", ["profile", "missing", "redirected-root"])
def test_changed_selection_refuses_before_credential_read_or_open(tmp_path, monkeypatch, change):
    reference, selected = profile_reference(tmp_path, monkeypatch)
    fingerprint = installed_profile_fingerprint(reference)
    if change == "profile":
        replacement = ConnectionProfile(selected.resource_id, "https://changed.example", "operator-https")
        reference.profile_path.write_text(replacement.to_json())
    elif change == "missing":
        reference.profile_path.unlink()
    else:
        original = reference.configuration_root
        moved = original.with_name("old-config")
        original.rename(moved)
        other = tmp_path / "foreign-config"
        shutil.copytree(moved, other)
        original.symlink_to(other, target_is_directory=True)
    def prohibited(*_args, **_kwargs):
        pytest.fail("changed selection reached credentials/remote OPEN")
    monkeypatch.setattr(remote_stdio, "read_credential", prohibited)
    monkeypatch.setattr(remote_stdio, "RemoteClient", prohibited)
    async def run():
        with pytest.raises((ConnectionInstallationError, OSError)):
            await remote_stdio.serve_selected_remote_stdio(reference,
                expected_profile_fingerprint=fingerprint)
    asyncio.run(run())


def test_startup_lock_survives_open_publication_then_releases_before_stdio_admission(tmp_path, monkeypatch):
    from mcp.server import MCPServer
    from brain_connection._recovery_records import RecoveryRecords
    from brain_connection import _transport
    from test_remote_stdio import Peer
    import httpx2

    reference, profile = profile_reference(tmp_path, monkeypatch)
    credential = RemoteCredential.generate(profile.resource_id, EntrySurface.MCP)
    write_credential(reference.private_directory / "mcp.credential.json", credential)
    peer = Peer(profile)
    original = httpx2.AsyncClient
    monkeypatch.setattr(_transport, "AsyncClient", lambda **_options:
        original(transport=httpx2.MockTransport(peer), trust_env=False))
    original_remember = RecoveryRecords.remember_owner
    def remember(records, **fields):
        with pytest.raises(MutationLockError):
            with exclusive_file_lock(reference.private_directory / ".lifecycle.lock",
                    timeout=0, follow_symlinks=False, create_parent=False, single_link=True):
                pytest.fail("startup lock released before durable owner publication")
        return original_remember(records, **fields)
    monkeypatch.setattr(RecoveryRecords, "remember_owner", remember)
    async def serve(server):
        async with server.settings.lifespan(server):
            with exclusive_file_lock(reference.private_directory / ".lifecycle.lock",
                    timeout=0, follow_symlinks=False, create_parent=False, single_link=True):
                pass
            result = await server.call_tool("vault_read-file", {"path": "README.md"})
            assert not result.is_error
    monkeypatch.setattr(MCPServer, "run_stdio_async", serve)
    asyncio.run(remote_stdio.serve_selected_remote_stdio(reference,
        expected_profile_fingerprint=installed_profile_fingerprint(reference)))
    assert len(peer.invocations) == 1 and peer.closed == [peer.opened[0].owner_id]


def test_installed_stable_command_routes_remote_without_local_vault_or_bootstrap_overrides(service_host, tmp_path, monkeypatch):
    fixture = service_host
    home = tmp_path / "client-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    installed = install_from_source(REPO, tmp_path / "installed space/bin" / ("brain.cmd" if os.name == "nt" else "brain"))
    prepared = subprocess.run([sys.executable, "-B", str(REPO / "tests/fixtures/installed_client_runtime.py"),
        str(installed.distribution_root)], capture_output=True, text=True, timeout=90)
    assert prepared.returncode == 0, prepared.stderr
    authority = TestAuthority.create()
    def app_for_port(port):
        from _command_interface.remote_http import RemoteHTTPApplication
        return RemoteHTTPApplication(fixture.service, profile=ConnectionProfile(
            fixture.hosted.resource, f"https://127.0.0.1:{port}/brain", "operator-https"))
    async def run():
        async with http_native_tls(tmp_path, None, authority=authority, app_factory=app_for_port) as (port, _context):
            profile = ConnectionProfile(fixture.hosted.resource, f"https://127.0.0.1:{port}/brain",
                "generated-ca", certificate=authority.pem, ca_fingerprint=authority.fingerprint)
            reference, _ = profile_reference(tmp_path, monkeypatch, profile)
            write_credential(reference.private_directory / "mcp.credential.json", fixture.hosted.credentials["one"])
            project = tmp_path / "client-project"
            binding = project / ".brain/local/workspace.yaml"
            binding.parent.mkdir(parents=True)
            binding.write_text("schema_version: 1\nbrain: remote\nslug: remote-client\n")
            env = {**os.environ, "PATH": "", "PYTHONHOME": "/foreign/python", "PYTHONPATH": "/foreign/imports",
                "BRAIN_VENV_LAUNCHER": "/foreign/interpreter", "BRAIN_VAULT_ROOT": "/foreign/vault",
                "BRAIN_CLI_BUNDLE": "/foreign/distribution", HANDOFF_ENV: "never adopt inherited selection"}
            env.pop("BRAIN_WORKSPACE_DIR", None)
            params = StdioServerParameters(command=str(installed.cli_binary), args=["mcp", "serve"], env=env, cwd=project)
            async with asyncio.timeout(45):
                async with stdio_client(params) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        result = await session.call_tool("vault_read-file", {"path": "README.md"})
                        assert not result.is_error and result.structured_content["command"] == "vault.read-file"
                        assert fixture.hosted.credentials["one"].secret not in json.dumps(result.model_dump(mode="json"))
            assert len(list((reference.private_directory / "recovery").glob("*.owner.json"))) == 1
            assert not fixture.hosted.manager._owners
            assert not list(project.rglob(".brain-core"))
            assert not (reference.configuration_root / "brain/default").exists()
    asyncio.run(run())
