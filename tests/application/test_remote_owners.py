"""Service-owned lifetimes, canonical composition and journal recovery."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

import config
from brain_connection import EntrySurface, RemoteCredential
from brain_connection._secrets import generate_secret, secret_digest
from _application.adapter import ApplicationAdapter
from _application.preparation import canonical_json, content_digest
from _application.registry import current_request_resolver
from _application.results import Ok
from _bootstrap import private_files
from _bootstrap.consent_owner import ConsentOwner, validate_private_parent
from _bootstrap.consent_state import StoreClosedError
from _bootstrap.file_lock import exclusive_file_lock
from _command_interface.remote_authorisation import RemoteAuthorityError
from _command_interface.remote_journal import JournalOwner, RemoteOperationJournal
from _command_interface import remote_owners
from _command_interface.remote_owners import RemoteOwners, OwnerLifecycleError
from _common._yaml import dump_mapping_text


from remote_test_support import hosted


def invoke(reservation, command, payload):
    context = reservation.composer.compose(command_id=command, invocation_id="life-" + uuid4().hex)
    return ApplicationAdapter(reservation.composer.catalogue, current_request_resolver()).invoke(context, command, payload)


def test_real_owner_acceptance_and_recovery_share_one_proof_contract(hosted):
    opened = hosted.open()
    assert opened.live_proof != opened.recovery_proof
    assert opened.live_proof not in repr(opened) and opened.recovery_proof not in repr(opened)
    directory = hosted.tmp / "journal"
    private_files.create_dir(directory)
    journal = RemoteOperationJournal(directory, hosted.resource, hosted.generation)
    try:
        with hosted.reserve(opened) as reservation:
            old_owner = JournalOwner(reservation.receipt_ownership, reservation.service_generation,
                                     reservation.recovery_digest)
            assert old_owner.recovery_digest == secret_digest(opened.recovery_proof)
            version = next(entry.command_version for entry in reservation.composer.catalogue.entries
                           if entry.command_id == "vault.read-file")
            accepted = journal.accept(old_owner, 1, "vault.read-file", version,
                                      content_digest(canonical_json({"path": "README.md"})))
            assert accepted.dispatch
        assert hosted.close(opened).state == "closed"
        fresh = hosted.open()
        with hosted.reserve(fresh, "invocation.read") as current:
            current.composer.identity()  # Current independent owner and policy.
            recovered = journal.recover(opened.owner_id, opened.recovery_proof,
                current.receipt_ownership.principal, sequence=1)
            assert recovered.invocation_id == accepted.record.invocation_id
            assert recovered.owner.ownership == old_owner.ownership
            assert current.receipt_ownership != old_owner.ownership
        assert hosted.close(fresh).state == "closed"
    finally:
        journal.close()


def test_retained_composer_keeps_canonical_discovery_cursor(hosted):
    opened = hosted.open()
    with hosted.reserve(opened, "command.list") as first:
        composer = first.composer
        page = invoke(first, "command.list", {"page_size": 1}).result
        assert isinstance(page, Ok) and page.result.next_cursor is not None
        cursor = asdict(page.result.next_cursor)
        first_command = page.result.entries[0].command_id
    with hosted.reserve(opened, "command.list") as following:
        assert following.composer is composer
        page = invoke(following, "command.list", {"page_size": 1, "cursor": cursor}).result
        assert isinstance(page, Ok)
        assert page.result.entries[0].command_id != first_command


def test_close_drains_real_reservation_and_is_idempotent_without_tombstones(hosted):
    opened = hosted.open()
    with hosted.reserve(opened) as active:
        owner = active.composer._authority.owner
        assert Path(owner.private_directory).parent == hosted.parent
        assert hosted.close(opened).state == "draining"
        with pytest.raises(OwnerLifecycleError):
            with hosted.reserve(opened):
                pytest.fail("closed owner admitted more work")
        assert owner.store.snapshot(()) is not None
    with pytest.raises(StoreClosedError):
        owner.store.snapshot(())
    assert not owner.private_directory.exists()
    assert hosted.close(opened).state == "closed"
    assert not hosted.manager._owners and hosted.manager.wait_drained(0)


def test_same_owner_has_one_effectful_reservation(hosted):
    opened = hosted.open()
    with hosted.reserve(opened, "document.write-body"):
        with pytest.raises(OwnerLifecycleError) as caught:
            with hosted.reserve(opened, "document.write-body"):
                pytest.fail("second effectful operation entered")
        assert caught.value.code == "busy"
        with hosted.reserve(opened):
            pass  # Reads remain separately bounded by HTTP's operation counters.


def test_pending_opens_consume_capacity_before_storage_allocation(hosted, monkeypatch):
    entered, release = Event(), Event()
    native_owner = remote_owners.ConsentOwner
    created = []
    def paused(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("fixture construction was not released")
        owner = native_owner(*args, **kwargs)
        created.append(owner)
        return owner
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_OWNERS", 1)
        patch.setattr(remote_owners, "ConsentOwner", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(hosted.open)
            try:
                assert entered.wait(3)
                with pytest.raises(OwnerLifecycleError) as caught:
                    hosted.open("two")
                assert caught.value.code == "capacity"
            finally:
                release.set()
            first.result(timeout=5)
    assert len(created) == 1


def test_concurrent_open_and_stop_cleans_unpublished_owner(hosted, monkeypatch):
    entered, release = Event(), Event()
    native_owner = remote_owners.ConsentOwner
    allocated = []
    def paused(*args, **kwargs):
        owner = native_owner(*args, **kwargs)
        allocated.append(owner)
        entered.set()
        if not release.wait(5):
            raise RuntimeError("fixture construction was not released")
        return owner
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "ConsentOwner", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            opening = pool.submit(hosted.open)
            try:
                assert entered.wait(3)
                hosted.manager.stop()
            finally:
                release.set()
            with pytest.raises(OwnerLifecycleError):
                opening.result(timeout=5)
    assert hosted.manager.wait_drained(0)
    assert allocated and not allocated[0].private_directory.exists()


def test_stop_only_marks_idle_owners_then_explicit_batch_drains(hosted, monkeypatch):
    opened = hosted.open()
    entry = hosted.manager._owners[opened.owner_id]
    def forbidden(*_args):
        pytest.fail("stop performed potentially blocking native cleanup")
    with monkeypatch.context() as patch:
        patch.setattr(hosted.manager, "_destroy", forbidden)
        hosted.manager.stop()
    assert entry.authority.owner.store.snapshot(()) is not None
    assert not hosted.manager.wait_drained(0)
    assert hosted.manager.drain_idle()[0].state == "closed"
    assert hosted.manager.wait_drained(0)


def test_unpublished_cleanup_failure_retains_capacity_and_drain_evidence(hosted, monkeypatch):
    def fail_composer(**_kwargs):
        raise RuntimeError("fixture composer initialisation failure")
    def fail_delete(_path):
        raise PermissionError("fixture pin cleanup failure")
    import _bootstrap.consent_owner as consent_module
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_PRINCIPAL_OWNERS", 1)
        patch.setattr(remote_owners, "RemoteContextComposer", fail_composer)
        patch.setattr(consent_module.shutil, "rmtree", fail_delete)
        with pytest.raises(RuntimeError, match="composer initialisation"):
            hosted.open()
        assert len(hosted.manager._cleanup) == 1
        assert not hosted.manager.wait_drained(0)
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open()
        assert caught.value.code == "capacity"
    failed = next(iter(hosted.manager._cleanup.values())).owner
    with pytest.raises(StoreClosedError):
        failed.store.snapshot(())


def test_bounded_native_close_timeout_is_reported_as_cleanup_required(hosted):
    opened = hosted.open()
    owner = hosted.manager._owners[opened.owner_id].authority.owner
    # This is a native lock-contention test, not a wall-clock timing assertion.
    # Release the native lock before executor shutdown even when the future's
    # deadline detects a regression to an unbounded native close wait.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with exclusive_file_lock(owner.coordination_path):
            result = pool.submit(hosted.close, opened).result(timeout=4)
    assert result.state == "cleanup_required"
    with pytest.raises(StoreClosedError):
        owner.store.snapshot(())
    assert not hosted.manager.wait_drained(0)
    assert hosted.close(opened).state == "cleanup_required"


def test_positive_registration_revocation_cannot_restore_old_owner(hosted):
    opened = hosted.open()
    removed = deepcopy(hosted.raw)
    removed["vault"]["operators"] = removed["vault"]["operators"][1:]
    hosted.path.write_text(dump_mapping_text(removed))
    with pytest.raises(RemoteAuthorityError):
        with hosted.reserve(opened):
            pytest.fail("revoked owner admitted")
    hosted.path.write_text(dump_mapping_text(hosted.raw))
    with pytest.raises((RemoteAuthorityError, OwnerLifecycleError)):
        with hosted.reserve(opened):
            pytest.fail("restored registration resurrected old owner")
    fresh = hosted.open()
    with hosted.reserve(fresh):
        pass


def test_wrong_bearer_does_not_terminally_revoke_valid_owner(hosted):
    opened = hosted.open()
    with pytest.raises(RemoteAuthorityError):
        with hosted.reserve(opened, bearer="wrong-presented-bearer"):
            pytest.fail("bad bearer admitted")
    assert not hosted.manager._owners[opened.owner_id].closing
    with hosted.reserve(opened):
        pass


@pytest.mark.parametrize("request_kind", ["reserve", "close"])
def test_registration_loss_after_presented_credential_verification_ends_owner(hosted, monkeypatch, request_kind):
    opened = hosted.open()
    verify = hosted.registry.verify
    observed = []

    def verify_then_remove_registration(*args, **kwargs):
        credential = verify(*args, **kwargs)
        removed = deepcopy(hosted.raw)
        removed["vault"]["operators"] = []
        hosted.path.write_text(dump_mapping_text(removed))
        observed.append(True)
        return credential

    try:
        with monkeypatch.context() as patch:
            patch.setattr(hosted.registry, "verify", verify_then_remove_registration)
            with pytest.raises(RemoteAuthorityError):
                if request_kind == "close":
                    hosted.close(opened)
                else:
                    with hosted.reserve(opened):
                        pytest.fail("Missing operator registration admitted work")
    finally:
        hosted.path.write_text(dump_mapping_text(hosted.raw))
    assert observed == [True]
    with pytest.raises((RemoteAuthorityError, OwnerLifecycleError)):
        with hosted.reserve(opened):
            pytest.fail("Restoring registration revived an owner after observed rejection")


@pytest.mark.parametrize("request_kind", ["reserve", "close"])
@pytest.mark.parametrize("other", ["principal", "credential"])
def test_another_valid_credential_cannot_adopt_or_revoke_owner(hosted, request_kind, other):
    opened = hosted.open()
    name = "two"
    if other == "credential":
        name = "alternate"
        alternate = RemoteCredential.generate(hosted.resource, EntrySurface.MCP)
        _, binding = config.authenticate_operator_binding("local-one", hosted.raw)
        hosted.registry.issue(alternate, binding)
        hosted.credentials[name] = alternate
    with pytest.raises((RemoteAuthorityError, OwnerLifecycleError)):
        if request_kind == "close":
            hosted.close(opened, name=name)
        else:
            with hosted.reserve(opened, name=name):
                pytest.fail("Another valid credential adopted the owner")
    assert not hosted.manager._owners[opened.owner_id].closing
    with hosted.reserve(opened):
        pass


def test_transient_authority_unavailability_preserves_owner(hosted, monkeypatch):
    opened = hosted.open()
    def unavailable(_credential):
        raise RemoteAuthorityError("authority_unavailable", "Fixture authority is unavailable.")
    with monkeypatch.context() as patch:
        patch.setattr(hosted.resolver, "resolve", unavailable)
        with pytest.raises(RemoteAuthorityError):
            with hosted.reserve(opened):
                pytest.fail("unverifiable authority admitted")
    assert not hosted.manager._owners[opened.owner_id].closing
    with hosted.reserve(opened):
        pass


def test_private_parent_normalises_actual_path_and_refuses_inside_vault(hosted):
    inside = hosted.root / ".brain" / "private-owner-parent"
    private_files.create_dir(inside)
    # Construct a traversal that resolves to the real fixture vault regardless
    # of where command_vault_clone allocated it.
    traversed = hosted.root.parent / "external" / ".." / hosted.root.name / ".brain" / "private-owner-parent"
    with pytest.raises(ValueError, match="outside the Brain"):
        validate_private_parent(hosted.root, traversed)
    outside = hosted.parent / "unused" / ".."
    assert validate_private_parent(hosted.root, outside) == hosted.parent
    with pytest.raises(ValueError, match="absolute"):
        validate_private_parent(hosted.root, Path("relative-parent"))
    alias = hosted.tmp / "parent-alias"
    alias.symlink_to(hosted.parent, target_is_directory=True)
    with pytest.raises(OSError):
        validate_private_parent(hosted.root, alias)


def test_private_parent_refuses_case_aliased_vault_ancestry_when_supported(hosted):
    alias_root = hosted.root.with_name(hosted.root.name.swapcase())
    if alias_root == hosted.root or not alias_root.exists() or not alias_root.samefile(hosted.root):
        pytest.skip("Fixture volume does not expose a case-insensitive root alias")
    inside = hosted.root / ".brain" / "private-case-parent"
    private_files.create_dir(inside)
    with pytest.raises(ValueError, match="outside the Brain"):
        validate_private_parent(hosted.root, alias_root / ".brain" / inside.name)


def test_principal_and_service_limits_do_not_evict_live_owners(hosted, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_OWNERS", 3)
        patch.setattr(remote_owners, "_MAX_PRINCIPAL_OWNERS", 2)
        one, two = hosted.open(), hosted.open()
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open()
        assert caught.value.code == "capacity"
        other = hosted.open("two")
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open("two")
        assert caught.value.code == "capacity"
        with hosted.reserve(one), hosted.reserve(two), hosted.reserve(other, name="two"):
            pass
        assert hosted.close(one).state == "closed"
        replacement = hosted.open()
        with hosted.reserve(replacement):
            pass


def test_simultaneous_close_claims_native_cleanup_once(hosted, monkeypatch):
    opened = hosted.open()
    owner = hosted.manager._owners[opened.owner_id].authority.owner
    native_close = owner.close
    entered, release = Event(), Event()
    calls = []
    def paused_close(*, lock_timeout):
        calls.append(lock_timeout)
        entered.set()
        if not release.wait(5):
            raise RuntimeError("fixture native close was not released")
        return native_close(lock_timeout=lock_timeout)
    with monkeypatch.context() as patch:
        patch.setattr(owner, "close", paused_close)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(hosted.close, opened)
            try:
                assert entered.wait(3)
                second = pool.submit(hosted.close, opened)
                assert second.result(timeout=3).state == "draining"
            finally:
                release.set()
            assert first.result(timeout=5).state == "closed"
    assert len(calls) == 1 and 0 < calls[0] <= 60


def test_constructor_coordination_wait_is_bounded_without_allocating_pins(hosted):
    existing = hosted.open()
    owner = hosted.manager._owners[existing.owner_id].authority.owner
    before = set(hosted.parent.iterdir())
    # Native lock exits before the executor joins a regressed waiting worker.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with exclusive_file_lock(owner.coordination_path):
            from _bootstrap.file_lock import MutationLockError
            with pytest.raises(MutationLockError):
                pool.submit(hosted.open).result(timeout=4)
    assert set(hosted.parent.iterdir()) == before
    assert hosted.manager._opening == 0 and not hosted.manager._cleanup


def test_blocked_owner_authority_does_not_block_stop_or_another_owner(hosted, monkeypatch):
    first, second = hosted.open(), hosted.open("two")
    authority = hosted.manager._owners[first.owner_id].authority
    current = authority.current
    entered, release = Event(), Event()
    def blocked():
        entered.set()
        if not release.wait(5):
            raise RuntimeError("fixture authority check was not released")
        return current()
    def reserve_first():
        with hosted.reserve(first):
            pytest.fail("stopped service admitted the previously blocked caller")
    with monkeypatch.context() as patch:
        patch.setattr(authority, "current", blocked)
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = pool.submit(reserve_first)
            try:
                assert entered.wait(3)
                # Each deadline detects lock-order regressions; finally releases
                # the blocked authority BEFORE executor shutdown joins workers.
                unrelated = pool.submit(hosted.close, second, "two")
                assert unrelated.result(timeout=3).state == "closed"
                stopping = pool.submit(hosted.manager.stop)
                stopping.result(timeout=3)
            finally:
                release.set()
            with pytest.raises(OwnerLifecycleError) as caught:
                pending.result(timeout=5)
            assert caught.value.code == "stopping"


def test_close_captured_owner_removed_by_another_close_stays_idempotent(hosted, monkeypatch):
    opened = hosted.open()
    native_current = hosted.manager._current_entry_authority
    captured, release = Event(), Event()
    def pause_first(owner_id, entry):
        if not captured.is_set():
            captured.set()
            if not release.wait(5):
                raise RuntimeError("fixture captured close was not released")
        return native_current(owner_id, entry)
    with monkeypatch.context() as patch:
        patch.setattr(hosted.manager, "_current_entry_authority", pause_first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(hosted.close, opened)
            try:
                assert captured.wait(3)
                second = pool.submit(hosted.close, opened)
                assert second.result(timeout=3).state == "closed"
                assert opened.owner_id not in hosted.manager._owners
            finally:
                release.set()  # Always release before executor joins workers.
            assert first.result(timeout=5).state == "closed"


def test_external_owner_state_closure_is_not_reported_as_verified_cleanup(hosted):
    opened = hosted.open()
    entry = hosted.manager._owners[opened.owner_id]
    entry.authority.owner.store.close()  # Native pin cleanup did not run.
    assert entry.authority.owner.private_directory.exists()
    assert hosted.close(opened).state == "cleanup_required"
    assert not hosted.manager.wait_drained(0)


def test_busy_retained_duplicate_can_borrow_only_metadata(hosted):
    from _command_interface.remote_owners import OwnerBorrow
    opened = hosted.open()
    directory = hosted.tmp / "borrow-journal"
    private_files.create_dir(directory)
    journal = RemoteOperationJournal(directory, hosted.resource, hosted.generation)
    command = "document.write-body"
    version = next(entry.command_version for entry in hosted.resolver._catalogue.entries if entry.command_id == command)
    digest = content_digest(canonical_json({"fixture": "first effect"}))
    try:
        with hosted.reserve(opened, command) as actual:
            original = JournalOwner(actual.receipt_ownership, actual.service_generation, actual.recovery_digest)
            accepted = journal.accept(original, 1, command, version, digest)
            with pytest.raises(OwnerLifecycleError) as caught:
                with hosted.reserve(opened, command):
                    pytest.fail("second effectful admission entered")
            assert caught.value.code == "busy"
            before = (directory / "journal.sqlite3").read_bytes()
            with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
                    bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
                    command_id=command) as borrowed:
                assert isinstance(borrowed, OwnerBorrow) and not hasattr(borrowed, "composer")
                assert borrowed.receipt_ownership == actual.receipt_ownership
                entry = hosted.manager._owners[opened.owner_id]
                assert entry.active == 2 and entry.effectful
                selected = JournalOwner(borrowed.receipt_ownership, borrowed.service_generation, borrowed.recovery_digest)
                assert journal.lookup(selected, 1, command, version, digest) == accepted.record
                assert journal.lookup(selected, 2, command, version, digest) is None
                # Outcome disclosure requires its own current fixed STATUS
                # reservation; metadata borrowing provides no composer bypass.
                with hosted.reserve(opened, "invocation.read") as status:
                    assert status.receipt_ownership == actual.receipt_ownership
            assert entry.active == 1 and entry.effectful
            assert (directory / "journal.sqlite3").read_bytes() == before
    finally:
        journal.close()


def test_borrow_does_not_claim_effectful_slot_or_construct_another_owner(hosted):
    opened = hosted.open()
    entry = hosted.manager._owners[opened.owner_id]
    directory = entry.authority.owner.private_directory
    with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
            bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
            command_id="document.write-body"):
        assert entry.active == 1 and not entry.effectful
        with hosted.reserve(opened, "document.write-body"):
            assert entry.active == 2 and entry.effectful
        assert entry.active == 1 and not entry.effectful
        assert len(hosted.manager._owners) == 1
        assert entry.authority.owner.private_directory == directory
    assert entry.active == 0 and not entry.effectful


def test_close_drains_existing_borrow_and_refuses_new_borrows(hosted):
    opened = hosted.open()
    entry = hosted.manager._owners[opened.owner_id]
    assert hosted.manager.is_accepting(opened.owner_id)
    with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
            bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
            command_id="document.write-body"):
        assert hosted.close(opened).state == "draining"
        assert not hosted.manager.is_accepting(opened.owner_id)
        assert entry.authority.owner.store.snapshot(()) is not None
        with pytest.raises(OwnerLifecycleError) as caught:
            with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
                    bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
                    command_id="document.write-body"):
                pytest.fail("closing owner admitted a new metadata borrow")
        assert caught.value.code == "closing"
        assert entry.active == 1
    assert not hosted.manager.is_accepting(opened.owner_id)
    assert opened.owner_id not in hosted.manager._owners
    with pytest.raises(StoreClosedError):
        entry.authority.owner.store.snapshot(())


def test_borrow_uses_current_credential_scope_and_actual_command_permissions(hosted):
    opened = hosted.open()
    entry = hosted.manager._owners[opened.owner_id]
    with pytest.raises(RemoteAuthorityError) as caught:
        with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
                bearer=hosted.credentials["two"].bearer, surface=EntrySurface.MCP,
                command_id="document.write-body"):
            pytest.fail("foreign credential borrowed another owner's metadata")
    assert caught.value.reason == "authentication"
    with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
            bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
            command_id="document.write-body"):
        pass  # A wrong presenter cannot revoke this owner's valid authority.
    with pytest.raises(RemoteAuthorityError) as caught:
        with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
                bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
                command_id="maintenance.list"):
            pytest.fail("MCP borrow reached a CLI-only command")
    assert caught.value.reason == "unsupported_remote"
    changed = deepcopy(hosted.raw)
    changed["vault"]["profiles"]["remote-full"]["allow"].remove("document.write-body")
    hosted.path.write_text(dump_mapping_text(changed))
    with pytest.raises(RemoteAuthorityError) as caught:
        with hosted.manager.borrow(owner_id=opened.owner_id, live_proof=opened.live_proof,
                bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP,
                command_id="document.write-body"):
            pytest.fail("borrow ignored current command permission")
    assert caught.value.reason == "permission"
    assert entry.active == 0 and not entry.effectful
    # Lifecycle observation is deliberately not a current permission grant.
    assert hosted.manager.is_accepting(opened.owner_id)


def test_is_accepting_is_only_manager_metadata_without_policy_io(hosted, monkeypatch):
    opened = hosted.open()
    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata observation performed authentication/configuration I/O")
    with monkeypatch.context() as patch:
        patch.setattr(hosted.manager, "_current_entry_authority", forbidden)
        patch.setattr(hosted.manager, "_check_presented_credential", forbidden)
        patch.setattr(hosted.resolver, "resolve", forbidden)
        assert hosted.manager.is_accepting(opened.owner_id)
        assert not hosted.manager.is_accepting("absent-owner")
        hosted.manager.stop()
        assert not hosted.manager.is_accepting(opened.owner_id)


def test_late_first_journal_row_is_closed_after_preclose_reservation_releases(hosted):
    opened = hosted.open()
    directory = hosted.tmp / "late-first-row"
    private_files.create_dir(directory)
    journal = RemoteOperationJournal(directory, hosted.resource, hosted.generation)
    command, digest = "document.write-body", content_digest("late first invocation")
    version = next(entry.command_version for entry in hosted.resolver._catalogue.entries if entry.command_id == command)
    try:
        with hosted.reserve(opened, command) as admitted:
            selected = JournalOwner(admitted.receipt_ownership, admitted.service_generation, admitted.recovery_digest)
            assert hosted.close(opened).state == "draining"
            journal.close_owner(opened.owner_id)  # No row exists yet.
            accepted = journal.accept(selected, 1, command, version, digest)
            assert accepted.dispatch
        # This is host finalisation, not a callback held under the manager lock.
        if not hosted.manager.is_accepting(opened.owner_id):
            journal.close_owner(opened.owner_id)
        from _command_interface.remote_journal import JournalError
        with pytest.raises(JournalError) as caught:
            journal.lookup(selected, 1, command, version, digest)
        assert caught.value.code == "closed"
        recovered = journal.recover(opened.owner_id, opened.recovery_proof,
                                    admitted.receipt_ownership.principal, sequence=1)
        assert recovered == accepted.record
    finally:
        journal.close()




def owner_admin_cli(hosted, name="one"):
    credential = RemoteCredential.generate(hosted.resource, EntrySurface.CLI)
    _, binding = config.authenticate_operator_binding("local-" + name, hosted.raw)
    hosted.registry.issue(credential, binding)
    verified = hosted.resolver.verify_credential(credential.bearer, surface=EntrySurface.CLI)
    return credential, verified


def owner_admin_promote(hosted, name="one"):
    changed = deepcopy(hosted.raw)
    changed["vault"]["profiles"]["administrator"] = {
        "allow": [entry.command_id for entry in hosted.resolver._catalogue.entries]}
    for operator in changed["vault"]["operators"]:
        if operator["id"] == name:
            operator["profile"] = "administrator"
    hosted.path.write_text(dump_mapping_text(changed))
    return changed


def test_ownerless_own_inventory_and_reclaim_work_at_owner_capacity_without_open(hosted, monkeypatch):
    _credential, actor = owner_admin_cli(hosted)
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_OWNERS", 3)
        patch.setattr(remote_owners, "_MAX_PRINCIPAL_OWNERS", 2)
        first, second, other = hosted.open(), hosted.open(), hosted.open("two")
        before = set(hosted.parent.iterdir())
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open()
        assert caught.value.code == "capacity"
        listed = hosted.manager.list_owners(actor)
        assert {owner.owner_id for owner in listed.owners} == {first.owner_id, second.owner_id}
        assert listed.opening_count == 0
        assert {owner.owner_kind for owner in listed.owners} == {"mcp-instance"}
        assert {owner.state for owner in listed.owners} == {"open"}
        assert set(hosted.parent.iterdir()) == before  # No transient approval owner/CLI holder.
        assert hosted.manager.reclaim(actor, owner_id=first.owner_id).state == "closed"
        assert other.owner_id in hosted.manager._owners
        replacement = hosted.open()
        assert replacement.owner_id != first.owner_id


def test_ownerless_scope_is_principal_wide_and_other_principals_need_current_admin(hosted):
    _credential, actor = owner_admin_cli(hosted)
    own, other = hosted.open(), hosted.open("two")
    with pytest.raises(OwnerLifecycleError) as caught:
        hosted.manager.reclaim(actor, owner_id=other.owner_id)
    assert caught.value.code == "invalid_owner"
    assert hosted.manager.is_accepting(other.owner_id)
    for operation in (
        lambda: hosted.manager.list_owners(actor, include_other_principals=True),
        lambda: hosted.manager.reclaim(actor, owner_id=other.owner_id, include_other_principals=True),
    ):
        with pytest.raises(RemoteAuthorityError) as caught:
            operation()
        assert caught.value.reason == "permission"
    promoted = owner_admin_promote(hosted)
    listed = hosted.manager.list_owners(actor, include_other_principals=True)
    assert {owner.owner_id for owner in listed.owners} == {own.owner_id, other.owner_id}
    # Raw command allow-list equality is not administrator identity. Removing the
    # exact current administrator profile immediately removes cross-principal scope.
    promoted["vault"]["operators"][0]["profile"] = "remote-full"
    hosted.path.write_text(dump_mapping_text(promoted))
    with pytest.raises(RemoteAuthorityError) as caught:
        hosted.manager.reclaim(actor, owner_id=other.owner_id, include_other_principals=True)
    assert caught.value.reason == "permission"
    assert hosted.manager.is_accepting(other.owner_id)


def test_ownerless_reclaim_drains_real_work_without_its_live_proof(hosted):
    _credential, actor = owner_admin_cli(hosted)
    opened = hosted.open()  # Its MCP credential differs from the actor's CLI credential.
    entry = hosted.manager._owners[opened.owner_id]
    with hosted.reserve(opened, "document.write-body"):
        assert hosted.manager.reclaim(actor, owner_id=opened.owner_id).state == "draining"
        listed = hosted.manager.list_owners(actor)
        assert len(listed.owners) == 1
        state = listed.owners[0]
        assert state.state == "draining" and state.active_operations == 1 and state.effectful
        assert entry.authority.owner.store.snapshot(()) is not None
        with pytest.raises(OwnerLifecycleError):
            with hosted.reserve(opened):
                pytest.fail("reclaimed owner admitted more work")
    assert opened.owner_id not in hosted.manager._owners
    assert not entry.authority.owner.private_directory.exists()
    assert hosted.manager.reclaim(actor, owner_id=opened.owner_id).state == "closed"


def test_current_admin_can_reclaim_a_target_with_a_revoked_credential(hosted):
    _credential, actor = owner_admin_cli(hosted)
    target = hosted.open("two")
    owner_admin_promote(hosted)
    hosted.registry.revoke(hosted.credentials["two"].credential_id)
    # Target authentication cannot be required: lost/revoked credentials are why
    # this independent, current-principal lifecycle control exists.
    assert hosted.manager.reclaim(actor, owner_id=target.owner_id,
                                  include_other_principals=True).state == "closed"
    assert target.owner_id not in hosted.manager._owners


def test_ownerless_controls_revalidate_cli_credential_and_explicit_profile(hosted):
    credential, actor = owner_admin_cli(hosted)
    opened = hosted.open()
    mcp = hosted.resolver.verify_credential(hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
    for operation in (
        lambda: hosted.manager.list_owners(mcp),
        lambda: hosted.manager.reclaim(mcp, owner_id=opened.owner_id),
    ):
        with pytest.raises(RemoteAuthorityError) as caught:
            operation()
        assert caught.value.reason == "unsupported_remote"
    no_profile = deepcopy(hosted.raw)
    del no_profile["vault"]["operators"][0]["profile"]
    hosted.path.write_text(dump_mapping_text(no_profile))
    with pytest.raises(RemoteAuthorityError):
        hosted.manager.reclaim(actor, owner_id=opened.owner_id)
    assert hosted.manager.is_accepting(opened.owner_id)
    hosted.path.write_text(dump_mapping_text(hosted.raw))
    hosted.registry.revoke(credential.credential_id)
    with pytest.raises(RemoteAuthorityError) as caught:
        hosted.manager.list_owners(actor)
    assert caught.value.reason == "authentication"
    assert hosted.manager.is_accepting(opened.owner_id)


def test_ownerless_inventory_revalidates_after_metadata_snapshot(hosted, monkeypatch):
    credential, actor = owner_admin_cli(hosted)
    hosted.open()
    native, calls = hosted.resolver.resolve, []
    def revoke_on_second(selected):
        calls.append(selected)
        if len(calls) == 2:
            hosted.registry.revoke(credential.credential_id)
        return native(selected)
    monkeypatch.setattr(hosted.resolver, "resolve", revoke_on_second)
    with pytest.raises(RemoteAuthorityError) as caught:
        hosted.manager.list_owners(actor)
    assert caught.value.reason == "authentication" and len(calls) == 2


def test_ownerless_inventory_reports_pending_construction_at_cap(hosted, monkeypatch):
    _credential, actor = owner_admin_cli(hosted)
    entered, release = Event(), Event()
    native = remote_owners.ConsentOwner
    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return native(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_OWNERS", 1)
        patch.setattr(remote_owners, "ConsentOwner", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            opening = pool.submit(hosted.open)
            try:
                assert entered.wait(3)
                inventory = hosted.manager.list_owners(actor)
                assert inventory.owners == () and inventory.opening_count == 1
                with pytest.raises(OwnerLifecycleError) as caught:
                    hosted.open()
                assert caught.value.code == "capacity"
            finally:
                release.set()
            opening.result(timeout=5)


def test_ownerless_unpublished_cleanup_stays_visible_and_does_not_free_capacity(hosted, monkeypatch):
    _credential, actor = owner_admin_cli(hosted)
    def fail_composer(**_kwargs):
        raise RuntimeError("fixture composer initialisation failure")
    def fail_delete(_path):
        raise PermissionError("fixture pin cleanup failure")
    import _bootstrap.consent_owner as consent_module
    with monkeypatch.context() as patch:
        patch.setattr(remote_owners, "_MAX_PRINCIPAL_OWNERS", 1)
        patch.setattr(remote_owners, "RemoteContextComposer", fail_composer)
        patch.setattr(consent_module.shutil, "rmtree", fail_delete)
        with pytest.raises(RuntimeError, match="composer initialisation"):
            hosted.open()
        inventory = hosted.manager.list_owners(actor)
        assert len(inventory.owners) == 1 and inventory.opening_count == 0
        failed = inventory.owners[0]
        assert failed.owner_kind == "mcp-instance" and failed.state == "cleanup_required"
        assert hosted.manager.reclaim(actor, owner_id=failed.owner_id).state == "cleanup_required"
        with pytest.raises(OwnerLifecycleError) as caught:
            hosted.open()
        assert caught.value.code == "capacity"
    assert not hosted.manager.wait_drained(0)


def test_ownerless_concurrent_reclaim_uses_one_real_native_cleanup(hosted, monkeypatch):
    _credential, actor = owner_admin_cli(hosted)
    opened = hosted.open()
    owner = hosted.manager._owners[opened.owner_id].authority.owner
    native, calls = owner.close, []
    entered, release = Event(), Event()
    def paused(*, lock_timeout):
        calls.append(lock_timeout)
        entered.set()
        assert release.wait(5)
        return native(lock_timeout=lock_timeout)
    with monkeypatch.context() as patch:
        patch.setattr(owner, "close", paused)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(hosted.manager.reclaim, actor, owner_id=opened.owner_id)
            try:
                assert entered.wait(3)
                second = pool.submit(hosted.manager.reclaim, actor, owner_id=opened.owner_id)
                assert second.result(timeout=3).state == "draining"
                inventory = hosted.manager.list_owners(actor)
                assert inventory.owners[0].state == "finalising"
            finally:
                release.set()
            assert first.result(timeout=5).state == "closed"
    assert len(calls) == 1


def test_trusted_owner_instance_limits_are_actual_and_reportable(hosted):
    _credential, actor = owner_admin_cli(hosted)
    hosted.manager.stop()  # Only the newly configured manager owns work in this fixture.
    configured = RemoteOwners(resolver=hosted.resolver, private_parent=hosted.parent,
                              max_owners=2, max_principal_owners=1)
    try:
        assert (configured.max_owners, configured.max_principal_owners) == (2, 1)
        first = configured.open(bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        with pytest.raises(OwnerLifecycleError) as own_cap:
            configured.open(bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        assert own_cap.value.code == "capacity"  # The service still has an unused slot.
        second = configured.open(bearer=hosted.credentials["two"].bearer, surface=EntrySurface.MCP)
        with pytest.raises(OwnerLifecycleError) as caught:
            configured.open(bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        assert caught.value.code == "capacity"
        assert {owner.owner_id for owner in configured.list_owners(actor).owners} == {first.owner_id}
        assert configured.reclaim(actor, owner_id=first.owner_id).state == "closed"
        replacement = configured.open(bearer=hosted.credentials["one"].bearer, surface=EntrySurface.MCP)
        assert replacement.owner_id != first.owner_id and second.owner_id in configured._owners
    finally:
        configured.stop()
        configured.drain_idle(limit=128)
        assert configured.wait_drained(0)


@pytest.mark.parametrize("limits", [
    {"max_owners": 0}, {"max_owners": False}, {"max_owners": 129},
    {"max_principal_owners": 0}, {"max_principal_owners": 17},
])
def test_trusted_owner_limits_refuse_invalid_or_above_foundation_configuration(hosted, limits):
    with pytest.raises(ValueError, match="owner limits"):
        RemoteOwners(resolver=hosted.resolver, private_parent=hosted.parent, **limits)




def test_retained_owner_metadata_keeps_closing_lifetime_until_real_reservation_releases(hosted, monkeypatch):
    opened = hosted.open()
    with hosted.reserve(opened, "vault.read-config"):
        assert hosted.close(opened).state == "draining"
        entry = hosted.manager._owners[opened.owner_id]
        with monkeypatch.context() as patch:
            patch.setattr(entry.authority, "current", lambda: pytest.fail("metadata read policy I/O"))
            retained = hosted.manager.retained_owner_ids()
            assert isinstance(retained, frozenset) and opened.owner_id in retained
    assert opened.owner_id not in hosted.manager.retained_owner_ids()
