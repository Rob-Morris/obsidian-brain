"""Local administrator bootstrap and retained private registration evidence."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import errno
import json
import os
from uuid import uuid4
from types import SimpleNamespace

import pytest

from _application.registry import current_application_catalogue
from _bootstrap import private_files
from _common import hash_key
from _common._yaml import dump_mapping_text, load_mapping_file
from _command_interface import remote_bootstrap
from _command_interface.remote_bootstrap import BootstrapError, BootstrapIncomplete, LocalRemoteAdministration
from _command_interface.remote_credentials import CredentialRegistry, RemoteCredentialError
from brain_connection import EntrySurface
from brain_connection._secrets import validate_secret


@pytest.fixture
def bootstrap(command_vault_clone, tmp_path):
    root = command_vault_clone.vault_root
    raw = {"vault": {"operators": []}}
    path = root / ".brain/config.yaml"
    path.write_text(dump_mapping_text(raw))
    directory = tmp_path.resolve() / "private-operator"
    private_files.create_dir(directory)
    owner = LocalRemoteAdministration(vault_root=root, catalogue=current_application_catalogue())
    def plan(filename="operator.key", operator_id="server-admin"):
        return owner.plan_bootstrap(operator_id=operator_id, key_path=directory / filename)
    return SimpleNamespace(root=root, raw=raw, path=path, directory=directory, owner=owner, plan=plan)


def test_local_bootstrap_preview_is_metadata_only_then_uses_strong_private_key(bootstrap, monkeypatch):
    before = bootstrap.path.read_bytes()
    native = remote_bootstrap.generate_secret
    def forbidden():
        pytest.fail("preview generated a key")
    with monkeypatch.context() as patch:
        patch.setattr(remote_bootstrap, "generate_secret", forbidden)
        plan = bootstrap.plan()
        assert bootstrap.owner.check_bootstrap(plan) == plan
    assert bootstrap.path.read_bytes() == before and not plan.key_path.exists()
    result = bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    key = bootstrap.owner.read_bootstrap_key(key_path=result.key_path, operator_id=result.operator_id)
    assert validate_secret(key) == key and len(key) == 43
    saved = load_mapping_file(bootstrap.path)
    assert saved["vault"]["operators"] == [{"id": "server-admin", "profile": "administrator",
        "auth": {"type": "key", "hash": hash_key(key)}}]
    assert key not in bootstrap.path.read_text() and key not in repr(result) and key not in repr(plan)
    assert json.loads(result.key_path.read_text())["schema"] == "brain.local-operator-key/1"
    assert "credential_id" not in json.loads(result.key_path.read_text())
    if os.name != "nt":
        assert result.key_path.stat().st_mode & 0o777 == 0o600
    actor = bootstrap.owner.require_local_administrator(operator_key=key)
    assert actor.operator_id == result.operator_id and actor.profile == "administrator"
    assert bootstrap.owner.inspect_bootstrap(key_path=result.key_path,
        operator_id=result.operator_id).state == "registered_administrator"
    with pytest.raises(BootstrapError) as caught:
        bootstrap.plan("second.key", "replacement")
    assert caught.value.code == "registered"


def test_generated_local_operator_key_is_not_a_remote_bearer_or_keyless_fallback(bootstrap):
    plan = bootstrap.plan()
    result = bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    key = bootstrap.owner.read_bootstrap_key(key_path=result.key_path, operator_id=result.operator_id)
    registry_directory = bootstrap.directory / "remote-verifiers"
    private_files.create_dir(registry_directory)
    registry = CredentialRegistry(registry_directory)
    with pytest.raises(RemoteCredentialError):
        registry.verify(key, resource_id=str(uuid4()), surface=EntrySurface.CLI)
    with pytest.raises(BootstrapError) as caught:
        bootstrap.owner.require_local_administrator(operator_key=None)
    assert caught.value.code == "authority"


@pytest.mark.parametrize("registration", [
    {"id": "existing", "profile": "administrator", "auth": {"type": "key", "hash": hash_key("existing-key")}},
    {"unrecognised": "registration still prevents bootstrap"},
])
def test_any_existing_registry_entry_refuses_bootstrap_without_takeover(bootstrap, registration):
    raw = deepcopy(bootstrap.raw)
    raw["vault"]["operators"] = [registration]
    bootstrap.path.write_text(dump_mapping_text(raw))
    before = bootstrap.path.read_bytes()
    with pytest.raises(BootstrapError) as caught:
        bootstrap.plan()
    assert caught.value.code == "registered"
    assert bootstrap.path.read_bytes() == before and not (bootstrap.directory / "operator.key").exists()


def test_revision_and_private_parent_identity_change_require_fresh_preview(bootstrap):
    plan = bootstrap.plan()
    changed = deepcopy(bootstrap.raw)
    changed["vault"]["brain_name"] = "changed after preview"
    bootstrap.path.write_text(dump_mapping_text(changed))
    with pytest.raises(BootstrapError) as caught:
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    assert caught.value.code == "stale" and not plan.key_path.exists()
    fresh = bootstrap.plan()
    bootstrap.directory.rmdir()
    private_files.create_dir(bootstrap.directory)
    with pytest.raises(BootstrapError) as caught:
        bootstrap.owner.check_bootstrap(fresh)
    assert caught.value.code == "stale" and not fresh.key_path.exists()


def test_existing_key_output_is_not_adopted_or_overwritten(bootstrap):
    path = bootstrap.directory / "operator.key"
    private_files.create_secret(path, b"pre-existing private data")
    before = path.read_bytes(), bootstrap.path.read_bytes()
    with pytest.raises(BootstrapError) as caught:
        bootstrap.plan()
    assert caught.value.code == "occupied"
    assert (path.read_bytes(), bootstrap.path.read_bytes()) == before


@pytest.mark.parametrize("after_commit", [False, True])
def test_uncertain_registration_preserves_key_and_can_be_inspected_without_replay(bootstrap, monkeypatch, after_commit):
    plan = bootstrap.plan()
    native = remote_bootstrap.safe_write
    def failing(*args, **kwargs):
        if after_commit:
            native(*args, **kwargs)
        raise OSError("fixture write completion is uncertain")
    monkeypatch.setattr(remote_bootstrap, "safe_write", failing)
    with pytest.raises(BootstrapIncomplete) as caught:
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    assert caught.value.registration_attempted
    assert plan.key_path.exists()
    inspection = bootstrap.owner.inspect_bootstrap(key_path=plan.key_path, operator_id=plan.operator_id)
    assert inspection.state == ("registered_administrator" if after_commit else "unregistered")
    assert "fixture write" not in str(caught.value)
    assert bootstrap.owner.read_bootstrap_key(key_path=plan.key_path, operator_id=plan.operator_id)
    with pytest.raises(BootstrapError):
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)


def test_partial_private_publication_never_attempts_registration(bootstrap, monkeypatch):
    plan = bootstrap.plan()
    native = private_files.create_secret
    before = bootstrap.path.read_bytes()
    def failing(path, data):
        native(path, data)
        raise private_files.PrivateFileError(errno.EACCES, "fixture post-publication failure")
    monkeypatch.setattr(private_files, "create_secret", failing)
    with pytest.raises(BootstrapIncomplete) as caught:
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    assert caught.value.registration_attempted is False
    assert bootstrap.path.read_bytes() == before and plan.key_path.exists()
    assert bootstrap.owner.inspect_bootstrap(key_path=plan.key_path, operator_id=plan.operator_id).state == "unregistered"


def test_competing_local_bootstraps_cannot_replace_first_registration(bootstrap):
    first, second = bootstrap.plan("first.key", "first"), bootstrap.plan("second.key", "second")
    def apply(plan):
        try:
            return bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
        except BootstrapError as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(apply, plan) for plan in (first, second)]
        results = [attempt.result(timeout=5) for attempt in attempts]
    winners = [result for result in results if not isinstance(result, BootstrapError)]
    assert len(winners) == 1
    assert len(load_mapping_file(bootstrap.path)["vault"]["operators"]) == 1
    assert sum(plan.key_path.exists() for plan in (first, second)) == 1
    assert bootstrap.owner.inspect_bootstrap(key_path=winners[0].key_path,
        operator_id=winners[0].operator_id).state == "registered_administrator"


def test_current_explicit_administrator_rule_is_rechecked_after_bootstrap(bootstrap):
    plan = bootstrap.plan()
    result = bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    key = bootstrap.owner.read_bootstrap_key(key_path=result.key_path, operator_id=result.operator_id)
    raw = load_mapping_file(bootstrap.path)
    raw["vault"]["operators"][0]["profile"] = "reader"
    bootstrap.path.write_text(dump_mapping_text(raw))
    with pytest.raises(BootstrapError) as caught:
        bootstrap.owner.require_local_administrator(operator_key=key)
    assert caught.value.code == "authority"
    assert bootstrap.owner.inspect_bootstrap(key_path=result.key_path, operator_id=result.operator_id).state == "conflict"


def test_private_key_output_inside_vault_or_broad_parent_refuses_without_repair(bootstrap):
    inside = bootstrap.root / ".brain/local/private-bootstrap"
    private_files.create_dir(inside)
    with pytest.raises((BootstrapError, OSError, ValueError)):
        bootstrap.owner.plan_bootstrap(operator_id="server-admin", key_path=inside / "operator.key")
    assert not (inside / "operator.key").exists()
    if os.name != "nt":
        bootstrap.directory.chmod(0o755)
        with pytest.raises(OSError):
            bootstrap.plan()
        assert bootstrap.directory.stat().st_mode & 0o777 == 0o755


def test_bootstrap_retains_registration_when_outer_lock_release_fails(bootstrap, monkeypatch):
    from remote_admin_test_support import fail_after_lock_release
    plan = bootstrap.plan()
    monkeypatch.setattr(remote_bootstrap, "vault_mutation_lock",
        fail_after_lock_release(remote_bootstrap.vault_mutation_lock))
    with pytest.raises(BootstrapIncomplete) as caught:
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    assert caught.value.registration_attempted and caught.value.key_path == plan.key_path
    assert bootstrap.owner.inspect_bootstrap(key_path=plan.key_path,
        operator_id=plan.operator_id).state == "registered_administrator"
    assert "modelled" not in str(caught.value)


def test_bootstrap_prepublication_lock_failure_is_not_outcome_unknown(bootstrap, monkeypatch):
    from contextlib import contextmanager
    @contextmanager
    def unavailable(*_args, **_kwargs):
        raise OSError("modelled acquisition failure")
        yield
    plan = bootstrap.plan()
    monkeypatch.setattr(remote_bootstrap, "vault_mutation_lock", unavailable)
    with pytest.raises(OSError):
        bootstrap.owner.apply_bootstrap(plan, expected_revision=plan.revision)
    assert not plan.key_path.exists()
    assert bootstrap.plan() == plan
