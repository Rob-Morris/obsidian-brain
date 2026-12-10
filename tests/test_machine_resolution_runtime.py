"""Machine-level Brain resolution runtime deployment and payload tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _machine.resolve_brain import RESOLUTION_RUNTIME_VERSION as ENTRY_VERSION
from _machine.resolve_brain import resolve_payload
from _machine.resolution_runtime import (
    _DEPLOY_FILES,
    RESOLUTION_RUNTIME_VERSION as DEPLOY_VERSION,
    deployed_version,
    ensure_resolution_runtime,
    resolution_runtime_entry,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "src" / "brain-core" / "scripts"


def test_resolution_runtime_version_constants_stay_in_sync():
    assert ENTRY_VERSION == DEPLOY_VERSION


def test_resolution_runtime_deploys_stdlib_resolver_and_version_stamp(tmp_path, monkeypatch):
    runtime_root = tmp_path / "runtime"

    result = ensure_resolution_runtime(SCRIPTS_DIR, runtime_root=runtime_root)

    assert result["status"] == "changed"
    assert result["entry"] == str(resolution_runtime_entry(runtime_root))
    assert deployed_version(runtime_root) == result["version"]
    assert (runtime_root / "resolve_brain.py").is_file()
    assert (runtime_root / "_portable_path.py").is_file()
    assert (runtime_root / "_text_content.py").is_file()
    assert (runtime_root / "_common" / "_text_encoding.py").is_file()
    assert (runtime_root / "_bootstrap" / "workspace_binding.py").is_file()
    assert (runtime_root / "_bootstrap" / "owned_paths.py").is_file()
    assert (runtime_root / "_common" / "_vault.py").is_file()
    assert not (runtime_root / "_common" / "__init__.py").exists()

    second = ensure_resolution_runtime(SCRIPTS_DIR, runtime_root=runtime_root)
    assert second["status"] == "noop"

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    proc = subprocess.run(
        [sys.executable, str(runtime_root / "resolve_brain.py"), "--start-dir", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["status"] == "degraded"
    assert payload["vault_root"] is None
    assert payload["session_resolution"]["code"] == "no_brain"


@pytest.mark.parametrize("missing_source", ("_common/_vault.py", "_common/_text_encoding.py", "_text_content.py", "_bootstrap/owned_paths.py"))
def test_resolution_runtime_refuses_partial_deploy_when_source_closure_missing(tmp_path, missing_source):
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS_DIR, scripts)
    missing = scripts / missing_source
    missing.unlink()
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    existing_entry = runtime_root / "resolve_brain.py"
    existing_entry.write_text("old runtime\n")

    result = ensure_resolution_runtime(scripts, runtime_root=runtime_root)

    assert result["status"] == "error"
    assert missing_source in result["message"]
    assert result["changed_files"] == []
    assert existing_entry.read_text() == "old runtime\n"
    assert deployed_version(runtime_root) is None


def test_resolution_runtime_refreshes_owned_paths_without_version_change(tmp_path):
    scripts = tmp_path / "scripts"
    for relative, _destination in _DEPLOY_FILES:
        source = scripts / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPTS_DIR / relative, source)
    runtime_root = tmp_path / "runtime"
    ensure_resolution_runtime(scripts, runtime_root=runtime_root)
    version = deployed_version(runtime_root)
    relative = "_bootstrap/owned_paths.py"
    source = scripts / relative
    source.write_bytes(source.read_bytes() + b"\n# Synthetic dependency refresh.\n")

    result = ensure_resolution_runtime(scripts, runtime_root=runtime_root)

    assert result["status"] == "changed"
    assert result["changed_files"] == [relative]
    assert (runtime_root / relative).read_bytes() == source.read_bytes()
    assert deployed_version(runtime_root) == version
    assert ensure_resolution_runtime(scripts, runtime_root=runtime_root)["status"] == "noop"


def test_deployed_resolution_runtime_import_closure_is_self_contained(tmp_path):
    runtime_root = tmp_path / "runtime"
    ensure_resolution_runtime(SCRIPTS_DIR, runtime_root=runtime_root)
    # Importing every deployed module proves each one's module-level imports
    # are themselves deployed (or standard library).
    modules = sorted(
        dest.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        for _source, dest in _DEPLOY_FILES
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib\n" + "".join(f"importlib.import_module({name!r})\n" for name in modules),
        ],
        cwd=runtime_root,
        env={"PYTHONPATH": str(runtime_root)},
        capture_output=True,
        text=True,
    )

    assert proc.returncode == 0, proc.stderr
    assert not (runtime_root / "_common" / "__init__.py").exists()


def test_deployed_resolution_runtime_resolves_registered_workspace_brain(tmp_path, monkeypatch):
    runtime_root = tmp_path / "runtime"
    ensure_resolution_runtime(SCRIPTS_DIR, runtime_root=runtime_root)
    home = tmp_path / "home"
    home.mkdir()
    xdg = tmp_path / "xdg"
    registry = xdg / "brain" / "vaults"
    registry.parent.mkdir(parents=True)
    vault = tmp_path / "brain"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core" / "VERSION").write_text("1.0.0\n")
    registry.write_text(f"brain\tlocal\t{vault}\n")
    workspace = tmp_path / "workspace"
    (workspace / ".brain" / "local").mkdir(parents=True)
    (workspace / ".brain" / "local" / "workspace.yaml").write_text("brain: brain\nslug: ws\n")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(workspace))
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    proc = subprocess.run(
        [sys.executable, str(runtime_root / "resolve_brain.py"), "--start-dir", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)

    assert payload["status"] == "ok"
    assert payload["target"] == {
        "kind": "local",
        "vault_root": str(vault),
        "workspace_dir": str(workspace),
        "source": "workspace_env",
    }


def test_resolve_payload_uses_real_error_code_and_degraded_session_shape(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BRAIN_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    payload = resolve_payload(start_dir=tmp_path)

    assert payload["status"] == "degraded"
    assert payload["recovery_class"] == "session_resolution"
    assert payload["vault_root"] is None
    assert payload["session_resolution"]["code"] == "no_brain"
    assert payload["session_resolution"]["context"] == {
        "workspace_env": None,
        "vault_root_env": None,
        "start_dir": str(tmp_path),
        "workspace_anchor_explicit": False,
        "vault_root_explicit": False,
    }


def test_resolve_payload_surfaces_invalid_binding_from_malformed_workspace_manifest(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    manifest_dir = workspace / ".brain" / "local"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "workspace.yaml").write_text("\tbrain: broken\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(workspace))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    payload = resolve_payload(start_dir=tmp_path)

    assert payload["status"] == "degraded"
    assert payload["recovery_class"] == "session_resolution"
    assert payload["vault_root"] is None
    assert payload["session_resolution"]["code"] == "invalid_binding"
    # The ladder reports the shared classifier's reason and its message.
    assert payload["message"].startswith(f"The workspace manifest {manifest_dir / 'workspace.yaml'} is malformed")
    assert payload["session_resolution"]["context"]["workspace_env"] == str(workspace)


@pytest.mark.parametrize("manifest", [
    "schema_version: 1\nlinks:\n  workspace: hub\n",
    "links:\n  workspace: hub\n",
])
def test_resolve_payload_refuses_a_brainless_workspace_link_without_fallback(tmp_path, monkeypatch, manifest):
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    manifest_dir = workspace / ".brain" / "local"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "workspace.yaml").write_text(manifest)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(workspace))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    payload = resolve_payload(start_dir=tmp_path)

    assert payload["vault_root"] is None
    assert payload["session_resolution"]["code"] == "invalid_binding"
    # The classifier's first unmet requirement: the link names no Brain the ladder could resolve.
    assert "is malformed at " in payload["message"]


def test_resolve_payload_treats_slug_only_manifest_as_missing_binding(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    manifest_dir = workspace / ".brain" / "local"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "workspace.yaml").write_text("slug: workspace-only\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRAIN_WORKSPACE_DIR", str(workspace))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    payload = resolve_payload(start_dir=tmp_path)

    assert payload["status"] == "degraded"
    assert payload["recovery_class"] == "session_resolution"
    assert payload["vault_root"] is None
    assert payload["session_resolution"]["code"] == "no_brain"
    context = payload["session_resolution"]["context"]
    assert context["workspace_env"] == str(workspace)
    assert context["workspace_anchor_explicit"] is True
    assert payload["message"].startswith(f"The selected folder {workspace} has no workspace binding.")
    details = payload["session_resolution"]["details"]
    assert details["reason"] == "unbound"
    # No command fixes an unbound folder, so the recovery is its manual fix, not a guessed command.
    assert payload["recovery"]["action"] == details["manual_fix"]


def test_no_anchor_stale_default_gets_combined_workspace_and_machine_guidance(tmp_path, monkeypatch):
    home = tmp_path / "home"
    default_dir = home / ".config" / "brain"
    default_dir.mkdir(parents=True)
    (default_dir / "default").write_text("missing-brain\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BRAIN_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)

    payload = resolve_payload(start_dir=tmp_path)

    assert payload["status"] == "degraded"
    assert payload["session_resolution"]["code"] == "stale_binding"
    action = payload["recovery"]["action"]
    assert "workspace" in action
    assert "machine default Brain" in action


# Imports in deployed modules that the closure deliberately omits: each is
# reached only from code the resolver never runs. Any other import outside the
# closure, at module level or inside a function, fails the test below.
_UNDEPLOYED_IMPORTS = {
    # Checks 3 to 5 read the hub and workspace registries of a selected Brain;
    # the resolver selects none, so the ladder stops at the Brain check.
    ("_bootstrap.workspace_validity", "_observe_hub"): {"_common._router"},
    ("_bootstrap.workspace_validity", "_workspace_registry_state"): {"_bootstrap.diagnostics"},
    ("_bootstrap.workspace_validity", "_observe_claims"): {"workspace_registry", "_bootstrap.diagnostics"},
    ("_bootstrap.workspace_validity", "_observe_registration"): {"workspace_registry", "_bootstrap.diagnostics"},
    ("_common._workspace", "workspace_reference"): {"_common._artefacts"},
    ("_common._workspace", "indexed_workspace_fields"): {"_common._artefacts"},
    ("_common._workspace", "validate_ownership"): {"_common._artefacts"},
    ("_common._workspace", "is_terminal"): {"_common._artefacts"},
    ("_common._workspace", "validate_default_parent"): {"_common._artefacts"},
    # Stale-row removal analysis reads MCP and approval state; the resolver
    # passes REMOVAL_UNCHECKED, so a stale row names no command instead.
    ("vault_registry", "_removal_refusal"): {"_bootstrap.machine_cli"},
    ("vault_registry", "stale_guidance"): {"_bootstrap.machine_cli"},
    ("vault_registry", "_require_no_mcp_integrations"): {
        "_bootstrap.file_transaction", "_bootstrap.mcp_registration", "_bootstrap.mcp_inventory"},
    # Registry writers and the module's own CLI; the resolver only reads.
    ("vault_registry", "unregister_action"): {"_bootstrap.mcp_registration"},
    ("vault_registry", "prune_action"): {"_bootstrap.mcp_registration"},
    ("vault_registry", "main"): {"_bootstrap.machine_cli"},
}


def _deployed_imports():
    """Every import in every deployed module, with the function it sits in, resolved to a module name."""
    import ast

    deployed = {dest.removesuffix(".py").removesuffix("/__init__").replace("/", ".") for _src, dest in _DEPLOY_FILES}

    def is_module(name):
        path = SCRIPTS_DIR / name.replace(".", "/")
        return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file() or path.is_dir()

    found = []
    for source, dest in _DEPLOY_FILES:
        module = dest.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        package = module if dest.endswith("__init__.py") else module.rpartition(".")[0]

        def visit(node, function):
            for child in ast.iter_child_nodes(node):
                scope = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
                if isinstance(child, ast.Import):
                    found.extend((module, scope, alias.name) for alias in child.names)
                elif isinstance(child, ast.ImportFrom):
                    if child.level:
                        parts = package.split(".") if package else []
                        parts = parts[:len(parts) - (child.level - 1)]
                        base = ".".join(parts + ([child.module] if child.module else []))
                    else:
                        base = child.module
                    found.append((module, scope, base))
                    # ``from package import submodule`` imports that submodule too.
                    found.extend((module, scope, f"{base}.{alias.name}") for alias in child.names
                                 if is_module(f"{base}.{alias.name}"))
                visit(child, scope)

        visit(ast.parse((SCRIPTS_DIR / source).read_text()), "<module>")
    return deployed, found


def test_every_import_in_the_deployed_closure_is_deployed_or_deliberately_unreached():
    deployed, found = _deployed_imports()
    packages = {name.rpartition(".")[0] for name in deployed}
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    missing = sorted({(module, scope, name) for module, scope, name in found
                      if name.split(".")[0] not in stdlib and name not in deployed and name not in packages
                      and name not in _UNDEPLOYED_IMPORTS.get((module, scope), ())})
    assert missing == []
    # A stale allowance would hide nothing, but it would claim a reachability argument nobody re-checked.
    used = {(module, scope, name) for module, scope, name in found}
    stale = sorted((key, name) for key, names in _UNDEPLOYED_IMPORTS.items() for name in names
                   if (*key, name) not in used)
    assert stale == []


def _resolver_case(tmp_path, case):
    """A machine and a workspace folder that the deployed resolver refuses with ``case``'s reason."""
    xdg = tmp_path / "xdg"
    registry = xdg / "brain" / "vaults"
    registry.parent.mkdir(parents=True)
    ghost = tmp_path / "ghost"
    ghost.mkdir()
    rows = {"stale": f"ghost\tlocal\t{ghost}\n", "remote": "faraway\tremote\thttps://brain.example/faraway\n"}
    manifest = {
        "brain_unregistered": "schema_version: 1\nbrain: nowhere\nslug: ws\n",
        "brain_stale": "schema_version: 1\nbrain: ghost\nslug: ws\n",
        "brain_mismatch": "schema_version: 1\nbrain: faraway\nslug: ws\n",
        "vault_registry_unreadable": "schema_version: 1\nbrain: anything\nslug: ws\n",
        "malformed_binding": "links:\n  workspace: ws\n",
        "malformed_manifest": "\tbrain: broken\n",
        "manifest_unreadable": "schema_version: 1\nbrain: nowhere\nslug: ws\n",
        "unbound": "schema_version: 1\n",
    }[case]
    if case == "vault_registry_unreadable":
        registry.write_bytes(b"\xff\xfe not utf-8\n")
    else:
        registry.write_text("".join(rows.values()))
    workspace = tmp_path / "workspace"
    path = workspace / ".brain" / "local" / "workspace.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(manifest)
    if case == "manifest_unreadable":
        path.chmod(0)
    return xdg, workspace


@pytest.mark.parametrize("case,code", [
    ("brain_unregistered", "stale_binding"),
    ("brain_stale", "stale_binding"),
    ("brain_mismatch", "stale_binding"),
    ("vault_registry_unreadable", "filesystem_access"),
    ("malformed_binding", "invalid_binding"),
    ("malformed_manifest", "invalid_binding"),
    pytest.param("manifest_unreadable", "filesystem_access", marks=pytest.mark.skipif(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs POSIX permissions that bind the current user")),
    ("unbound", "no_brain"),
])
def test_the_deployed_resolver_reports_each_ladder_reason_as_json(tmp_path, case, code):
    runtime_root = tmp_path / "runtime"
    ensure_resolution_runtime(SCRIPTS_DIR, runtime_root=runtime_root)
    xdg, workspace = _resolver_case(tmp_path, case)
    home = tmp_path / "home"
    home.mkdir()
    environment = {"HOME": str(home), "XDG_CONFIG_HOME": str(xdg), "BRAIN_WORKSPACE_DIR": str(workspace),
                   "PATH": os.environ.get("PATH", "")}
    try:
        proc = subprocess.run(
            [sys.executable, "-s", "-E", str(runtime_root / "resolve_brain.py"), "--start-dir", str(tmp_path), "--json"],
            capture_output=True, text=True, env=environment,
        )
    finally:
        (workspace / ".brain" / "local" / "workspace.yaml").chmod(0o600)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert (payload["status"], payload["vault_root"]) == ("degraded", None)
    resolution = payload["session_resolution"]
    details = resolution["details"]
    assert (resolution["code"], details["reason"], details["folder"]) == (code, case, str(workspace))
    # The message is the builders' message: it ends with the fix the details name.
    assert payload["message"].endswith(details["manual_fix"] or f"Run {details['remediation_command']}.")
    assert payload["recovery"]["command"] == details["remediation_command"]
    assert bool(details["next_commands"]) != bool(details["manual_fix"])
    if case == "brain_stale":
        # The resolver cannot analyse removals, so it names no command and leaves the recovery to brain list.
        assert details["next_commands"] == [] and payload["recovery"]["command"] == ""
        assert "brain list names its recovery" in details["manual_fix"]
