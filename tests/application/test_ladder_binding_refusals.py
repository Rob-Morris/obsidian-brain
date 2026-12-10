"""Resolution-ladder surfaces report a folder's binding refusal with the shared details object (WVR D12).

The ladder runs before any Brain is composed: the MCP proxy's degraded server
and its recheck, the CLI's Brain selection, the stdio bootstrap and project
skill exposure. Each reports the reason the shared classifier's metadata and
Brain checks give, with the details object the same builders produce.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from _bootstrap.workspace_binding import WorkspaceBindingError, read_workspace_metadata, resolve_brain_target
from _bootstrap.workspace_validity import classify_selected_folder, resolve_named_brain
from brain_test_support import launcher_context
from test_workspace_validity import _router, _stale_row, run_fix


def _folder(parent, name, manifest):
    folder = parent / name
    path = folder / ".brain/local/workspace.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(manifest)
    return folder


def _ladder_details(folder, *, explicit=True):
    return resolve_named_brain(read_workspace_metadata(folder), explicit=explicit).refusal.details


def _wire(details):
    """The details object as JSON carries it."""
    return json.loads(json.dumps(details.wire()))


@pytest.fixture
def unregistered_brain(tmp_path):
    """A folder whose manifest names a Brain with no row on this machine."""
    return _folder(tmp_path, "unregistered", "schema_version: 1\nbrain: nowhere\nslug: alpha\n")


# ---------------------------------------------------------------------------
# The ladder itself
# ---------------------------------------------------------------------------

POSIX_USER = os.name != "nt" and not (hasattr(os, "geteuid") and os.geteuid() == 0)


def _remote_row(tmp_path):
    import vault_registry

    with Path(vault_registry.registry_path()).open("a") as registry:
        registry.write("faraway\tremote\thttps://brain.example/faraway\n")


def _unreadable_registry(tmp_path):
    import vault_registry

    Path(vault_registry.registry_path()).write_bytes(b"\xff\xfe not utf-8\n")


@pytest.mark.parametrize("manifest,reason,code,setup", [
    ("schema_version: 1\nbrain: nowhere\nslug: alpha\n", "brain_unregistered", "stale_binding", None),
    ("schema_version: 1\nbrain: ghost\nslug: alpha\n", "brain_stale", "stale_binding", None),
    ("schema_version: 1\nbrain: faraway\nslug: alpha\n", "brain_mismatch", "stale_binding", _remote_row),
    ("schema_version: 1\nbrain: anything\nslug: alpha\n", "vault_registry_unreadable", "filesystem_access",
     _unreadable_registry),
    ("schema_version: 1\nslug: alpha\n", "malformed_binding", "invalid_binding", None),
    ("\tbrain: broken\n", "malformed_manifest", "invalid_binding", None),
    pytest.param("schema_version: 1\nbrain: nowhere\nslug: alpha\n", "manifest_unreadable", "filesystem_access",
                 "chmod", marks=pytest.mark.skipif(not POSIX_USER, reason="needs POSIX permissions that bind")),
    ("schema_version: 1\n", "unbound", "no_brain", None),
])
def test_the_ladder_refuses_with_the_classifier_reason_and_keeps_its_code(tmp_path, manifest, reason, code, setup):
    from _bootstrap.workspace_binding import _LADDER_CODES

    _stale_row(tmp_path, "ghost")
    folder = _folder(tmp_path, "folder", manifest)
    manifest_path = folder / ".brain/local/workspace.yaml"
    if setup == "chmod":
        manifest_path.chmod(0)
    elif setup is not None:
        setup(tmp_path)
    try:
        with pytest.raises(WorkspaceBindingError) as raised:
            resolve_brain_target(workspace_env=str(folder), vault_root_env=None, start_dir=tmp_path)
        expected = _ladder_details(folder)
    finally:
        manifest_path.chmod(0o600)
    error = raised.value
    assert (error.details.reason, error.code, error.rung) == (reason, code, "workspace_env")
    # The code is the ladder's table entry; ``unbound`` takes the anchor's ``no_brain`` either way.
    assert _LADDER_CODES.get(reason, "invalid_binding") == code
    assert str(error) == error.details.message
    assert error.details == expected


def test_metadata_reasons_on_the_ladder_match_what_composition_reports(scoped):
    root, folder, _app, _parents = scoped
    (folder / ".brain/local/workspace.yaml").write_text("\tbrain: broken\n")
    with pytest.raises(WorkspaceBindingError) as raised:
        resolve_brain_target(workspace_env=str(folder), vault_root_env=None, start_dir=folder)
    composed = classify_selected_folder(root, folder, _router(root))
    assert raised.value.details.wire() == composed.details.wire()


def test_a_folder_whose_brain_resolves_is_left_to_composition_whatever_else_is_wrong(scoped):
    root, folder, _app, _parents = scoped
    (folder / ".brain/local/workspace.yaml").write_text("schema_version: 99\nbrain: brain\nslug: alpha\n")
    target = resolve_brain_target(workspace_env=str(folder), vault_root_env=None, start_dir=folder)
    assert Path(target.vault_root) == Path(root).resolve()
    assert classify_selected_folder(root, folder, _router(root)).details.reason == "future_version"


def test_a_stale_brain_named_by_a_walked_folder_names_its_recovery_and_the_fix_runs(scoped, tmp_path):
    _stale_row(tmp_path, "ghost")
    folder = _folder(tmp_path, "walked", "schema_version: 1\nbrain: ghost\nslug: alpha\n")
    nested = folder / "src"
    nested.mkdir()
    with pytest.raises(WorkspaceBindingError) as raised:
        resolve_brain_target(workspace_env=None, vault_root_env=None, start_dir=nested)
    details = raised.value.details
    assert (details.reason, raised.value.rung, details.next_commands) == (
        "brain_stale", "workspace_binding", ("brain registry remove-stale",))
    run_fix(details.reason, details.next_commands[0], folder, tmp_path)
    assert _ladder_details(folder, explicit=False).reason == "brain_unregistered"


# ---------------------------------------------------------------------------
# The CLI's Brain selection
# ---------------------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, monkeypatch):
    from _local_cli import main

    monkeypatch.setattr(main, "_trusted_distribution", lambda: (tmp_path / "bin/brain", tmp_path))
    return main


def test_cli_selection_returns_the_typed_refusal_for_an_application_command(cli, unregistered_brain, capsys):
    code = cli.run(["--workspace", str(unregistered_brain), "vault", "read-router", "--json"])
    out, err = capsys.readouterr()
    envelope = json.loads(out)
    assert (code, err) == (2, "")
    assert (envelope["command"], envelope["status"], envelope["error"]["code"]) == ("vault.read-router", "error",
                                                                                    "conflict")
    details = _ladder_details(unregistered_brain)
    assert envelope["error"]["message"] == details.message
    assert envelope["error"]["details"] == _wire(details)
    assert envelope["error"]["details"]["reason"] == "brain_unregistered"
    # The launcher's error projection: the same keys as every other refusal, with no next action.
    assert (envelope["error"]["next_action"], envelope["error"]["effects"]) == (None, "none")


def test_cli_selection_refuses_a_launcher_folder_command_in_its_own_envelope(cli, unregistered_brain, capsys):
    code = cli.run(["--workspace", str(unregistered_brain), "workspace", "upgrade", "--json"])
    envelope = json.loads(capsys.readouterr().out)
    assert code == 2
    assert (envelope["command"], envelope["command_version"]) == ("workspace.upgrade", 2)
    assert envelope["error"]["details"] == _wire(_ladder_details(unregistered_brain, explicit=False))


def test_cli_selection_refusal_is_one_line_in_human_mode(cli, unregistered_brain, capsys):
    assert cli.run(["--workspace", str(unregistered_brain), "vault", "read-router"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"vault.read-router: conflict — {_ladder_details(unregistered_brain).message}\n"


# ---------------------------------------------------------------------------
# The MCP proxy: degraded server and recheck
# ---------------------------------------------------------------------------

def test_the_proxy_serves_a_degraded_session_carrying_the_details_object(unregistered_brain, tmp_path, monkeypatch):
    from brain_mcp import proxy

    calls, serve = [], proxy._run_degraded_server
    monkeypatch.setattr(proxy.sys, "argv", ["proxy.py", "unused-python", "brain_mcp.server"])
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(unregistered_brain))
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)
    monkeypatch.setattr(proxy, "_run_degraded_server", lambda reason, **kwargs: calls.append((reason, kwargs)))
    proxy.main()
    ((reason, kwargs),) = calls
    details = _ladder_details(unregistered_brain)
    assert reason == details.message
    assert kwargs["details"] == details.wire()
    # The refusal names its own fix; the proxy adds only the restart, not its generic binding guidance.
    assert kwargs["guidance"] == "Then restart MCP."

    frames = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
              {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "artefact_read", "arguments": {}}}]
    stdout = io.BytesIO()
    serve(reason, stdin=io.BytesIO("".join(json.dumps(f) + "\n" for f in frames).encode()),
                               stdout=stdout, **kwargs)
    initialised, called = [json.loads(line) for line in stdout.getvalue().decode().splitlines()]
    assert details.message in initialised["result"]["instructions"]
    assert details.message in called["error"]["message"]
    assert called["error"]["data"] == {"details": _wire(details)}


def test_the_proxy_recheck_reports_the_details_object_in_its_status(scoped, tmp_path):
    from brain_mcp import proxy

    root, folder, _app, _parents = scoped
    inputs = {"workspace_env": str(folder), "vault_root_env": None, "start_dir": tmp_path}
    relay = proxy.Proxy(sys.executable, "brain_mcp.server", str(root), resolution_inputs=inputs)
    (folder / ".brain/local/workspace.yaml").write_text("schema_version: 1\nbrain: nowhere\nslug: alpha\n")
    assert relay._assess_startup() == "startup_unavailable"
    details = _ladder_details(folder)
    assert relay._startup_failure.details == details.wire()
    status = relay._proxy_status()
    assert status["workspace_binding"] == details.wire()
    assert status["diagnostic"] == details.message[:240]


# ---------------------------------------------------------------------------
# The stdio bootstrap and project skill exposure
# ---------------------------------------------------------------------------

def test_the_stdio_bootstrap_reports_the_reason_and_details_on_stderr(unregistered_brain, monkeypatch, capsys):
    import _distribution
    import _mcp_stdio

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["brain", "mcp", "serve"])
    monkeypatch.setattr(_distribution, "verify_distribution", lambda _root: {})
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(unregistered_brain))
    assert _mcp_stdio.serve() == 4
    first, second = capsys.readouterr().err.splitlines()
    details = _ladder_details(unregistered_brain)
    assert first == f"brain: MCP startup failed — brain_unregistered: {details.message}"
    assert json.loads(second.removeprefix("brain: details ")) == _wire(details)


def test_project_skill_exposure_refuses_with_the_details_object(scoped, tmp_path):
    from _launcher.agent_skill import AgentSkillClient, SkillExposeRequest, SkillExposureScope, execute_expose
    from _launcher.contracts import ErrorCode, WorkspaceBindingDetails

    root, _folder_alpha, _app, _parents = scoped
    _stale_row(tmp_path, "ghost")
    folder = _folder(tmp_path, "project", "schema_version: 1\nbrain: ghost\nslug: alpha\n")
    result = execute_expose(launcher_context(tmp_path, root, folder),
                            SkillExposeRequest("example", client=AgentSkillClient.CODEX,
                                               scope=SkillExposureScope.PROJECT))
    details = _ladder_details(folder, explicit=False)
    assert result.error.code is ErrorCode.CONFLICT
    assert result.error.message == details.message
    assert result.error.details == WorkspaceBindingDetails.of(details)
    assert result.error.details.reason == "brain_stale"
    assert not (folder / ".codex").exists()
