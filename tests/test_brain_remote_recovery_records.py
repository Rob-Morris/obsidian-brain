"""Private recovery records preserve exact intent and locator scope without live authority."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from _bootstrap import private_files
from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential
from brain_connection._secrets import generate_secret
from brain_connection import _recovery_records as records

DIGEST = "sha256:" + "1" * 64
OTHER_DIGEST = "sha256:" + "2" * 64
HOLDER = "a" * 64


@pytest.fixture
def setup(tmp_path):
    directory = tmp_path / "private"
    private_files.create_dir(directory)
    profile = ConnectionProfile(str(uuid4()), "https://brain.example/", "operator-https")
    return directory, profile, records.RecoveryRecords(directory)


def owner(store, profile, **changes):
    values = dict(profile=profile, surface=EntrySurface.CLI,
        original_credential_id="original-key", service_generation="generation-1",
        owner_id="server-owner-1", recovery_proof=generate_secret(), result_session=HOLDER)
    values.update(changes)
    return store.remember_owner(**values)


def intent(store, selected, **changes):
    values = dict(sequence=1, command_id="vault.read-file", command_version=1,
        request_schema_digest=DIGEST, result_schema_digest=DIGEST,
        request_digest=DIGEST)
    values.update(changes)
    return store.remember_intent(selected, **values)


def test_real_private_roundtrip_contains_only_recovery_and_locator_fields(setup):
    directory, profile, store = setup
    selected = owner(store, profile)
    pending = intent(store, selected, result_session="b" * 64)
    accepted = store.remember_acceptance(pending, owner=selected, sequence=1,
        invocation_id="remote-" + str(uuid4()), request_digest=DIGEST)
    reopened = records.RecoveryRecords(directory)
    selected_again = reopened.select_owner(selected.record_id,
        resource_id=profile.resource_id, surface=EntrySurface.CLI)
    assert selected_again == selected
    assert reopened.select_intent(pending.record_id, owner=selected_again) == pending
    assert reopened.select_acceptance(accepted.record_id, owner=selected_again) == accepted
    assert selected.recovery_proof not in repr(selected)
    assert HOLDER not in repr(selected)
    assert "b" * 64 not in repr(pending)
    assert not hasattr(selected, "live_proof")
    assert not hasattr(reopened, "next_sequence")
    assert not hasattr(reopened, "resume_owner")
    for path in directory.glob("*.json"):
        if os.name != "nt":
            assert path.stat().st_mode & 0o077 == 0
        body = json.loads(path.read_bytes())
        assert not {"live_proof", "bearer", "arguments", "body", "result", "outcome", "grants"} & body.keys()
        assert path.name.split(".")[0] != selected.owner_id


def test_resource_surface_strict_but_profile_and_original_key_are_only_provenance(setup):
    _, profile, store = setup
    selected = owner(store, profile)
    reissued = RemoteCredential.generate(profile.resource_id, EntrySurface.CLI)
    assert reissued.credential_id != selected.original_credential_id
    migrated_profile = replace(profile, endpoint="https://replacement.example/")
    # No current-key/profile equality requirement exists at private selection.
    assert store.select_owner(selected.record_id, resource_id=migrated_profile.resource_id,
                              surface=reissued.surface) == selected
    for resource, surface in [(str(uuid4()), EntrySurface.CLI),
                              (profile.resource_id, EntrySurface.MCP)]:
        with pytest.raises(records.RecoveryRecordError):
            store.select_owner(selected.record_id, resource_id=resource, surface=surface)


def test_distinct_corrected_intents_same_sequence_cannot_share_acceptance(setup):
    _, profile, store = setup
    selected = owner(store, profile)
    first = intent(store, selected)
    corrected = intent(store, selected, request_digest=OTHER_DIGEST)
    assert first.record_id != corrected.record_id
    accepted = store.remember_acceptance(corrected, owner=selected, sequence=1,
        invocation_id="remote-accepted", request_digest=OTHER_DIGEST)
    assert store.remember_acceptance(corrected, owner=selected, sequence=1,
        invocation_id="remote-accepted", request_digest=OTHER_DIGEST) == accepted
    for pending, sequence, digest, server_id in [
        (first, 1, OTHER_DIGEST, "remote-accepted"),
        (corrected, 2, OTHER_DIGEST, "remote-accepted"),
        (corrected, 1, OTHER_DIGEST, "remote-different")]:
        with pytest.raises(records.RecoveryRecordError):
            store.remember_acceptance(pending, owner=selected, sequence=sequence,
                invocation_id=server_id, request_digest=digest)


def test_selected_owner_cannot_be_forged_or_used_for_another_family(setup):
    _, profile, store = setup
    selected = owner(store, profile)
    other = owner(store, profile, owner_id="owner-other")
    pending = intent(store, selected)
    with pytest.raises(records.RecoveryRecordError):
        intent(store, replace(selected, owner_id="changed"))
    with pytest.raises(records.RecoveryRecordError):
        store.select_intent(pending.record_id, owner=other)
    with pytest.raises(records.RecoveryRecordError):
        store.remember_acceptance(pending, owner=other, sequence=1,
                                 invocation_id="remote-id", request_digest=DIGEST)


def test_public_invocation_id_and_path_text_are_not_record_selectors(setup):
    _, profile, store = setup
    for selector in ["remote-" + str(uuid4()), "../secret", "https://brain.example/",
                     "/tmp/secret", "$(touch private)"]:
        with pytest.raises(records.RecoveryRecordError):
            store.select_owner(selector, resource_id=profile.resource_id, surface=EntrySurface.CLI)


def test_owner_creation_collision_never_overwrites_existing_private_record(setup, monkeypatch):
    directory, profile, store = setup
    selected = owner(store, profile)
    path = directory / (selected.record_id + ".owner.json")
    original = path.read_bytes()
    monkeypatch.setattr(records, "uuid4", lambda: selected.record_id)
    with pytest.raises(records.RecoveryRecordError) as failure:
        owner(store, profile, owner_id="replacement")
    assert failure.value.code == "unavailable"
    assert path.read_bytes() == original
    assert str(directory) not in str(failure.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode and symlink boundary; native DACL tests own Windows")
def test_real_mode_and_no_follow_refusals(setup, tmp_path):
    directory, profile, store = setup
    selected = owner(store, profile)
    path = directory / (selected.record_id + ".owner.json")
    original = path.read_bytes()
    path.chmod(0o644)
    with pytest.raises(records.RecoveryRecordError):
        store.select_owner(selected.record_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)
    path.unlink()
    target = tmp_path / "external"
    private_files.create_secret(target, original)
    path.symlink_to(target)
    with pytest.raises(records.RecoveryRecordError):
        store.select_owner(selected.record_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)
    assert target.read_bytes() == original


@pytest.mark.parametrize("change", [
    lambda value: value.update(live_proof=generate_secret()),
    lambda value: value.update(arguments={"secret": "body"}),
    lambda value: value.update(schema="brain.remote-recovery/999"),
    lambda value: value.update(surface="unknown"),
    lambda value: value.update(recovery_proof="not-a-proof"),
])
def test_private_unknown_or_invalid_schema_never_adopts_live_or_body_fields(setup, change):
    directory, profile, store = setup
    selected = owner(store, profile)
    path = directory / (selected.record_id + ".owner.json")
    value = json.loads(path.read_bytes())
    change(value)
    path.unlink()
    private_files.create_secret(path, json.dumps(value).encode())
    with pytest.raises(records.RecoveryRecordError):
        store.select_owner(selected.record_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)


def test_oversize_duplicate_json_and_partial_records_refuse(setup):
    directory, profile, store = setup
    selected = owner(store, profile)
    path = directory / (selected.record_id + ".owner.json")
    for data in [b"x" * 4097, b'{"schema":"a","schema":"b"}', b'{"schema":',
                 b'{"kind":NaN}', b"\xff"]:
        path.unlink()
        private_files.create_secret(path, data)
        with pytest.raises(records.RecoveryRecordError):
            store.select_owner(selected.record_id, resource_id=profile.resource_id, surface=EntrySurface.CLI)


def test_partial_create_secret_write_removes_stage_and_never_publishes(setup, monkeypatch):
    directory, profile, store = setup
    def fail_write(descriptor, data):
        os.write(descriptor, data[:7])
        raise OSError("backend path and secret must not escape")
    monkeypatch.setattr(private_files, "_write_all", fail_write)
    with pytest.raises(records.RecoveryRecordError) as failure:
        owner(store, profile)
    assert failure.value.code == "unavailable"
    assert list(directory.iterdir()) == [directory / ".recovery.lock"]
    assert "backend" not in str(failure.value)


def test_stage_and_records_are_charged_and_only_explicit_forget_frees_family(setup, monkeypatch):
    directory, profile, store = setup
    selected = owner(store, profile)
    pending = intent(store, selected)
    accepted = store.remember_acceptance(pending, owner=selected, sequence=1,
                                        invocation_id="remote-id", request_digest=DIGEST)
    other = owner(store, profile, owner_id="other")
    stage = directory / (".brain-private-" + "f" * 32)
    private_files.create_secret(stage, b"abandoned stage")
    monkeypatch.setattr(records, "_MAX_RECORDS", 5)
    with pytest.raises(records.RecoveryRecordError) as failure:
        intent(store, other)
    assert failure.value.code == "capacity"
    store.forget_owner(selected)
    assert stage.read_bytes() == b"abandoned stage"
    assert store.select_owner(other.record_id, resource_id=profile.resource_id,
                              surface=EntrySurface.CLI) == other
    assert intent(store, other).sequence == 1
    assert not (directory / (accepted.record_id + ".accepted.json")).exists()


def test_quota_admission_is_serialised_across_two_store_instances(setup, monkeypatch):
    directory, profile, store = setup
    selected = owner(store, profile)
    second = records.RecoveryRecords(directory)
    monkeypatch.setattr(records, "_MAX_RECORDS", 2)
    barrier = Barrier(2)
    def write(current):
        barrier.wait(timeout=4)
        try:
            intent(current, selected)
            return "created"
        except records.RecoveryRecordError as failure:
            return failure.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write, store)
        other = pool.submit(write, second)
        outcomes = [first.result(timeout=6), other.result(timeout=6)]
    assert sorted(outcomes) == ["capacity", "created"]


def test_quota_scan_does_not_parse_unrelated_bodies_on_write(setup):
    directory, profile, store = setup
    selected = owner(store, profile)
    unrelated = directory / (str(uuid4()) + ".owner.json")
    private_files.create_secret(unrelated, b"invalid unrelated body")
    assert intent(store, selected).owner_record_id == selected.record_id
    # Explicit pruning validates all candidate record bodies before any deletion.
    with pytest.raises(records.RecoveryRecordError):
        store.forget_owner(selected)
    assert store.select_owner(selected.record_id, resource_id=profile.resource_id,
                              surface=EntrySurface.CLI) == selected


def test_publication_before_effect_example_and_failure_blocking(setup, monkeypatch):
    """Tests the primitive/caller order only; the actual RemoteClient is future work."""
    directory, profile, store = setup
    selected = owner(store, profile)
    observed = []
    def application_caller():
        prepared = intent(store, selected)
        # A real transport callback would occur only after successful return.
        observed.append(store.select_intent(prepared.record_id, owner=selected))
    application_caller()
    assert len(observed) == 1
    monkeypatch.setattr(records, "_MAX_RECORDS", 2)
    with pytest.raises(records.RecoveryRecordError):
        application_caller()
    assert len(observed) == 1


def test_byte_quota_and_unknown_layout_refuse_without_silent_deletion(setup, monkeypatch):
    directory, profile, store = setup
    selected = owner(store, profile)
    used = sum(path.stat().st_size for path in directory.iterdir() if path.name != ".recovery.lock")
    monkeypatch.setattr(records, "_MAX_TOTAL_BYTES", used)
    with pytest.raises(records.RecoveryRecordError) as failure:
        intent(store, selected)
    assert failure.value.code == "capacity"
    monkeypatch.setattr(records, "_MAX_TOTAL_BYTES", 16 * 1024 * 1024)
    unknown = directory / "operator-unrecognised"
    private_files.create_secret(unknown, b"keep")
    with pytest.raises(records.RecoveryRecordError):
        intent(store, selected)
    assert unknown.read_bytes() == b"keep"


def test_explicit_forget_validates_acceptance_binding_before_deleting_anything(setup):
    directory, profile, store = setup
    selected = owner(store, profile)
    pending = intent(store, selected)
    accepted = store.remember_acceptance(pending, owner=selected, sequence=1,
                                        invocation_id="remote-id", request_digest=DIGEST)
    path = directory / (accepted.record_id + ".accepted.json")
    value = json.loads(path.read_bytes())
    value["request_digest"] = OTHER_DIGEST
    path.unlink()
    private_files.create_secret(path, json.dumps(value).encode())
    before = set(directory.iterdir())
    with pytest.raises(records.RecoveryRecordError):
        store.forget_owner(selected)
    assert set(directory.iterdir()) == before


def test_existing_private_directory_required_and_never_repaired(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(records.RecoveryRecordError):
        records.RecoveryRecords(missing)
    assert not missing.exists()
    if os.name != "nt":
        public = tmp_path / "public"
        public.mkdir(mode=0o755)
        public.chmod(0o755)
        with pytest.raises(records.RecoveryRecordError):
            records.RecoveryRecords(public)
        assert public.stat().st_mode & 0o077 == 0o055
        assert not (public / ".recovery.lock").exists()


def test_replaced_private_root_is_not_adopted(setup):
    directory, profile, store = setup
    selected = owner(store, profile)
    moved = directory.with_name("original")
    directory.rename(moved)
    private_files.create_dir(directory)
    with pytest.raises(records.RecoveryRecordError) as failure:
        intent(store, selected)
    assert failure.value.code == "unavailable"
    assert not list(directory.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="POSIX no-follow ancestor boundary")
def test_private_symlink_directory_is_not_followed(setup, tmp_path):
    directory, _, _ = setup
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    with pytest.raises(records.RecoveryRecordError):
        records.RecoveryRecords(alias)


def test_post_publication_error_still_blocks_caller_continuation(setup, monkeypatch):
    directory, profile, store = setup
    generated = str(uuid4())
    monkeypatch.setattr(records, "uuid4", lambda: generated)
    create = private_files.create_secret
    def publish_then_fail(path, data):
        create(path, data)
        raise OSError("post-publication storage failure")
    monkeypatch.setattr(private_files, "create_secret", publish_then_fail)
    continued = []
    def caller():
        owner(store, profile)
        continued.append("would invoke")
    with pytest.raises(records.RecoveryRecordError):
        caller()
    assert continued == []
    assert (directory / (generated + ".owner.json")).is_file()
    # Explicit selection remains possible; existence never itself authorises send.
    assert store.select_owner(generated, resource_id=profile.resource_id,
                              surface=EntrySurface.CLI).record_id == generated


def test_interrupted_explicit_forget_keeps_owner_until_retry(setup, monkeypatch):
    directory, profile, store = setup
    selected = owner(store, profile)
    pending = intent(store, selected)
    accepted = store.remember_acceptance(pending, owner=selected, sequence=1,
                                        invocation_id="remote-id", request_digest=DIGEST)
    unlink = Path.unlink
    def fail_intent(path, *args, **kwargs):
        if path.name == pending.record_id + ".intent.json":
            raise OSError("deletion failed")
        return unlink(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_intent)
        with pytest.raises(records.RecoveryRecordError):
            store.forget_owner(selected)
    assert not (directory / (accepted.record_id + ".accepted.json")).exists()
    assert (directory / (pending.record_id + ".intent.json")).exists()
    assert store.select_owner(selected.record_id, resource_id=profile.resource_id,
                              surface=EntrySurface.CLI) == selected
    store.forget_owner(selected)
    assert list(directory.iterdir()) == [directory / ".recovery.lock"]
