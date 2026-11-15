"""Setup state/selection/reconciliation tests; native Linux proof is separate."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import os

import pytest

from _application.preparation import content_digest
from _application.receipts import ReceiptOwnership
from _bootstrap import private_files
from _bootstrap.file_lock import MutationLockError
from _command_interface import remote_setup
from _command_interface.remote_setup import LocalRemoteSetup, RemoteSetupError, RemoteSetupIncomplete
from _command_interface.remote_managed import LinuxServiceAccount, ManagedHostError, unit_name
from _command_interface.remote_host import RemoteHost, read_host_configuration, _generation_record, _record_bytes, _read_record
from _command_interface.remote_journal import RemoteOperationJournal, JournalOwner
from brain_connection._secrets import generate_secret, secret_digest
from remote_admin_test_support import administration
from remote_test_support import hosted


@pytest.fixture
def setup(administration, monkeypatch):
    fixture = administration
    executable = fixture.parent / "brain"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    info = executable.stat()
    account = LinuxServiceAccount("brainfixture", 1234, 1234, "brainfixture", (1234,), fixture.parent,
        executable, (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    monkeypatch.setattr(remote_setup, "_linux", lambda: None)
    monkeypatch.setattr(remote_setup, "inspect_service_account", lambda *_args, **_kwargs: account)
    owner = LocalRemoteSetup(vault_root=fixture.hosted.root, catalogue=fixture.catalogue)
    return SimpleNamespace(**vars(fixture), setup=owner, account=account, executable=executable)


def test_generated_setup_preview_writes_nothing_and_apply_prepares_explicit_unit(setup, monkeypatch):
    fixture = setup
    native = remote_setup.create_generated_authority
    with monkeypatch.context() as patch:
        patch.setattr(remote_setup, "create_generated_authority", lambda *_args, **_kwargs: pytest.fail("preview created key"))
        plan = fixture.setup.plan_setup(operator_key="local-one", service_account="brainfixture",
            executable=fixture.executable, state_directory=fixture.parent / "new-service",
            endpoint="https://127.0.0.1:8443/brain", bind_address="127.0.0.1", port=8443,
            confirmed_names=("127.0.0.1",))
        assert fixture.setup.check_setup(plan, operator_key="local-one") == plan
    assert not plan.state_directory.exists() and not plan.authority_directory.exists()
    result = fixture.setup.apply_setup(plan, operator_key="local-one", expected_revision=plan.revision)
    assert result.status == "prepared" and result.unit_installation_required
    assert result.unit_output.is_file()
    assert result.profile_output.is_file()
    from brain_connection import ConnectionProfile
    assert ConnectionProfile.from_json(result.profile_output.read_bytes()).fingerprint == result.profile_fingerprint
    unit = result.unit_output.read_text()
    assert "User=brainfixture" in unit and "TimeoutStopSec=infinity" in unit
    assert "KillMode=mixed" in unit and "SendSIGKILL=no" in unit
    assert "ProtectControlGroups=yes" in unit and "Delegate=no" in unit
    assert "remote serve --state" in unit and "--operator-key" not in unit
    selected = read_host_configuration(plan.state_directory)
    assert selected.profile.resource_id == plan.resource_id
    assert list((plan.state_directory / "generations").iterdir()) == []


def test_setup_failure_keeps_private_candidate_and_never_claims_host_ready(setup, monkeypatch):
    plan = setup.setup.plan_setup(operator_key="local-one", service_account="brainfixture",
        executable=setup.executable, state_directory=setup.parent / "new-service",
        endpoint="https://127.0.0.1:8443/brain", bind_address="127.0.0.1", port=8443,
        confirmed_names=("127.0.0.1",))
    monkeypatch.setattr(remote_setup, "initialize_host_state", lambda *_args: (_ for _ in ()).throw(OSError("fixture")))
    with pytest.raises(RemoteSetupIncomplete) as caught:
        setup.setup.apply_setup(plan, operator_key="local-one", expected_revision=plan.revision)
    assert caught.value.phase == "host-state" and caught.value.completed == ("authority",)
    assert plan.authority_directory.is_dir() and not plan.state_directory.exists()


def test_leaf_staging_preserves_selection_and_selection_waits_for_actual_host_drain(setup):
    fixture = setup
    before = (fixture.directory / "config.json").read_bytes()
    renewal = fixture.setup.plan_renewal(operator_key="local-one", state_directory=fixture.directory)
    staged = fixture.setup.apply_renewal(renewal, operator_key="local-one", expected_revision=renewal.revision)
    assert staged.status == "staged" and staged.staged_generation != staged.selected_generation
    assert (fixture.directory / "config.json").read_bytes() == before
    plan = fixture.setup.plan_selection(operator_key="local-one", state_directory=fixture.directory,
                                        candidate_generation=staged.staged_generation)
    host = RemoteHost.open(fixture.directory)
    try:
        with pytest.raises(MutationLockError):
            fixture.setup.apply_selection(plan, operator_key="local-one", expected_revision=plan.revision)
        assert (fixture.directory / "config.json").read_bytes() == before
    finally:
        for _ in range(130):
            if host.finish(.05):
                break
        assert host._closed
    result = fixture.setup.apply_selection(plan, operator_key="local-one", expected_revision=plan.revision)
    assert result.selected_generation == staged.staged_generation
    assert read_host_configuration(fixture.directory).profile == fixture.configuration.profile


def test_selection_uses_actual_fileplan_rollback_without_losing_old_selected_pair(setup, monkeypatch):
    from _bootstrap import file_transaction
    renewal = setup.setup.plan_renewal(operator_key="local-one", state_directory=setup.directory)
    staged = setup.setup.apply_renewal(renewal, operator_key="local-one", expected_revision=renewal.revision)
    plan = setup.setup.plan_selection(operator_key="local-one", state_directory=setup.directory,
                                      candidate_generation=staged.staged_generation)
    before = (setup.directory / "config.json").read_bytes()
    native, written = file_transaction._write_bytes, []
    def commit_then_fail(path, content):
        native(path, content)
        if path == setup.directory / "config.json" and not written:
            written.append(path)
            raise OSError("fixture failure after replacement")
    monkeypatch.setattr(file_transaction, "_write_bytes", commit_then_fail)
    with pytest.raises(RemoteSetupIncomplete):
        setup.setup.apply_selection(plan, operator_key="local-one", expected_revision=plan.revision)
    assert (setup.directory / "config.json").read_bytes() == before
    assert read_host_configuration(setup.directory).certificate_generation == setup.configuration.certificate_generation


def crashed_generation(fixture, monkeypatch):
    generation = str(uuid4())
    directory = fixture.directory / "generations" / generation
    private_files.create_dir(directory)
    base = _generation_record(fixture.configuration, generation)
    private_files.create_secret(directory / "generation.json", _record_bytes(base))
    process = {"schema": "brain.managed-process/1", "resource_id": fixture.hosted.resource,
        "unit": unit_name(fixture.hosted.resource), "uid": 1234, "boot_id": str(uuid4()),
        "pid": 12345, "start_ticks": 1234, "control_group": "/system.slice/" + unit_name(fixture.hosted.resource),
        "unit_revision": "sha256:" + "a" * 64}
    private_files.create_secret(directory / "managed-process.json", _record_bytes({
        **base, "schema": "brain.remote-host-managed-generation/1", "process": process}))
    monkeypatch.setattr(remote_setup, "validate_managed_process_record", lambda value, **_kwargs: value)
    monkeypatch.setattr(remote_setup, "require_stopped_managed_process", lambda value, **_kwargs: content_digest(b"modelled recursive stopped proof"))
    owner = directory / "brain-owner-fixture"
    private_files.create_dir(owner)
    pin = owner / ("a" * 64)
    private_files.create_secret(pin, b"preserved private prepared content")
    proof = generate_secret()
    journal = RemoteOperationJournal(fixture.directory / "journal", fixture.hosted.resource, generation)
    namespace = JournalOwner(ReceiptOwnership(fixture.hosted.resource, "operator:two", "mcp-instance", "context-old"),
                             generation, secret_digest(proof))
    acceptance = journal.accept(namespace, 1, "document.write-body", 1, content_digest(b"accepted uncertain intent"))
    journal.close()
    return SimpleNamespace(generation=generation, directory=directory, pin=pin, proof=proof, acceptance=acceptance)


def test_explicit_stopped_reconciliation_quarantines_pins_preserves_journal_and_unknown_truth(setup, monkeypatch):
    old = crashed_generation(setup, monkeypatch)
    plan = setup.setup.plan_reconciliation(operator_key="local-one", state_directory=setup.directory,
                                           generation=old.generation)
    result = setup.setup.apply_reconciliation(plan, operator_key="local-one", expected_revision=plan.revision)
    assert result.status == "quarantined-outcomes-unknown"
    target = setup.directory / "quarantine" / old.generation
    assert not old.directory.exists() and (target / "brain-owner-fixture" / ("a" * 64)).read_bytes() == b"preserved private prepared content"
    intent = _read_record(target / "reconciliation.json")
    assert intent["source_outcomes"] == "unknown" and intent["consent_restored"] is False
    journal = RemoteOperationJournal(setup.directory / "journal", setup.hosted.resource, str(uuid4()))
    try:
        recovered = journal.recover(old.acceptance.record.owner.owner_id, old.proof, "operator:two", sequence=1)
        assert recovered.invocation_id == old.acceptance.record.invocation_id
    finally:
        journal.close()


def test_reconciliation_refuses_live_or_unverified_work_and_unknown_paths(setup, monkeypatch):
    old = crashed_generation(setup, monkeypatch)
    native = remote_setup.require_stopped_managed_process
    def live(*_args, **_kwargs):
        raise ManagedHostError("modelled still-populated recursive cgroup")
    monkeypatch.setattr(remote_setup, "require_stopped_managed_process", live)
    with pytest.raises(ManagedHostError):
        setup.setup.plan_reconciliation(operator_key="local-one", state_directory=setup.directory, generation=old.generation)
    assert old.pin.is_file() and not (old.directory / "reconciliation.json").exists()
    monkeypatch.setattr(remote_setup, "require_stopped_managed_process", native)
    (old.directory / "unknown-operator-state").write_text("retain")
    with pytest.raises(RemoteSetupError):
        setup.setup.plan_reconciliation(operator_key="local-one", state_directory=setup.directory, generation=old.generation)
    assert old.pin.is_file() and (old.directory / "unknown-operator-state").is_file()


def test_unit_generation_check_is_read_only_and_requires_actual_drain_proof(setup):
    from _command_interface.remote_host import _drained_record
    fixture = setup
    generation = str(uuid4())
    directory = fixture.directory / "generations" / generation
    private_files.create_dir(directory)
    record = _generation_record(fixture.configuration, generation)
    private_files.create_secret(directory / "generation.json", _record_bytes(record))
    _configuration, _files, revision = fixture.setup._configuration(fixture.directory)
    with pytest.raises(private_files.PrivateFileError):
        fixture.setup.check_unit_generations(operator_key="local-one", state_directory=fixture.directory,
            expected_revision=revision)
    private_files.create_secret(directory / "drained.json", _record_bytes(_drained_record(record)))
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert fixture.setup.check_unit_generations(operator_key="local-one", state_directory=fixture.directory,
        expected_revision=revision) is True
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    private_files.create_secret(directory / "unknown", b"retained")
    with pytest.raises(ValueError):
        fixture.setup.check_unit_generations(operator_key="local-one", state_directory=fixture.directory,
            expected_revision=revision)
    assert (directory / "unknown").read_bytes() == b"retained"


@pytest.mark.parametrize("action,lock_name", [
    ("new", "vault_mutation_lock"),
    ("renew", "vault_mutation_lock"), ("renew", "administration_lock"),
    ("select", "vault_mutation_lock"), ("select", "administration_lock"),
    ("reconcile", "vault_mutation_lock"), ("reconcile", "administration_lock"),
    ("select", "stopped_service_lock"), ("reconcile", "stopped_service_lock"),
])
def test_setup_outer_lock_failure_retains_actual_published_state(setup, monkeypatch, action, lock_name):
    from remote_admin_test_support import fail_after_lock_release
    fixture = setup
    if action == "new":
        plan = fixture.setup.plan_setup(operator_key="local-one", service_account="brainfixture",
            executable=fixture.executable, state_directory=fixture.parent / "new-service",
            endpoint="https://127.0.0.1:8443/brain", bind_address="127.0.0.1", port=8443,
            confirmed_names=("127.0.0.1",))
        apply = fixture.setup.apply_setup
    elif action in {"renew", "select"}:
        plan = fixture.setup.plan_renewal(operator_key="local-one", state_directory=fixture.directory)
        apply = fixture.setup.apply_renewal
        if action == "select":
            staged = apply(plan, operator_key="local-one", expected_revision=plan.revision)
            plan = fixture.setup.plan_selection(operator_key="local-one", state_directory=fixture.directory,
                candidate_generation=staged.staged_generation)
            apply = fixture.setup.apply_selection
    else:
        old = crashed_generation(fixture, monkeypatch)
        plan = fixture.setup.plan_reconciliation(operator_key="local-one", state_directory=fixture.directory,
            generation=old.generation)
        apply = fixture.setup.apply_reconciliation
    before_authority = {path.name for path in fixture.material.authority_directory.iterdir()}
    native_lock = getattr(remote_setup, lock_name)
    monkeypatch.setattr(remote_setup, lock_name, fail_after_lock_release(native_lock,
        after=2 if action == "reconcile" and lock_name == "stopped_service_lock" else 1))
    with pytest.raises(RemoteSetupIncomplete) as caught:
        apply(plan, operator_key="local-one", expected_revision=plan.revision)
    assert caught.value.state_directory == plan.state_directory and "modelled" not in str(caught.value)
    if action == "new":
        assert caught.value.completed == ("authority", "host-state", "public-profile", "unit-file")
        assert read_host_configuration(plan.state_directory).profile.resource_id == plan.resource_id
        assert (plan.state_directory / "installation.json").is_file()
    elif action == "renew":
        after_authority = {path.name for path in fixture.material.authority_directory.iterdir()}
        assert len(after_authority - before_authority) == 1
        assert read_host_configuration(plan.state_directory).certificate_generation == fixture.configuration.certificate_generation
    elif action == "select":
        assert read_host_configuration(plan.state_directory).certificate_generation == plan.candidate_generation
        assert caught.value.candidate_generation == plan.candidate_generation
    else:
        target = fixture.directory / "quarantine" / old.generation
        assert not old.directory.exists() and (target / "reconciliation.json").is_file()
        assert (target / "brain-owner-fixture" / ("a" * 64)).read_bytes() == b"preserved private prepared content"
