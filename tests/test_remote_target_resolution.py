"""inert typed installed targets reuse the local resolution ladder."""

from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

import vault_registry
from _bootstrap import private_files, workspace_binding
from _bootstrap.connection_reference import ConnectionReference, ConnectionReferenceError
from _bootstrap.connection_installation import (
    ConnectionInstallationError, install_staged_profile, load_installed_profile,
)
from brain_connection import ConnectionProfile, stage_profile
from brain_test_support import folder_tree


REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.delenv("BRAIN_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("BRAIN_VAULT_ROOT", raising=False)
    profile = ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    reference = ConnectionReference.new()
    start = tmp_path / "outside"
    start.mkdir()
    return config, state, profile, reference, start


def installed(machine, alias="remote"):
    _, _, profile, reference, _ = machine
    return install_staged_profile(reference, stage_profile(profile.to_json()), brain_id=alias)


def default(config, alias):
    (config / "brain").mkdir(exist_ok=True)
    (config / "brain/default").write_text(alias + "\n")


def workspace(root, alias=None):
    root.mkdir(parents=True)
    metadata = root / ".brain/local"
    metadata.mkdir(parents=True)
    (metadata / "workspace.yaml").write_text(("brain: " + alias + "\n" if alias else "") + "slug: project\n")
    return root


def vault(root):
    (root / ".brain-core").mkdir(parents=True)
    (root / ".brain-core/VERSION").write_text("1.0.0\n")
    return root


def test_reference_is_canonical_immutable_local_metadata_and_not_a_url(machine):
    config, state, _, reference, _ = machine
    assert reference.registry_value == "connection:" + reference.connection_id
    assert reference.profile_path == config / "brain/connections" / (reference.connection_id + ".json")
    assert reference.private_directory == state / "brain/connections" / reference.connection_id
    assert ConnectionReference.from_registry_value(reference.registry_value) == reference
    assert not hasattr(reference, "vault_root") and not hasattr(reference, "endpoint")
    with pytest.raises(FrozenInstanceError):
        reference.connection_id = str(uuid4())


@pytest.mark.parametrize("value", ["https://brain.example", "/tmp/profile.json", "opaque-old-row",
    "connection:../profile", "connection:{12345678-1234-1234-1234-123456789abc}",
    "connection:12345678-1234-1234-1234-123456789ABC", "connection:12345678123412341234123456789abc"])
def test_reserved_rows_never_become_endpoint_or_path_targets(value):
    with pytest.raises(ConnectionReferenceError):
        ConnectionReference.from_registry_value(value)


def test_explicit_import_publishes_only_public_profile_and_exact_alias_without_default(machine):
    config, state, profile, reference, _ = machine
    result = installed(machine)
    assert result.profile_created and result.registry_changed
    assert load_installed_profile(reference) == profile
    assert not state.exists()
    assert not (config / "brain/default").exists()
    entry = vault_registry.load_registry_entries()["remote"]
    assert (entry.kind, entry.value) == ("remote", reference.registry_value)
    assert vault_registry.require_live("remote") is None
    assert vault_registry.resolve("remote") is None
    again = installed(machine)
    assert not again.profile_created and not again.registry_changed


def test_explicit_installed_default_and_listing_do_not_claim_network_health(machine):
    config, _, _, reference, start = machine
    installed(machine)
    assert vault_registry.list_entries()[0]["status"] == vault_registry.STATUS_INSTALLED_PROFILE
    assert vault_registry.set_default_action("remote").changed
    assert (config / "brain/default").read_text().strip() == "remote"
    assert workspace_binding._resolve_installed_target(workspace_env=None,
        vault_root_env=None, start_dir=start).connection == reference
    reference.profile_path.unlink()
    assert vault_registry.list_entries()[0]["status"] == vault_registry.STATUS_UNAVAILABLE_PROFILE
    with pytest.raises(vault_registry.RegistryConflictError):
        vault_registry.set_default_action("remote")


def test_remote_default_refuses_unimplemented_managed_approval_transition(machine, monkeypatch):
    from _bootstrap import machine_cli
    config, _, _, _, _ = machine
    installed(machine)
    monkeypatch.setattr(machine_cli, "approval_records_present", lambda: True)
    before = Path(vault_registry.registry_path()).read_bytes()
    with pytest.raises(vault_registry.RegistryConflictError, match="managed approval"):
        vault_registry.set_default_action("remote")
    assert not (config / "brain/default").exists()
    assert Path(vault_registry.registry_path()).read_bytes() == before


def test_staged_import_and_preview_have_no_filesystem_effect(machine):
    config, state, profile, reference, _ = machine
    staged = stage_profile(profile.to_json())
    assert not staged.independently_verified
    assert vault_registry._preview_connection_registration(reference, "remote").changed
    assert list(config.iterdir()) == [] and not state.exists()


def test_import_refuses_a_private_namespace_that_the_alias_cannot_reconstruct(machine, tmp_path):
    config, state, profile, reference, _ = machine
    foreign = replace(reference, private_state_root=tmp_path / "different-state")
    with pytest.raises(vault_registry.RegistryConflictError):
        install_staged_profile(foreign, stage_profile(profile.to_json()), brain_id="remote")
    assert list(config.iterdir()) == [] and not state.exists()
    assert not foreign.private_state_root.exists()
    assert vault_registry.load_registry_entries() == {}


def test_import_cannot_replace_profile_or_local_alias_silently(machine):
    config, _, profile, reference, start = machine
    installed(machine)
    altered = replace(profile, endpoint="https://different.example")
    with pytest.raises(ConnectionInstallationError) as failure:
        install_staged_profile(reference, stage_profile(altered.to_json()), brain_id="remote")
    assert failure.value.code == "conflict" and load_installed_profile(reference) == profile
    local = vault(start / "local")
    vault_registry.register(local, brain_id="local")
    fresh = ConnectionReference.new()
    with pytest.raises(vault_registry.RegistryConflictError):
        install_staged_profile(fresh, stage_profile(profile.to_json()), brain_id="local")
    assert not fresh.profile_path.exists()
    assert vault_registry.require_live("local") == str(local.resolve())


def test_private_typed_default_selection_has_no_local_vault_field_and_local_route_stays_precise(machine):
    config, _, _, reference, start = machine
    installed(machine)
    # Writer activation is intentionally deferred: model a future explicit pointer.
    default(config, "remote")
    target = workspace_binding._resolve_installed_target(workspace_env=None,
        vault_root_env=None, start_dir=start)
    assert isinstance(target, workspace_binding.RemoteBrainTarget)
    assert target.connection == reference and target.source == "registry_default"
    assert not hasattr(target, "vault_root")
    with pytest.raises(workspace_binding.WorkspaceBindingError, match="requires.*local") as failure:
        workspace_binding.resolve_brain_target(workspace_env=None, vault_root_env=None, start_dir=start)
    assert failure.value.rung == "registry_default"


@pytest.mark.parametrize("explicit", [True, False])
def test_typed_workspace_route_precedes_different_default_without_copying_ladder(machine, explicit):
    config, _, _, reference, start = machine
    installed(machine)
    local = vault(start / "local-default")
    vault_registry.register(local, brain_id="local")
    vault_registry.set_default("local")
    project = workspace(start / "project", "remote")
    nested = project / "nested"
    nested.mkdir()
    target = workspace_binding._resolve_installed_target(workspace_env=str(project) if explicit else None,
        vault_root_env=None, start_dir=nested)
    assert target.connection == reference and target.workspace_dir == str(project)
    assert target.source == ("workspace_env" if explicit else "workspace_binding")


@pytest.mark.parametrize("bad", ["missing-profile", "opaque-url"])
def test_asserted_invalid_remote_stops_at_workspace_and_never_uses_local_default(machine, bad):
    config, _, _, reference, start = machine
    installed(machine)
    if bad == "missing-profile":
        reference.profile_path.unlink()
    else:
        rows = vault_registry.load_registry_entries()
        rows["remote"] = vault_registry.RegistryEntry("remote", "remote", "https://untrusted.example")
        vault_registry._save_registry_entries(rows)
    local = vault(start / "local")
    vault_registry.register(local, brain_id="local")
    vault_registry.set_default("local")
    project = workspace(start / "project", "remote")
    with pytest.raises(workspace_binding.WorkspaceBindingError) as failure:
        workspace_binding._resolve_installed_target(workspace_env=str(project),
            vault_root_env=None, start_dir=start)
    assert failure.value.rung == "workspace_env" and failure.value.code == "stale_binding"


def test_missing_explicit_workspace_binding_cannot_adopt_remote_default(machine):
    config, _, _, _, start = machine
    installed(machine)
    default(config, "remote")
    project = workspace(start / "unbound")
    with pytest.raises(workspace_binding.WorkspaceBindingError) as failure:
        workspace_binding._resolve_installed_target(workspace_env=str(project),
            vault_root_env=None, start_dir=start)
    assert failure.value.rung == "workspace_env" and failure.value.code == "no_brain"


def test_remote_target_resolution_writes_nothing_and_takes_no_registry_lock(machine, tmp_path, monkeypatch):
    config, _, _, reference, start = machine
    installed(machine)
    default(config, "remote")
    def prohibited():
        pytest.fail("target resolution took a registry mutation lock")
    monkeypatch.setattr(vault_registry, "_locked", prohibited)
    before = folder_tree(tmp_path)
    assert workspace_binding._resolve_installed_target(workspace_env=None,
        vault_root_env=None, start_dir=start).connection == reference
    assert folder_tree(tmp_path) == before


@pytest.mark.parametrize("explicit", [True, False])
def test_higher_priority_local_binding_precedes_invalid_remote_vault_environment(machine, explicit):
    _, _, _, _, start = machine
    local = vault(start / "local")
    vault_registry.register(local, brain_id="local")
    project = workspace(start / "project", "local")
    target = workspace_binding._resolve_installed_target(
        workspace_env=str(project) if explicit else None,
        vault_root_env="https://brain.example", start_dir=project)
    assert isinstance(target, workspace_binding.BrainTarget)
    assert Path(target.vault_root) == local


def test_bare_typed_resolver_carries_reference_without_parsing_profile_bytes(machine):
    config, _, _, reference, start = machine
    reference.profile_path.parent.mkdir(parents=True)
    private_files.create_secret(reference.profile_path, b"intentionally not parsed by bare bootstrap")
    vault_registry._register_connection_action(reference, "remote")
    default(config, "remote")
    target = workspace_binding._resolve_installed_target(workspace_env=None,
        vault_root_env=None, start_dir=start)
    assert target.connection == reference
    with pytest.raises(ConnectionInstallationError):
        load_installed_profile(target.connection)


def test_symlinked_profile_never_selects_or_installs(machine, tmp_path):
    _, _, _, reference, _ = machine
    installed(machine)
    original = reference.profile_path.read_bytes()
    reference.profile_path.unlink()
    external = tmp_path / "external-profile"
    private_files.create_secret(external, original)
    reference.profile_path.symlink_to(external)
    with pytest.raises(ConnectionReferenceError):
        reference.require_installed()
    with pytest.raises(ConnectionInstallationError):
        load_installed_profile(reference)
    assert external.read_bytes() == original


def test_publication_error_never_registers_or_loads_credentials(machine, monkeypatch):
    _, state, _, reference, _ = machine
    create = private_files.create_secret
    def publish_then_fail(path, data):
        create(path, data)
        raise private_files.PrivateFileError(13, "storage confirmation failed")
    monkeypatch.setattr(private_files, "create_secret", publish_then_fail)
    with pytest.raises(ConnectionInstallationError) as failure:
        installed(machine)
    assert failure.value.code == "publication_uncertain"
    assert reference.profile_path.exists()
    assert vault_registry.load_registry_entries() == {} and not state.exists()


def test_registration_race_preserves_installed_profile_and_conflicting_local_row(machine, monkeypatch):
    _, _, profile, reference, start = machine
    local = vault(start / "local")
    register = vault_registry._register_connection_action
    def conflicting(*args, **kwargs):
        vault_registry.register(local, brain_id="remote")
        return register(*args, **kwargs)
    monkeypatch.setattr(vault_registry, "_register_connection_action", conflicting)
    with pytest.raises(ConnectionInstallationError) as failure:
        installed(machine)
    assert failure.value.code == "registration_unconfirmed"
    assert load_installed_profile(reference) == profile
    assert vault_registry.require_live("remote") == str(local.resolve())


@pytest.mark.parametrize("value", ["https://brain.example", "brain://somewhere", "connection:" + str(uuid4())])
@pytest.mark.parametrize("resolver", [workspace_binding.resolve_brain_target, workspace_binding._resolve_installed_target])
def test_vault_environment_never_interprets_connection_text_as_a_local_path(machine, value, resolver):
    config, _, _, _, start = machine
    local = vault(start / "local")
    vault_registry.register(local, brain_id="local")
    vault_registry.set_default("local")
    with pytest.raises(workspace_binding.WorkspaceBindingError) as failure:
        resolver(workspace_env=None,
            vault_root_env=value, start_dir=start)
    assert failure.value.rung == "vault_root_env" and failure.value.code == "invalid_binding"


def test_typed_target_import_is_stdlib_only():
    script = (
        "import sys\n"
        "class RejectOptional:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.split('.')[0] in {'mcp','httpx2','cryptography','truststore'}:\n"
        "            raise RuntimeError('optional package imported by bare target resolution')\n"
        "sys.meta_path.insert(0, RejectOptional())\n"
        f"sys.path.insert(0, {str(REPO / 'src/brain-core/scripts')!r})\n"
        "from _bootstrap.connection_reference import ConnectionReference\n"
        "from _bootstrap.workspace_binding import _resolve_installed_target\n"
    )
    result = subprocess.run([sys.executable, "-I", "-S", "-c", script],
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
