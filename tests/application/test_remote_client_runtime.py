"""requirements-based runtime lookup and installed client bootstrap contracts."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from _distribution import install_from_source
from _common import _venv
import _remote_runtime


REPO = Path(__file__).resolve().parents[2]


def exports(directory):
    directory.mkdir(parents=True)
    (directory / "requirements.txt").write_text("mcp==1.0.0\n")
    (directory / "requirements-semantic.txt").write_text("mcp==1.0.0\n")
    return directory / "requirements.txt"


def runtime(root, tag, requirements):
    destination = root / (tag + "-" + _venv.requirements_hash(requirements))
    python = _venv.venv_python(destination)
    python.parent.mkdir(parents=True)
    python.touch()
    return python


@pytest.fixture
def central(tmp_path, monkeypatch):
    root = tmp_path / "central"
    monkeypatch.setattr(_venv, "central_venvs_root", lambda: root)
    monkeypatch.setattr(_venv, "python_tag", lambda _launcher=None: "py3.12")
    monkeypatch.delenv("BRAIN_VENV_LAUNCHER", raising=False)
    return root


def test_requirements_lookup_has_no_vault_path_and_prefers_exact_tag(tmp_path, central):
    requirements = exports(tmp_path / "installed-cli/requirements")
    exact = runtime(central, "py3.12", requirements)
    runtime(central, "py3.13", requirements)
    assert _venv.find_existing_requirements_venv(requirements) == exact
    assert not (tmp_path / "installed-cli/.brain-core").exists()


def test_requirements_lookup_preserves_compatible_minor_floor_and_highest_rule(tmp_path, central):
    requirements = exports(tmp_path / "distribution/requirements")
    runtime(central, "py3.10", requirements)
    runtime(central, "py3.11", requirements)
    assert _venv.find_existing_requirements_venv(requirements) is None
    compatible = runtime(central, "py3.13", requirements)
    runtime(central, "py3.12", requirements).unlink()
    assert _venv.find_existing_requirements_venv(requirements) == compatible
    (requirements.parent / "requirements-semantic.txt").write_text("changed export\n")
    assert _venv.find_existing_requirements_venv(requirements) is None


def test_local_vault_wrapper_and_installed_requirements_share_one_lookup(tmp_path, central):
    vault = tmp_path / "vault"
    requirements = exports(vault / ".brain-core/brain_mcp")
    selected = runtime(central, "py3.13", requirements)
    assert _venv.find_existing_central_venv(vault) == selected
    assert _venv.find_existing_requirements_venv(requirements) == selected


@pytest.fixture
def installed(tmp_path):
    binary = tmp_path / "prefix/bin" / ("brain.cmd" if os.name == "nt" else "brain")
    return install_from_source(REPO, binary).distribution_root


def test_missing_client_runtime_refuses_without_provisioning_or_local_vault(installed, central, monkeypatch):
    def prohibited(*_args, **_kwargs):
        pytest.fail("ordinary lookup attempted runtime provisioning")
    monkeypatch.setattr(_venv, "ensure_central_venv", prohibited)
    with pytest.raises(RuntimeError, match="explicitly install or repair"):
        _remote_runtime.client_managed_python(installed)
    assert not central.exists()


@pytest.mark.parametrize("provision", [False, True])
def test_installed_client_ignores_inherited_local_launcher_override(installed, monkeypatch, provision):
    monkeypatch.setenv("BRAIN_VENV_LAUNCHER", "/foreign/interpreter")
    observed = []
    def selected(*_args, **_kwargs):
        observed.append(os.environ.get("BRAIN_VENV_LAUNCHER"))
        return None
    monkeypatch.setattr(_venv, "find_existing_requirements_venv", selected)
    monkeypatch.setattr(_venv, "ensure_central_venv", selected)
    if provision:
        _remote_runtime.provision_client_runtime(installed, launcher=Path(sys.executable))
    else:
        with pytest.raises(RuntimeError, match="unavailable"):
            _remote_runtime.client_managed_python(installed)
    assert observed == [None]


def test_unverified_existing_runtime_refuses_before_import_probe(installed, central, monkeypatch):
    requirements = installed / "src/brain-core/brain_mcp/requirements.txt"
    runtime(central, "py3.12", requirements)
    def prohibited(*_args, **_kwargs):
        pytest.fail("unverified runtime reached import probe")
    monkeypatch.setattr(_venv, "run_managed", prohibited)
    with pytest.raises(RuntimeError, match="unverified"):
        _remote_runtime.client_managed_python(installed)


def test_verified_compatible_runtime_is_probed_read_only_and_preserves_entrypoint(installed, central, monkeypatch):
    requirements = installed / "src/brain-core/brain_mcp/requirements.txt"
    python = runtime(central, "py3.13", requirements)
    sentinel = python.parent.parent / _venv.DEPS_SENTINEL_NAME
    sentinel.write_text(json.dumps(_venv._readiness(python, requirements, "py3.13", False)))
    before = {path: path.read_bytes() for path in central.rglob("*") if path.is_file()}
    commands = []
    def probe(argv, **options):
        commands.append((argv, options))
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(_venv, "run_managed", probe)
    assert _remote_runtime.client_managed_python(installed) == python
    assert commands == [([str(python), "-I", "-c", "import mcp, httpx2, cryptography, truststore"],
                         {"capture_output": True, "timeout": 15})]
    assert {path: path.read_bytes() for path in central.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_failed_probe_never_falls_back_or_repairs(installed, central, monkeypatch, failure):
    requirements = installed / "src/brain-core/brain_mcp/requirements.txt"
    python = runtime(central, "py3.12", requirements)
    (python.parent.parent / _venv.DEPS_SENTINEL_NAME).write_text(
        json.dumps(_venv._readiness(python, requirements, "py3.12", False)))
    def probe(argv, **_options):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 15)
        return subprocess.CompletedProcess(argv, 1)
    def prohibited(*_args, **_kwargs):
        pytest.fail("failed startup repaired runtime implicitly")
    monkeypatch.setattr(_venv, "run_managed", probe)
    monkeypatch.setattr(_venv, "ensure_central_venv", prohibited)
    with pytest.raises(RuntimeError, match="explicitly install or repair"):
        _remote_runtime.client_managed_python(installed)


def test_explicit_provision_uses_verified_installed_exports_and_canonical_conformance(installed, monkeypatch):
    observed = []
    def provision(requirements, **options):
        observed.append((requirements, options))
        return {"python": "/selected/managed/python", "created": False}
    monkeypatch.setattr(_venv, "ensure_central_venv", provision)
    launcher = Path(sys.executable)
    result = _remote_runtime.provision_client_runtime(installed, launcher=launcher)
    assert result["created"] is False
    assert observed == [(installed / "src/brain-core/brain_mcp/requirements.txt",
                        {"launcher": launcher, "install_requirements": True, "full_conformance": True})]


def test_modified_installed_export_refuses_before_lookup_or_provision(installed, monkeypatch):
    requirements = installed / "src/brain-core/brain_mcp/requirements.txt"
    requirements.write_text(requirements.read_text() + "\n# unverified edit\n")
    def prohibited(*_args, **_kwargs):
        pytest.fail("modified distribution selected or provisioned runtime")
    monkeypatch.setattr(_venv, "find_existing_requirements_venv", prohibited)
    monkeypatch.setattr(_venv, "ensure_central_venv", prohibited)
    with pytest.raises(ValueError):
        _remote_runtime.client_managed_python(installed)
    with pytest.raises(ValueError):
        _remote_runtime.provision_client_runtime(installed, launcher=Path(sys.executable))


def test_client_runtime_bootstrap_imports_without_optional_packages():
    script = (
        "import sys\n"
        "class RejectOptional:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.split('.')[0] in {'mcp','httpx2','cryptography','truststore'}:\n"
        "            raise RuntimeError('optional runtime imported before managed handoff')\n"
        "sys.meta_path.insert(0, RejectOptional())\n"
        f"sys.path[:0] = {[str(REPO / 'cli'), str(REPO / 'src/brain-core/scripts')]!r}\n"
        "import _remote_runtime\n"
    )
    completed = subprocess.run([sys.executable, "-I", "-S", "-c", script],
        capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""
