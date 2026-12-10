"""Tests for the shared Python installer core."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tomllib

import pytest

from brain_test_support import copy_install_source
import vault_registry


install_core = importlib.import_module("install")
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_supported_mcp_major_is_shared_by_install_and_test_surfaces():
    requirement = "mcp==2.0.0"
    runtime_requirements = (
        REPO_ROOT / "src" / "brain-core" / "brain_mcp" / "requirements.txt"
    ).read_text(encoding="utf-8").splitlines()
    project = tomllib.loads((REPO_ROOT / "dependencies/pyproject.toml").read_text(encoding="utf-8"))

    assert requirement in runtime_requirements
    assert len(runtime_requirements) > 1
    assert requirement in project["project"]["dependencies"]
    assert "--no-deps -r dependencies/requirements-dev.txt" in (
        REPO_ROOT / "Makefile"
    ).read_text(encoding="utf-8")
    assert "--no-deps -r dependencies/requirements-dev.txt" in (
        REPO_ROOT / ".github" / "workflows" / "windows-smoke.yml"
    ).read_text(encoding="utf-8")


def test_contributor_install_declares_the_test_only_yaml_dependency():
    project = tomllib.loads((REPO_ROOT / "dependencies/pyproject.toml").read_text(encoding="utf-8"))
    assert "PyYAML==6.0.3" in project["dependency-groups"]["dev"]
    assert "pyyaml==6.0.3" in (REPO_ROOT / "dependencies/requirements-dev.txt").read_text()


def _copy_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    copy_install_source(source)
    return source


def _runtime_result(vault_root: Path) -> dict:
    runtime = vault_root / "runtime"
    python = runtime / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("python\n", encoding="utf-8")
    return {
        "created": True,
        "dependencies_installed": True,
        "conformance_changed": True,
        "venv_dir": str(runtime),
        "python": str(python),
    }


@pytest.fixture(autouse=True)
def _offline_runtime(monkeypatch, tmp_path):
    """Every install provisions the managed runtime; the stand-in keeps it offline and outside the vault.

    Tests that exercise provisioning patch ``ensure_central_venv`` again, which wins.
    """
    calls = []

    def stand_in(_requirements, *, launcher, full_conformance):
        calls.append(launcher)
        return _runtime_result(tmp_path / "stand-in-runtime-root")

    monkeypatch.setattr(install_core, "ensure_central_venv", stand_in)
    return calls


def test_skip_provisions_the_managed_runtime_and_registers_no_mcp(tmp_path, _offline_runtime):
    """The runtime is the dependency tier of managed CLI commands, so skip skips MCP registration only."""
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    result = install_core.install_vault_action(vault, source_root=source, launcher=sys.executable, mcp_scope="skip")

    assert result["status"] == "ok"
    steps = {step["name"]: step for step in result["steps"]}
    assert steps["managed_runtime"]["status"] == "changed" and len(_offline_runtime) == 1
    assert steps["mcp_transport"]["status"] == "noop"
    assert not (vault / ".mcp.json").exists()


def test_skip_without_a_usable_launcher_reports_an_error_step_and_keeps_the_vault(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    def no_launcher(_requirements, *, launcher, full_conformance):
        raise RuntimeError("Python 3.12+ is required to create the managed runtime")

    monkeypatch.setattr(install_core, "ensure_central_venv", no_launcher)
    result = install_core.install_vault_action(vault, source_root=source, mcp_scope="skip")

    assert result["status"] == "partial"
    assert (vault / ".brain-core" / "VERSION").is_file()
    assert {step["name"]: step["status"] for step in result["steps"]}["managed_runtime"] == "error"
    assert any("brain session start" in note and "brain runtime repair" in note for note in result["notes"])


def test_a_launcher_below_python_3_12_never_builds_a_runtime(tmp_path, monkeypatch):
    """Through the real provisioning path: an old launcher is an error step and a note, never a 3.11 runtime."""
    from _common import _venv
    from brain_test_support import write_fake_launcher

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BRAIN_VENV_LAUNCHER", raising=False)
    monkeypatch.setattr(install_core, "ensure_central_venv", _venv.ensure_central_venv)
    launcher = tmp_path / "python3.11"
    write_fake_launcher(launcher, cversion="3.11", venv="marker")
    source = _copy_source(tmp_path)

    result = install_core.install_vault_action(tmp_path / "vault", source_root=source, launcher=launcher,
                                               mcp_scope="skip")

    step = {item["name"]: item for item in result["steps"]}["managed_runtime"]
    assert result["status"] == "partial" and step["status"] == "error"
    assert "needs Python 3.12 or newer" in step["message"]
    assert not (tmp_path / "home" / ".brain" / "venvs").exists(), "no runtime was built"
    assert any("Install Python 3.12" in note for note in result["notes"])


def test_managed_runtime_step_reports_dependency_repair(monkeypatch, tmp_path):
    runtime = _runtime_result(tmp_path)
    runtime.update(created=False, dependencies_installed=True, conformance_changed=True)
    monkeypatch.setattr(
        install_core,
        "ensure_central_venv",
        lambda *_args, **_kwargs: runtime,
    )

    step = install_core._ensure_managed_runtime(tmp_path, Path(sys.executable))

    assert step["status"] == "changed"
    assert step["message"] == "Repaired managed runtime dependencies."


def test_managed_runtime_step_preserves_subprocess_diagnostics(monkeypatch, tmp_path):
    def fail(*_args, **_kwargs):
        raise subprocess.CalledProcessError(
            1,
            ["python", "-m", "pip", "install"],
            stderr="No matching distribution found for onnxruntime",
        )

    monkeypatch.setattr(install_core, "ensure_central_venv", fail)

    step = install_core._ensure_managed_runtime(tmp_path, Path(sys.executable))

    assert step["status"] == "error"
    assert "No matching distribution found for onnxruntime" in step["message"]


def test_install_core_scaffolds_fresh_vault_and_scrubs_machine_local_state(tmp_path):
    source = _copy_source(tmp_path)
    template = source / "template-vault"
    (template / ".venv").mkdir()
    (template / ".venv" / "source-only-marker").write_text("do not copy\n", encoding="utf-8")
    (template / ".mcp.json").write_text("stale\n", encoding="utf-8")
    (template / ".codex").mkdir(exist_ok=True)
    (template / ".codex" / "config.toml").write_text("stale\n", encoding="utf-8")
    (template / ".brain" / "local").mkdir(parents=True, exist_ok=True)
    (template / ".brain" / "local" / "session.md").write_text("stale\n", encoding="utf-8")

    vault = tmp_path / "vault"
    result = install_core.install_vault_action(
        vault,
        source_root=source,
        mcp_scope="skip",
    )

    assert result["status"] == "ok"
    assert (vault / ".brain-core" / "VERSION").is_file()
    assert (vault / ".brain-core" / "command-catalogue.json").is_file()
    runtime_step = next(step for step in result["steps"] if step["name"] == "machine_resolution_runtime")
    assert runtime_step["status"] == "changed"
    assert Path(runtime_step["entry"]).is_file()
    assert (vault / "AGENTS.md").is_file()
    assert not (vault / ".venv" / "source-only-marker").exists()
    assert not (vault / ".mcp.json").exists()
    assert not (vault / ".codex" / "config.toml").exists()
    assert not (vault / ".brain" / "local" / "session.md").exists()
    assert (vault / ".brain" / "local" / ".gitkeep").is_file()


def test_install_core_existing_vault_preserves_user_content_and_adds_system_scaffold(tmp_path):
    source = _copy_source(tmp_path)
    vault = tmp_path / "existing"
    vault.mkdir()
    (vault / ".obsidian").mkdir()
    (vault / "Ideas").mkdir()
    (vault / "Ideas" / "note.md").write_text("keep\n", encoding="utf-8")
    (vault / "AGENTS.md").write_text("custom agents\n", encoding="utf-8")

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        mcp_scope="skip",
    )

    assert result["status"] == "ok"
    assert (vault / ".brain-core" / "VERSION").is_file()
    assert (vault / "_Config").is_dir()
    assert (vault / "Ideas" / "note.md").read_text(encoding="utf-8") == "keep\n"
    assert (vault / "AGENTS.md").read_text(encoding="utf-8") == "custom agents\n"
    assert (vault / ".obsidian" / "snippets" / "brain-folder-colours.css").is_file()


def test_install_core_refuses_existing_brain_vault_and_preserves_upgrade_boundary(tmp_path):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core" / "VERSION").write_text("0.1.0\n", encoding="utf-8")

    result = install_core.install_vault_action(vault, source_root=source, mcp_scope="skip")

    assert result["status"] == "error"
    assert "use upgrade.py" in result["steps"][0]["message"]
    assert (vault / ".brain-core" / "VERSION").read_text(encoding="utf-8") == "0.1.0\n"


def test_install_core_refuses_source_checkout_as_destination(tmp_path):
    source = _copy_source(tmp_path)

    result = install_core.install_vault_action(source, source_root=source, mcp_scope="skip")

    assert result["status"] == "error"
    assert "source checkout" in result["steps"][0]["message"]


def test_install_core_refuses_missing_parent_directory(tmp_path):
    source = _copy_source(tmp_path)
    destination = tmp_path / "missing" / "vault"

    result = install_core.install_vault_action(destination, source_root=source, mcp_scope="skip")

    assert result["status"] == "error"
    assert "parent directory does not exist" in result["steps"][0]["message"]


def test_install_core_validates_direct_client_argument(tmp_path):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        mcp_scope="project",
        client="unknown",
    )

    assert result["status"] == "error"
    assert "invalid client" in result["steps"][0]["message"]
    assert not vault.exists()


def test_install_core_project_mcp_uses_vault_self_transport(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"
    calls: list[dict] = []

    monkeypatch.setattr(
        install_core,
        "ensure_central_venv",
        lambda _requirements, *, launcher, full_conformance: _runtime_result(vault),
    )

    def fake_apply(vault_root, **kwargs):
        calls.append({"vault_root": vault_root, **kwargs})
        return {"status": "changed", "verification_notes": ["verify"], "warnings": []}

    monkeypatch.setattr(install_core.mcp_transport, "apply_mcp_transport_action", fake_apply)

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        launcher=sys.executable,
        mcp_scope="project",
        client="claude",
    )

    assert result["status"] == "ok"
    assert calls == [
        {
            "vault_root": vault,
            "client_arg": "claude",
            "scope": "project",
            "target_dir": vault,
            "remove": False,
            "vault_self": True,
        }
    ]
    assert "verify" in result["notes"]


def test_install_core_user_scope_sets_machine_default(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    monkeypatch.setattr(
        install_core,
        "ensure_central_venv",
        lambda _requirements, *, launcher, full_conformance: _runtime_result(vault),
    )
    monkeypatch.setattr(
        install_core.mcp_transport,
        "apply_mcp_transport_action",
        lambda vault_root, **kwargs: {"status": "changed", "verification_notes": [], "warnings": []},
    )

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        launcher=sys.executable,
        client="all",
        mcp_scope="user",
        brain_id="my-brain",
    )

    assert result["status"] == "ok"
    assert vault_registry.get_default() == "my-brain"
    step_names = [step["name"] for step in result["steps"]]
    assert step_names.index("mcp_transport") < step_names.index("machine_default")
    assert any(step["name"] == "machine_default" and "my-brain" in step["message"] for step in result["steps"])


def test_install_core_keeps_scaffold_when_runtime_install_fails(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    def fail_runtime(_requirements, *, launcher, full_conformance):
        raise RuntimeError("simulated pip failure")

    monkeypatch.setattr(install_core, "ensure_central_venv", fail_runtime)

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("MCP registration should not run after runtime failure")

    monkeypatch.setattr(install_core.mcp_transport, "apply_mcp_transport_action", fail_if_called)

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        launcher=sys.executable,
        client="all",
        mcp_scope="project",
    )

    assert result["status"] == "partial"
    assert (vault / ".brain-core" / "VERSION").is_file()
    assert any(step["name"] == "managed_runtime" and step["status"] == "error" for step in result["steps"])
    assert any("Vault scaffold is present" in note for note in result["notes"])
    assert "MCP registration was not attempted; register it after the runtime repair." in result["notes"]
    assert any("repair.py" in note and "runtime" in note for note in result["notes"]), "a remedy without the CLI"


def test_install_core_does_not_set_user_default_when_runtime_install_fails(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    def fail_runtime(_requirements, *, launcher, full_conformance):
        raise RuntimeError("simulated pip failure")

    monkeypatch.setattr(install_core, "ensure_central_venv", fail_runtime)

    result = install_core.install_vault_action(
        vault,
        source_root=source,
        launcher=sys.executable,
        client="all",
        mcp_scope="user",
        brain_id="my-brain",
    )

    assert result["status"] == "partial"
    assert vault_registry.get_default() is None
    assert "machine_default" not in [step["name"] for step in result["steps"]]


def test_install_core_registry_failure_reports_recovery_note(tmp_path, monkeypatch):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"

    def fail_register(*_args, **_kwargs):
        raise RuntimeError("lock failed")

    monkeypatch.setattr(install_core.vault_registry, "register", fail_register)

    result = install_core.install_vault_action(vault, source_root=source, mcp_scope="skip")

    assert result["status"] == "partial"
    assert (vault / ".brain-core" / "VERSION").is_file()
    assert any(step["name"] == "vault_registry" and step["status"] == "error" for step in result["steps"])
    guidance = install_core.vault_registry.register_guidance(vault)
    assert any("NOT registered" in note and guidance in note for note in result["notes"])


def test_install_core_resolves_bare_launcher_on_path(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launcher = fake_bin / "python3.12"
    launcher.write_text("python\n", encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(fake_bin))

    assert install_core._resolve_launcher_arg("python3.12") == launcher.resolve()


def test_install_core_main_maps_unhandled_exception_to_hard_error(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "vault"

    def crash(*_args, **_kwargs):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(install_core, "install_vault_action", crash)

    exit_code = install_core.main([str(vault), "--json"])

    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["steps"][0]["name"] == "install"
    assert "simulated crash" in payload["steps"][0]["message"]


def test_install_records_local_core_source_separately_from_shared_cli(tmp_path):
    source = _copy_source(tmp_path)
    vault = tmp_path / "vault"
    result = install_core.install_vault_action(vault, source_root=source, launcher=sys.executable, mcp_scope="skip")
    assert result["status"] == "ok", result
    receipt = json.loads((vault / ".brain/local/install-source.json").read_text())
    assert receipt["kind"] == "local"
    assert receipt["version"] == (source / "src/brain-core/VERSION").read_text().strip()
    assert "commit" not in receipt
    steps = {step["name"]: step for step in result["steps"]}
    assert steps["install_source"]["committed_effects"] == [{"subject": f"file:{vault / '.brain/local/install-source.json'}"}]


def test_unverified_copied_acquisition_receipt_refuses_before_vault_creation(tmp_path):
    source = _copy_source(tmp_path)
    version = (source / "src/brain-core/VERSION").read_text().strip()
    (source / ".brain-source-receipt.json").write_text(json.dumps({
        "schema": "brain.source-acquisition/1", "origin": "fixture", "ref": f"refs/tags/v{version}",
        "version": version, "commit": "a" * 40, "tree": "b" * 40,
    }))
    vault = tmp_path / "vault"
    result = install_core.install_vault_action(vault, source_root=source, launcher=sys.executable, mcp_scope="skip")
    assert result["status"] == "error", result
    assert not vault.exists()


def test_managed_install_keeps_explicit_skip_cli_intent(tmp_path, monkeypatch, capsys):
    from _bootstrap import machine_cli
    requests = []
    monkeypatch.setattr(machine_cli, 'approvals_present', lambda: True)
    def invoke(command, request, **kwargs):
        requests.append((command, request))
        return {'schema': 'brain.command-result/1', 'status': 'ok'}
    monkeypatch.setattr(machine_cli, 'invoke', invoke)
    assert install_core.main([str(tmp_path / 'vault'), '--skip-cli', '--mcp-scope', 'skip']) == 0
    assert requests[0][0] == 'brain.install'
    assert requests[0][1]['skip_cli'] is True


def test_managed_install_forwards_cli_refresh_consent(tmp_path, monkeypatch, capsys):
    from _bootstrap import machine_cli
    requests = []
    monkeypatch.setattr(machine_cli, 'approvals_present', lambda: True)
    def invoke(command, request, **kwargs):
        requests.append(request)
        return {'schema': 'brain.command-result/1', 'status': 'ok'}
    monkeypatch.setattr(machine_cli, 'invoke', invoke)
    assert install_core.main([str(tmp_path / 'vault'), '--mcp-scope', 'skip']) == 0
    assert install_core.main([str(tmp_path / 'vault'), '--mcp-scope', 'skip', '--acknowledge-global-cli-cutover',
                              '--exclude-stale-brain', 'old-b', '--exclude-stale-brain', 'old-a',
                              '--exclude-stale-brain', 'old-b']) == 0
    assert (requests[0]['acknowledge_global_cli_cutover'], requests[0]['excluded_stale_brain_ids']) == (False, [])
    assert (requests[1]['acknowledge_global_cli_cutover'], requests[1]['excluded_stale_brain_ids']) == (
        True, ['old-a', 'old-b'])
