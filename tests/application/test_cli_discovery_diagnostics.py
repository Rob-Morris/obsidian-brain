"""Safe diagnostic evidence at the selected-Brain discovery process boundary."""

from pathlib import Path
from types import SimpleNamespace
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))
from _local_cli import main
from _local_cli.runtime import SelectedBrain


def test_unbound_ordinary_command_returns_the_typed_refusal(command_vault_clone, tmp_path, capsys):
    workspace = tmp_path / "unbound-workspace"
    workspace.mkdir()
    selected = SelectedBrain(command_vault_clone.vault_root, workspace, "explicit_vault")
    result = main._invoke_application(
        selected, "vault.read-router", {},
        SimpleNamespace(operator_key=None), dependency_tier="bootstrap",
    )
    assert result["status"] == "error" and result["error"]["code"] == "conflict"
    details = result["error"]["details"]
    assert (details["reason"], details["folder"], details["next_commands"]) == ("unbound", str(workspace), [])
    assert "workspace register" in details["manual_fix"]
    assert not (workspace / ".brain").exists()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("code,stdout,stderr,expected", [
    (4, "secret-key", "command.py: infrastructure — direct workspace cannot be resolved: secret-key", "could not resolve the workspace binding"),
    (1, "secret-key", "Traceback\nsecret-key\n" * 3000, "check the selected Brain command entry point and runtime"),
    (127, "secret-key", "secret-key", "structural process contract"),
    (0, "secret-key", "", "invalid JSON"),
    (0, '{"secret-key":true}', "secret-key", "schema is unsupported"),
])
def test_malformed_child_output_is_bounded_and_does_not_echo_streams(monkeypatch, tmp_path, capsys, code, stdout, stderr, expected):
    completed = SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
    monkeypatch.setattr(main, "managed_command", lambda *args, **kwargs: SimpleNamespace(run=lambda **options: completed))
    with pytest.raises(main.CliError) as failure:
        main._invoke_application(
            SelectedBrain(tmp_path, None, "test"), "command.describe", {},
            SimpleNamespace(operator_key="secret-key"), dependency_tier="bootstrap",
        )
    message = str(failure.value)
    assert f"exit {code}" in message
    assert expected in message
    assert "secret-key" not in message
    assert len(message.encode()) < 512
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("code", [0, 4])
def test_valid_discovery_envelope_is_preserved_despite_stderr(monkeypatch, tmp_path, capsys, code):
    envelope = {"schema": "brain.command-result/1", "command": "command.describe",
                "command_version": 1, "status": "ok", "result": {"unchanged": True}}
    if code == 4:
        envelope.update(status="error", error={"code": "internal_error", "message": "failed"})
    completed = SimpleNamespace(returncode=code, stdout=json.dumps(envelope), stderr="secret-key")
    monkeypatch.setattr(main, "managed_command", lambda *args, **kwargs: SimpleNamespace(run=lambda **options: completed))
    assert main._invoke_application(
        SelectedBrain(tmp_path, None, "test"), "command.describe", {},
        SimpleNamespace(operator_key=None), dependency_tier="bootstrap",
    ) == envelope
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("legacy", [
    "brain: schema-brain\nslug: old-local-name\nlinks:\n  workspace: canonical-key\n",
    "brain: schema-brain\nslug: canonical-key\n",
])
def test_legacy_bound_use_returns_structured_pinned_upgrade_without_writes(command_vault_clone, tmp_path, legacy):
    import vault_registry

    root = command_vault_clone.vault_root
    vault_registry.register(root, "schema-brain")
    workspace = tmp_path / "folder with spaces"
    manifest = workspace / ".brain/local/workspace.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(legacy)
    original = manifest.read_bytes()
    # Outdated metadata is the reason only once the hub exists and the folder is registered (check order).
    import workspace_registry
    from command_application import application_for
    from _application.workspace.create import WorkspaceCreateRequest
    assert application_for(root).invoke(WorkspaceCreateRequest("canonical-key")).status == "ok"
    workspace_registry.register_workspace(root, "canonical-key", workspace)
    result = main._invoke_application(SelectedBrain(root, workspace, "explicit_vault"),
        "vault.read-router", {}, SimpleNamespace(operator_key=None), dependency_tier="bootstrap")
    assert result["status"] == "error"
    assert result["error"]["code"] == "conflict"
    details = result["error"]["details"]
    assert details["reason"] == "upgrade_required"
    assert details["folder"] == str(workspace)
    assert details["detected_version"] is None
    assert details["supported_version"] == 1
    import shlex
    assert shlex.split(details["remediation_command"]) == [
        "brain", "workspace", "upgrade", "--brain", "schema-brain", "--workspace", str(workspace)]
    assert manifest.read_bytes() == original

    from _application.session.start import SessionStartRequest
    from _application.types import DependencyTier

    from test_session_start_owner import _mark_ready

    _mark_ready(root)
    bootstrap = application_for(root, workspace_dir=workspace, dependency_tier=DependencyTier.MANAGED).invoke(SessionStartRequest())
    assert bootstrap.status == "ok", bootstrap.error.message if bootstrap.status == "error" else bootstrap
    content = bootstrap.result.content

    assert details["remediation_command"] in content
    assert "upgrade_required" in content
    assert manifest.read_bytes() == original


def test_malformed_bound_metadata_names_its_actual_problem_without_writes(command_vault_clone, tmp_path):
    import vault_registry

    root = command_vault_clone.vault_root
    vault_registry.register(root, "schema-brain")
    workspace = tmp_path / "malformed"
    manifest = workspace / ".brain/local/workspace.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("brain: schema-brain\nslug: Not A Slug\n")
    original = manifest.read_bytes()
    result = main._invoke_application(SelectedBrain(root, workspace, "explicit_vault"),
        "vault.read-router", {}, SimpleNamespace(operator_key=None), dependency_tier="bootstrap")
    assert result["status"] == "error"
    assert result["error"]["code"] == "conflict"
    assert "Binding field slug must be a canonical workspace slug" in result["error"]["message"]
    details = result["error"]["details"]
    assert details["reason"] == "malformed_binding"
    assert details["folder"] == str(workspace)
    # upgrade refuses metadata it cannot parse, so no command is named; the manual fix names the file.
    assert (details["remediation_command"], details["next_commands"], details["field"]) == ("", [], "slug")
    assert str(manifest) in details["manual_fix"]
    assert manifest.read_bytes() == original


_DESCRIBE_INITIAL = {"schema": "brain.command-result/1", "command": "command.describe", "status": "ok",
                     "result_session_file": "/private/context", "delivery": {"result_id": "retained", "continuation": {"page": 2}},
                     "result": {"root_type": "dict", "fields": [{"field": "summary", "value": "A command"}]}}


def test_description_continuations_keep_source_contract(monkeypatch):
    source = {"schema": "brain.command-result/1", "command": "command.describe", "status": "ok",
              "result": {"root_type": "dict", "fields": [{"field": "dependency_tier", "value": "stdlib"}]},
              "delivery": {"continuation": None}}
    monkeypatch.setattr(main, "_invoke_application", lambda *_args, **_kwargs: source)
    resolved = main._application_description_metadata(None, _DESCRIBE_INITIAL, SimpleNamespace())
    assert resolved == {"summary": "A command", "dependency_tier": "stdlib"}


@pytest.mark.parametrize("frame,message", [
    ({"schema": "brain.command-result/1", "command": "result.read", "status": "error",
      "error": {"code": "not_found", "message": "Result expired"}}, "Result expired"),
    ({"schema": "brain.command-result/1", "command": "result.read", "status": "ok",
      "result": {"envelope": {"command": "command.describe"}}}, "wrong source"),
    ({"schema": "brain.command-result/1", "command": "artefact.read", "status": "ok", "result": {}}, "wrong source"),
])
def test_description_continuation_refuses_a_failed_or_foreign_read(monkeypatch, frame, message):
    monkeypatch.setattr(main, "_invoke_application", lambda *_args, **_kwargs: frame)
    with pytest.raises(main.CliError, match=message):
        main._application_description_metadata(None, _DESCRIBE_INITIAL, SimpleNamespace())


def test_description_detail_reads_text_once(monkeypatch):
    envelope = {"command": "command.describe", "result_session_file": "/private/context", "delivery": {"result_id": "retained"}}
    source = {"schema": "brain.command-result/1", "command": "command.describe", "status": "ok",
              "result": {"content": "stdlib", "content_range": {"start": 0, "end": 6, "total": 6}},
              "delivery": {"next_detail": None}}
    monkeypatch.setattr(main, "_invoke_application", lambda *_args, **_kwargs: source)
    assert main._application_detail(None, envelope, "tier", SimpleNamespace()) == "stdlib"


@pytest.mark.parametrize("status,exit_code,error", [("ok", 0, None), ("error", 0, {"code": "conflict", "message": "source conflict"}), ("partial", 0, None)])
def test_retained_process_response_validates_source_result_and_exit(monkeypatch, tmp_path, status, exit_code, error):
    frame = {"schema": "brain.command-result/1", "command": "artefact.read", "command_version": 5,
             "status": status, "result": {"content": "text"}, "delivery": {"result_id": "retained"}}
    if error:
        frame["error"] = error
    completed = SimpleNamespace(returncode=exit_code, stdout=json.dumps(frame), stderr="")
    monkeypatch.setattr(main, "managed_command", lambda *_args, **_kwargs: SimpleNamespace(run=lambda **_options: completed))
    selected = SelectedBrain(tmp_path, None, "test")
    common = SimpleNamespace(operator_key=None)
    assert main._invoke_application(selected, "result.read", {"result_id": "retained"}, common, dependency_tier="stdlib") == frame
    with pytest.raises(main.CliError, match="retained result identity"):
        main._invoke_application(selected, "result.read", {"result_id": "other"}, common, dependency_tier="stdlib")


def test_retained_process_validation_keeps_navigation_failures_distinct():
    from _local_cli.execution import validate_application_envelope
    failure = {"schema": "brain.command-result/1", "command": "result.read", "command_version": 2,
               "status": "error", "error": {"code": "not_found", "message": "Result expired"}}
    validate_application_envelope(failure, "result.read", 2, command_version=2, result_id="retained")
    with pytest.raises(RuntimeError, match="identity changed"):
        validate_application_envelope(failure, "result.read", 2, command_version=3, result_id="retained")
    source = {"schema": "brain.command-result/1", "command": "artefact.read", "command_version": 5,
              "status": "ok", "result": {"content": "text"}, "delivery": {"result_id": "retained"}}
    with pytest.raises(RuntimeError, match="exit category disagree"):
        validate_application_envelope(source, "result.read", 2, result_id="retained")
    with pytest.raises(RuntimeError, match="identity changed"):
        validate_application_envelope(source, "vault.read-file", 0, result_id="retained")


@pytest.mark.parametrize("status,error", [("error", {"code": "conflict", "message": "original source"}), ("partial", None)])
def test_local_projection_retains_source_outcome_with_successful_navigation(status, error):
    from _local_cli.execution import LocalExecutionProjection
    frame = {"schema": "brain.command-result/1", "command": "artefact.read", "command_version": 5,
             "status": status, "result": {"content": "text"}, "delivery": {"result_id": "retained"}}
    if error:
        frame["error"] = error
    projection = LocalExecutionProjection("application", "result.read", 3, frame,
        json.dumps(frame), "result.read: ok", False, 0)
    assert projection.exit_code == 0
    assert projection.structured_content["status"] == status
