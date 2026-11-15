"""Durable remote acceptance, replay refusal and private recovery boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from _application.preparation import content_digest
from _application.receipts import OutcomeReference, ReceiptLookupState, ReceiptOwnership, ReceiptPolicy
from _bootstrap import private_files
from _command_interface.receipts import OwnedReceiptStore
from _command_interface.remote_journal import (
    Acceptance, JournalError, JournalLimits, JournalOwner, RemoteOperationJournal,
)
from brain_connection._secrets import generate_secret, secret_digest

NOW = datetime(2026, 11, 16, 9, tzinfo=timezone.utc)
PROOF = generate_secret()
REQUEST = content_digest(b'{"title":"private fixture request"}')


def owner(*, context="context-one", principal="operator:rob", generation="service-one", resource="brain"):
    return JournalOwner(ReceiptOwnership(resource, principal, "mcp-instance", context), generation,
                        secret_digest(PROOF))


@pytest.fixture
def state(tmp_path):
    directory = tmp_path / "service-state"
    private_files.create_dir(directory)
    now = [NOW]
    journals = []

    def open_journal(*, generation="service-one", resource="brain", limits=None):
        journal = RemoteOperationJournal(directory, resource, generation, clock=lambda: now[0], limits=limits)
        journals.append(journal)
        return journal

    value = SimpleNamespace(directory=directory, now=now, open=open_journal, owner=owner())
    value.journal = open_journal()
    yield value
    for journal in journals:
        journal.close()


def accept(state, sequence=1, **changes):
    arguments = {"owner": state.owner, "sequence": sequence, "command_id": "artefact.create",
                 "command_version": 1, "request_digest": REQUEST}
    arguments.update(changes)
    return state.journal.accept(**arguments)


def recover(state, *, sequence=1, invocation_id=None, principal="operator:rob", proof=PROOF, owner_id="context-one"):
    selector = {"invocation_id": invocation_id} if invocation_id is not None else {"sequence": sequence}
    return state.journal.recover(owner_id, proof, principal, **selector)


def inventory(state):
    with sqlite3.connect((state.directory / "journal.sqlite3").as_uri() + "?mode=ro", uri=True) as connection:
        return tuple(connection.execute("SELECT (SELECT COUNT(*) FROM owners), "
                                        "(SELECT COUNT(*) FROM invocations)").fetchone())


def test_open_and_close_before_first_accept_leave_no_proof_only_rows(state):
    assert inventory(state) == (0, 0)
    state.journal.close_owner(state.owner.owner_id)
    assert inventory(state) == (0, 0)
    # The outer LiveOwnerManager now refuses this owner. The journal is not a
    # second registry for closed-before-first-accept proofs.


def test_acceptance_is_durable_and_duplicate_never_dispatches_twice(state):
    first = accept(state)
    assert first.dispatch is True
    assert first.record.invocation_id.startswith("remote-")
    assert first.record.owner.ownership == state.owner.ownership
    assert first.record.accepted_at == NOW
    state.now[0] += timedelta(seconds=1)
    duplicate = accept(state)
    assert duplicate == Acceptance(first.record, False)
    assert recover(state) == first.record
    assert recover(state, invocation_id=first.record.invocation_id) == first.record
    assert inventory(state) == (1, 1)


def test_concurrent_duplicate_acceptance_has_exactly_one_dispatch_claim(state):
    with ThreadPoolExecutor(max_workers=8) as workers:
        claims = list(workers.map(lambda _: accept(state), range(8)))
    assert sum(claim.dispatch for claim in claims) == 1
    assert len({claim.record.invocation_id for claim in claims}) == 1
    assert inventory(state) == (1, 1)


@pytest.mark.parametrize("change", [
    {"command_id": "artefact.read"}, {"command_version": 2},
    {"request_digest": content_digest("different")},
])
def test_same_sequence_different_request_is_conflict(state, change):
    first = accept(state)
    with pytest.raises(JournalError) as caught:
        accept(state, **change)
    assert caught.value.code == "conflict"
    assert recover(state) == first.record
    assert inventory(state) == (1, 1)


def test_gap_does_not_reserve_owner_or_sequence(state):
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=2)
    assert caught.value.code == "sequence"
    assert inventory(state) == (0, 0)
    accept(state)
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=3)
    assert caught.value.code == "sequence"
    assert accept(state, sequence=2).dispatch


def test_failed_highwater_update_rolls_back_owner_mapping_and_quota(state):
    # Fault at the last acceptance statement, after both inserts. SQLite must
    # roll back the whole acceptance rather than leave an orphan selector.
    def deny_highwater(action, table, column, database, source):
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and table == "owners" else sqlite3.SQLITE_OK

    state.journal._connection.set_authorizer(deny_highwater)
    try:
        with pytest.raises(JournalError) as caught:
            accept(state)
        assert caught.value.code == "unavailable"
    finally:
        state.journal._connection.set_authorizer(None)
    assert inventory(state) == (0, 0)
    assert accept(state).dispatch is True


def test_failure_after_commit_never_grants_a_second_dispatch_claim(state, monkeypatch):
    original = state.journal._validate_files
    calls = [0]

    def fail_post_commit():
        calls[0] += 1
        original()
        if calls[0] == 2:
            raise JournalError("unavailable")

    monkeypatch.setattr(state.journal, "_validate_files", fail_post_commit)
    with pytest.raises(JournalError) as caught:
        accept(state)
    assert caught.value.code == "unavailable"
    monkeypatch.setattr(state.journal, "_validate_files", original)
    assert inventory(state) == (1, 1)
    assert accept(state).dispatch is False


def test_process_exit_after_acceptance_before_receipt_remains_unknown(state, tmp_path):
    state.journal.close()
    from _application import receipts as receipt_types
    scripts = str(Path(receipt_types.__file__).parents[1])
    script = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from _command_interface.remote_journal import JournalOwner, RemoteOperationJournal
from _application.preparation import content_digest
from _application.receipts import ReceiptOwnership
from brain_connection._secrets import secret_digest
from datetime import datetime, timezone
proof = json.loads(sys.stdin.read())["recovery_proof"]
owner = JournalOwner(ReceiptOwnership("brain", "operator:rob", "mcp-instance", "context-one"),
                     "service-one", secret_digest(proof))
journal = RemoteOperationJournal(Path(sys.argv[2]), "brain", "service-one",
    clock=lambda: datetime(2026,11,16,9,tzinfo=timezone.utc))
accepted = journal.accept(owner, 1, "artefact.create", 1,
    content_digest(b'{"title":"private fixture request"}'))
print(json.dumps({"invocation_id": accepted.record.invocation_id}), flush=True)
os._exit(0)
'''
    try:
        completed = subprocess.run([sys.executable, "-B", "-c", script, scripts, str(state.directory)],
                                   input=json.dumps({"recovery_proof": PROOF}), text=True,
                                   capture_output=True, check=False, timeout=10)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"Crash fixture timed out; stdout={error.stdout!r}; stderr={error.stderr!r}")
    assert completed.returncode == 0, f"stdout={completed.stdout!r}; stderr={completed.stderr!r}"
    identifier = json.loads(completed.stdout)["invocation_id"]
    state.journal = state.open(generation="service-two")
    record = recover(state, invocation_id=identifier)
    vault = tmp_path / "Brain"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core" / "VERSION").write_text("0.76.5\n")
    clock = SimpleNamespace(now=lambda: NOW)
    lookup = OwnedReceiptStore(vault, clock, record.owner.ownership).read(OutcomeReference(identifier))
    assert lookup.state is ReceiptLookupState.STILL_UNKNOWN
    assert lookup.intent is None and lookup.outcome is None
    with pytest.raises(JournalError) as caught:
        accept(state)
    assert caught.value.code == "closed"
    assert inventory(state) == (1, 1)


def test_expiry_is_per_invocation_and_live_highwater_survives_pruning(state):
    first = accept(state).record
    state.now[0] += timedelta(hours=1)
    second = accept(state, sequence=2).record
    before = (state.directory / "journal.sqlite3").read_bytes()
    assert recover(state) == first
    assert (state.directory / "journal.sqlite3").read_bytes() == before
    state.now[0] = first.expires_at
    with pytest.raises(JournalError) as caught:
        recover(state)
    assert caught.value.code == "expired"
    assert state.journal.prune({state.owner.owner_id}) == 1
    assert inventory(state) == (1, 1)
    assert recover(state, sequence=2) == second
    with pytest.raises(JournalError) as caught:
        accept(state)
    assert caught.value.code == "expired"
    assert accept(state, sequence=3).dispatch is True


def test_expired_duplicate_never_dispatches_even_before_pruning(state):
    record = accept(state).record
    state.now[0] = record.expires_at
    with pytest.raises(JournalError) as caught:
        accept(state)
    assert caught.value.code == "expired"
    assert inventory(state) == (1, 1)


def test_closed_owner_recovers_but_cannot_invoke_and_eventually_prunes(state):
    record = accept(state).record
    state.journal.close_owner(state.owner.owner_id)
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=2)
    assert caught.value.code == "closed"
    assert recover(state) == record
    assert state.journal.prune(set()) == 0
    state.now[0] = record.expires_at
    assert state.journal.prune(set()) == 2
    assert inventory(state) == (0, 0)
    # The outer owner manager never reuses this now-removed owner identity.


def test_old_generation_is_recovery_only_while_new_owner_can_invoke(state):
    record = accept(state).record
    state.journal.close()
    state.journal = state.open(generation="service-two")
    assert recover(state) == record
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=2)
    assert caught.value.code == "closed"
    assert accept(state, owner=owner(context="context-two", generation="service-two")).dispatch


@pytest.mark.parametrize("limits", [
    JournalLimits(records=2, principal_records=2),
    JournalLimits(records=10, principal_records=2),
])
def test_record_limits_refuse_without_evicting_retained_invocation(state, limits):
    state.journal.close()
    state.journal = state.open(limits=limits)
    first = accept(state).record  # One owner plus one invocation uses two records.
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=2)
    assert caught.value.code == "capacity"
    assert recover(state) == first
    assert inventory(state) == (1, 1)
    if limits.records > 2:
        assert accept(state, owner=owner(context="other", principal="operator:other")).dispatch


@pytest.mark.parametrize("scope", ["global", "principal"])
def test_logical_byte_limits_are_reserved_atomically(state, scope):
    record = accept(state).record
    used = state.journal._connection.execute("SELECT (SELECT SUM(logical_bytes) FROM owners) + "
                                            "(SELECT SUM(logical_bytes) FROM invocations)").fetchone()[0]
    state.journal.close()
    limits = JournalLimits(bytes=used, principal_bytes=used) if scope == "global" else JournalLimits(principal_bytes=used)
    state.journal = state.open(limits=limits)
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=2)
    assert caught.value.code == "capacity"
    assert recover(state) == record
    assert inventory(state) == (1, 1)


def test_sqlite_full_is_capacity_and_retains_prior_mapping(state):
    record = accept(state).record
    pages = state.journal._connection.execute("PRAGMA page_count").fetchone()[0]
    state.journal._connection.execute(f"PRAGMA max_page_count={pages}")
    for sequence in range(2, 100):
        try:
            accept(state, sequence=sequence)
        except JournalError as error:
            assert error.code == "capacity"
            break
    else:
        pytest.fail("fixture did not exhaust SQLite's fixed page inventory")
    assert recover(state) == record


@pytest.mark.parametrize("changes", [
    {"proof": generate_secret()}, {"principal": "operator:other"}, {"owner_id": "context-other"},
])
def test_recovery_requires_matching_owner_principal_and_proof_without_writes(state, changes):
    accept(state)
    before = (state.directory / "journal.sqlite3").read_bytes()
    with pytest.raises(JournalError) as caught:
        recover(state, **changes)
    assert caught.value.code == "denied"
    assert PROOF not in str(caught.value)
    assert str(state.directory) not in str(caught.value)
    assert (state.directory / "journal.sqlite3").read_bytes() == before


def test_foreign_resource_and_reused_owner_binding_are_refused(state):
    record = accept(state).record
    with pytest.raises(JournalError) as caught:
        accept(state, owner=owner(resource="another-brain"))
    assert caught.value.code == "invalid"
    with pytest.raises(JournalError) as caught:
        accept(state, owner=owner(principal="operator:other"))
    assert caught.value.code == "conflict"
    with pytest.raises(JournalError) as caught:
        state.open(resource="another-brain")
    assert caught.value.code == "unavailable"
    assert recover(state) == record


def test_plaintext_proof_request_and_results_are_not_persisted(state):
    accept(state)
    data = b"".join(path.read_bytes() for path in state.directory.iterdir())
    assert PROOF.encode() not in data
    assert b"private fixture request" not in data
    assert b"payload" not in data and b"result" not in data
    assert REQUEST.encode() in data


@pytest.mark.parametrize("field,value", [
    ("command_id", "artefact-.create"), ("command_id", "artefact.create-"),
    ("command_id", chr(0xD800)), ("request_digest", "a" * 64),
    ("request_digest", "sha256:" + "A" * 64), ("sequence", True),
    ("command_version", 0),
])
def test_invalid_metadata_is_controlled_before_any_reservation(state, field, value):
    with pytest.raises(JournalError) as caught:
        accept(state, **{field: value})
    assert caught.value.code == "invalid"
    assert inventory(state) == (0, 0)


def test_surrogate_identity_or_proof_is_controlled(state):
    with pytest.raises(JournalError) as caught:
        state.open(resource=chr(0xD800))
    assert caught.value.code == "invalid"
    with pytest.raises(JournalError) as caught:
        recover(state, proof=chr(0xD800) * 43)
    assert caught.value.code == "invalid"


def test_retention_uses_canonical_policy_without_arbitrary_thirty_day_cap():
    policy = ReceiptPolicy(retention=timedelta(days=90))
    assert JournalLimits(retention=policy.retention).retention == policy.retention
    with pytest.raises(JournalError):
        JournalLimits(retention=timedelta(0))


def test_pruning_is_bounded_and_keeps_live_highwater(state):
    for sequence in range(1, 5):
        accept(state, sequence=sequence)
    state.now[0] += timedelta(days=8)
    assert state.journal.prune({state.owner.owner_id}, max_items=2) == 2
    assert inventory(state) == (1, 2)
    assert state.journal.prune({state.owner.owner_id}, max_items=2) == 2
    assert inventory(state) == (1, 0)
    assert accept(state, sequence=5).dispatch


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode fixture; Windows private-file owner has native coverage")
@pytest.mark.parametrize("target", ["directory", "database"])
def test_private_permission_drift_is_refused_without_repair(state, target):
    path = state.directory if target == "directory" else state.directory / "journal.sqlite3"
    original = path.stat().st_mode & 0o777
    path.chmod(0o755 if target == "directory" else 0o644)
    try:
        with pytest.raises(JournalError) as caught:
            accept(state)
        assert caught.value.code == "unavailable"
        assert path.stat().st_mode & 0o777 != original
    finally:
        path.chmod(original)


def test_database_inode_replacement_is_refused_despite_private_mode(state):
    path = state.directory / "journal.sqlite3"
    replacement = state.directory / "replacement"
    private_files.create_secret(replacement, path.read_bytes())
    replacement.replace(path)
    with pytest.raises(JournalError) as caught:
        accept(state)
    assert caught.value.code == "unavailable"


def test_constructor_preserves_capacity_error_instead_of_hiding_it(state):
    state.journal.close()
    path = state.directory / "journal.sqlite3"
    with path.open("ab") as stream:
        stream.write(b"\0" * 65536)
    before = path.read_bytes()
    limits = JournalLimits(bytes=32768, principal_bytes=16384, database_bytes=65536)
    with pytest.raises(JournalError) as caught:
        state.open(limits=limits)
    assert caught.value.code == "capacity"
    assert path.read_bytes() == before


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlink fixture unsupported")
def test_symlinked_database_is_refused_without_following_target(state):
    state.journal.close()
    path = state.directory / "journal.sqlite3"
    other = state.directory / "other-private-database"
    path.rename(other)
    path.symlink_to(other)
    before = other.read_bytes()
    with pytest.raises(JournalError) as caught:
        state.open()
    assert caught.value.code == "unavailable"
    assert other.read_bytes() == before


def test_untrusted_rollback_sidecar_is_refused_before_sqlite_opens(state):
    state.journal.close()
    sidecar = state.directory / "journal.sqlite3-journal"
    sidecar.write_bytes(b"untrusted fixture")
    if os.name == "posix":
        sidecar.chmod(0o644)
    else:
        pytest.skip("native Windows DACL fixture belongs to private-file tests")
    with pytest.raises(JournalError) as caught:
        state.open()
    assert caught.value.code == "unavailable"
    assert sidecar.read_bytes() == b"untrusted fixture"


@pytest.mark.parametrize("content", [b"", b"not a sqlite database"])
def test_existing_empty_or_corrupt_database_is_not_recreated(state, content):
    state.journal.close()
    path = state.directory / "journal.sqlite3"
    path.write_bytes(content)
    with pytest.raises(JournalError) as caught:
        state.open()
    assert caught.value.code == "unavailable"
    assert path.read_bytes() == content


@pytest.mark.parametrize("change", [
    "UPDATE invocations SET request_digest='not-a-digest'",
    "UPDATE invocations SET command_id='artefact-.create'",
    "UPDATE invocations SET accepted_at='not-a-timestamp'",
    "UPDATE owners SET highwater=0",
    "UPDATE owners SET logical_bytes=1",
    "DROP INDEX owner_principal",
])
def test_malformed_rows_or_wrong_schema_refuse_reopen_without_reset(state, change):
    accept(state)
    state.journal.close()
    path = state.directory / "journal.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(change)
    before = path.read_bytes()
    with pytest.raises(JournalError) as caught:
        state.open()
    assert caught.value.code == "unavailable"
    assert path.read_bytes() == before


def lookup_operation(state, sequence=1, **changes):
    arguments = {"owner": state.owner, "sequence": sequence, "command_id": "artefact.create",
                 "command_version": 1, "request_digest": REQUEST}
    arguments.update(changes)
    return state.journal.lookup(**arguments)


def test_lookup_of_next_sequence_allocates_nothing_and_mints_no_identity(state, monkeypatch):
    from _command_interface import remote_journal
    def forbidden():
        pytest.fail("read-only lookup minted a server invocation identity")
    before = (state.directory / "journal.sqlite3").read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(remote_journal, "uuid4", forbidden)
        assert lookup_operation(state) is None
        assert lookup_operation(state) is None
    assert inventory(state) == (0, 0)
    assert (state.directory / "journal.sqlite3").read_bytes() == before
    accepted = accept(state)
    assert accepted.dispatch  # Lookup was not acceptance or a sequence claim.


def test_lookup_retains_original_identity_expiry_and_never_advances_highwater(state):
    first = accept(state).record
    state.now[0] += timedelta(hours=1)
    before = (state.directory / "journal.sqlite3").read_bytes()
    assert lookup_operation(state) == first
    assert lookup_operation(state, sequence=2) is None
    assert inventory(state) == (1, 1)
    assert (state.directory / "journal.sqlite3").read_bytes() == before
    with pytest.raises(JournalError) as caught:
        accept(state, sequence=3)
    assert caught.value.code == "sequence"
    assert accept(state, sequence=2).dispatch


@pytest.mark.parametrize("changes", [
    {"command_id": "artefact.read"}, {"command_version": 2},
    {"request_digest": content_digest("different request")},
])
def test_lookup_uses_acceptance_conflict_rules_without_mutation(state, changes):
    first = accept(state).record
    before = (state.directory / "journal.sqlite3").read_bytes()
    with pytest.raises(JournalError) as caught:
        lookup_operation(state, **changes)
    assert caught.value.code == "conflict"
    assert lookup_operation(state) == first
    assert (state.directory / "journal.sqlite3").read_bytes() == before


@pytest.mark.parametrize("case,expected", [
    ("principal", "conflict"), ("kind", "conflict"), ("proof-digest", "conflict"),
    ("resource", "invalid"), ("generation", "closed"),
])
def test_lookup_refuses_wrong_live_owner_binding(state, case, expected):
    from dataclasses import replace
    accept(state)
    selected = state.owner
    if case == "principal":
        selected = replace(selected, ownership=replace(selected.ownership, principal="operator:other"))
    elif case == "kind":
        selected = replace(selected, ownership=replace(selected.ownership, kind="cli-job"))
    elif case == "proof-digest":
        selected = replace(selected, recovery_digest=secret_digest(generate_secret()))
    elif case == "resource":
        selected = replace(selected, ownership=replace(selected.ownership, brain_id="other-brain"))
    elif case == "generation":
        selected = replace(selected, service_generation="old-service")
    with pytest.raises(JournalError) as caught:
        lookup_operation(state, owner=selected)
    assert caught.value.code == expected
    assert inventory(state) == (1, 1)


def test_lookup_gaps_pruning_and_expiry_match_accept_without_cleanup_or_renewal(state):
    with pytest.raises(JournalError) as caught:
        lookup_operation(state, sequence=2)
    assert caught.value.code == "sequence" and inventory(state) == (0, 0)
    first = accept(state).record
    with pytest.raises(JournalError) as caught:
        lookup_operation(state, sequence=3)
    assert caught.value.code == "sequence"
    state.now[0] = first.expires_at
    with pytest.raises(JournalError) as caught:
        lookup_operation(state)
    assert caught.value.code == "expired"
    assert inventory(state) == (1, 1)  # Lookup does not even prune expired data.
    state.journal.prune({state.owner.owner_id})
    with pytest.raises(JournalError) as caught:
        lookup_operation(state)
    assert caught.value.code == "expired"  # A pruned sequence is not new work.
    assert lookup_operation(state, sequence=2) is None
    assert inventory(state) == (1, 0)


def test_live_lookup_refuses_closed_or_old_generation_but_proof_recovery_remains_readonly(state):
    first = accept(state).record
    state.journal.close_owner(state.owner.owner_id)
    with pytest.raises(JournalError) as caught:
        lookup_operation(state)
    assert caught.value.code == "closed"
    assert recover(state) == first
    state.journal.close()
    state.journal = state.open(generation="service-two")
    with pytest.raises(JournalError) as caught:
        lookup_operation(state)
    assert caught.value.code == "closed"
    assert recover(state) == first


@pytest.mark.parametrize("field,value", [
    ("sequence", True), ("sequence", 0), ("command_id", "artefact-.create"),
    ("command_id", chr(0xD800)), ("command_version", 0),
    ("request_digest", "a" * 64),
])
def test_lookup_validates_same_request_identity_before_any_state_change(state, field, value):
    with pytest.raises(JournalError) as caught:
        lookup_operation(state, **{field: value})
    assert caught.value.code == "invalid"
    assert inventory(state) == (0, 0)


def test_lookup_next_observation_is_rechecked_by_acceptance(state):
    assert lookup_operation(state) is None
    winner = accept(state)
    duplicate = accept(state)
    assert winner.dispatch and not duplicate.dispatch
    assert duplicate.record == winner.record
    assert inventory(state) == (1, 1)



from threading import Event


def test_live_prune_snapshot_is_inside_cross_instance_sqlite_write_fence(state):
    accept(state)
    state.now[0] += timedelta(days=8)
    second = state.open()  # Distinct connection and instance RLock, same real DB.
    entered, release, attempting = Event(), Event(), Event()
    late = owner(context="context-after-snapshot")
    def retained():
        entered.set()
        assert release.wait(8)
        return frozenset({state.owner.owner_id})
    def mutate():
        attempting.set()
        try:
            return second.accept(late, 1, "artefact.create", 1, REQUEST)
        except JournalError as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as workers:
        pruning = workers.submit(state.journal.prune_live, retained)
        try:
            assert entered.wait(3)
            mutation = workers.submit(mutate)
            assert attempting.wait(3)
            # Actual PRAGMA busy_timeout is 1s. A provider-before-transaction or
            # instance-lock-only implementation lets this other instance accept.
            outcome = mutation.result(timeout=3)
            assert isinstance(outcome, JournalError) and outcome.code == "unavailable"
        finally:
            release.set()
        assert pruning.result(timeout=3) == 1
    assert inventory(state) == (1, 0)  # Expired selector gone, live high-water kept.
    after = second.accept(late, 1, "artefact.create", 1, REQUEST)
    assert after.dispatch  # Explicit first acceptance only after the fence ends.
    assert state.journal.prune_live(lambda: frozenset({state.owner.owner_id, late.owner_id})) == 0
    assert inventory(state) == (2, 1)  # Fresh evidence is never evicted.


def test_live_prune_bad_supplier_rolls_back_and_releases_write_fence(state):
    accept(state)
    before = inventory(state)
    with pytest.raises(JournalError) as caught:
        state.journal.prune_live(lambda: [state.owner.owner_id])
    assert caught.value.code == "invalid" and inventory(state) == before
    assert accept(state, sequence=2).dispatch
