"""Real remote composition through canonical application, consent and output owners."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
import threading
from uuid import uuid4

import pytest

import config
from _common import hash_key
from _common._yaml import dump_mapping_text
from _bootstrap import private_files
from _bootstrap.consent_owner import ConsentOwner
from _bootstrap.consent_state import StoreClosedError
from _application.adapter import ApplicationAdapter
from _application.consent import ConsentError, ConsentScope
from _application.registry import current_application_catalogue, current_request_resolver
from _application.results import Ok
from _application.receipts import OutcomeReference, ReceiptState
from _command_interface.direct import DirectContextComposer, InvalidResultSession
from _command_interface.remote import RemoteContextComposer
from _command_interface.remote_authorisation import RemoteAuthorisationResolver, RemoteAuthorityError
from _command_interface.remote_credentials import CredentialRegistry
from brain_connection import EntrySurface, RemoteCredential


@pytest.fixture
def hosted(command_vault_clone, tmp_path):
    root = command_vault_clone.vault_root
    (root / "README.md").write_text("# Remote composition fixture\n")
    catalogue = current_application_catalogue()
    raw = {"vault": {"profiles": {
        "remote-full": {"allow": [entry.command_id for entry in catalogue.entries]},
        "remote-none": {"allow": []}}, "operators": [
            {"id": name, "profile": "remote-full", "auth": {"type": "key", "hash": hash_key("local-" + name)}}
            for name in ("one", "two")]}}
    path = root / ".brain/config.yaml"
    path.write_text(dump_mapping_text(raw))
    private_files.create_dir(tmp_path / "remote-credentials")
    registry = CredentialRegistry(tmp_path / "remote-credentials")
    resource = str(uuid4())
    credentials = {}
    for name, surface in (("one", EntrySurface.MCP), ("one", EntrySurface.CLI), ("two", EntrySurface.MCP)):
        credential = RemoteCredential.generate(resource, surface)
        _, binding = config.authenticate_operator_binding("local-" + name, raw)
        registry.issue(credential, binding)
        credentials[(name, surface)] = credential
    with ExitStack() as cleanup:
        def compose(*, name="one", surface=EntrySurface.MCP, catalogue=catalogue,
                    bound=None, generation="test-service-generation"):
            if bound is None:
                credential = credentials[(name, surface)]
                resolver = RemoteAuthorisationResolver(vault_root=root, resource_id=resource,
                    service_generation=generation, catalogue=catalogue, credentials=registry)
                verified = resolver.authenticate(credential.bearer, surface=surface).credential
                owner = ConsentOwner(root)
                cleanup.callback(owner.close)
                bound = resolver.bind_owner(verified, owner=owner)
            composer = RemoteContextComposer(authority=bound)
            cleanup.callback(composer.close)
            return composer, bound
        yield SimpleNamespace(root=root, raw=raw, path=path, registry=registry,
                              credentials=credentials, create=compose, catalogue=catalogue)


def invoke(composer, command, arguments, *, result_session=None):
    context = composer.compose(command_id=command, invocation_id="remote-test-" + str(uuid4()),
                               result_session=result_session)
    return ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(context, command, arguments)


def readme_mutation(hosted):
    from _portable.vault_files import read_vault_file
    opened = read_vault_file(hosted.root, "README.md")
    return {"document": {"resource": "file", "reference": "README.md"},
            "expected_revision": opened.revision, "operation": "append",
            "content": {"source": "inline", "content": "\nremote mutation marker\n"}}


def test_real_remote_read_matches_local_canonical_payload_and_has_no_local_ports(hosted):
    remote, bound = hosted.create()
    local = DirectContextComposer(vault_root=hosted.root, operator_key="local-one")
    try:
        first = invoke(remote, "vault.read-file", {"path": "README.md"})
        second = invoke(local, "vault.read-file", {"path": "README.md"})
        assert isinstance(first.result, Ok) and isinstance(second.result, Ok)
        assert first.result.result == second.result.result
        context = remote.compose(command_id="vault.read-file")
        assert context.selected_brain.brain_id == bound.resource_id
        assert context.workspace_dir is None
        assert context.maintenance is None
        assert context.authorisation.service.identity.kind == "mcp-instance"
    finally:
        local.close()


def test_real_cli_only_command_succeeds_and_mcp_refuses_before_providers_or_results(hosted, monkeypatch):
    cli, _bound = hosted.create(surface=EntrySurface.CLI)
    result = invoke(cli, "maintenance.list", {})
    assert isinstance(result.result, Ok)
    mcp, _bound = hosted.create()
    from _command_interface import direct
    def prohibited(*_args, **_kwargs):
        pytest.fail("MCP-excluded command reached capability composition")
    monkeypatch.setattr(direct._TrustedContextComposer, "_capability_refresher_for", prohibited)
    with pytest.raises(RemoteAuthorityError) as caught:
        mcp.compose(command_id="maintenance.list")
    assert caught.value.reason == "unsupported_remote"


@pytest.mark.parametrize("target", ["maintenance.list", "workspace.register", "workspace.configure-bootstrap"])
def test_actual_mcp_prepare_refuses_target_before_target_resolver(hosted, monkeypatch, target):
    composer, _bound = hosted.create()
    from _application.resolver import RequestResolver
    original = RequestResolver.resolve
    def resolve(self, command_id, payload):
        if command_id == target:
            pytest.fail("Unsupported remote preparation entered target resolution")
        return original(self, command_id, payload)
    monkeypatch.setattr(RequestResolver, "resolve", resolve)
    result = invoke(composer, "access.prepare", {"preparation": {
        "kind": "operation", "command_id": target, "arguments": {}}})
    assert not isinstance(result.result, Ok)
    assert result.structured_content["status"] == "error"


@pytest.mark.parametrize("change", ["credential", "grant"])
def test_revocation_after_composition_refuses_before_mutation(hosted, change):
    composer, _bound = hosted.create()
    arguments = readme_mutation(hosted)
    context = composer.compose(command_id="document.write-body")
    before = (hosted.root / "README.md").read_bytes()
    if change == "credential":
        hosted.registry.revoke(hosted.credentials[("one", EntrySurface.MCP)].credential_id)
    else:
        raw = deepcopy(hosted.raw)
        raw["vault"]["operators"][0]["profile"] = "remote-none"
        hosted.path.write_text(dump_mapping_text(raw))
    projection = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "document.write-body", arguments)
    assert not isinstance(projection.result, Ok)
    assert (hosted.root / "README.md").read_bytes() == before


def test_revocation_at_canonical_effect_admission_keeps_file_unchanged(hosted, monkeypatch):
    composer, _bound = hosted.create()
    arguments = readme_mutation(hosted)
    before = (hosted.root / "README.md").read_bytes()
    from _application import _document_mutation as mutation
    original = mutation.admit_owner
    entered = []
    def revoke_then_admit(*args, **kwargs):
        entered.append(True)
        hosted.registry.revoke(hosted.credentials[("one", EntrySurface.MCP)].credential_id)
        return original(*args, **kwargs)
    monkeypatch.setattr(mutation, "admit_owner", revoke_then_admit)
    projection = invoke(composer, "document.write-body", arguments)
    assert entered == [True]
    assert not isinstance(projection.result, Ok)
    assert (hosted.root / "README.md").read_bytes() == before


def test_real_remote_mutation_commits_and_records_canonical_owned_outcome(hosted):
    composer, _bound = hosted.create()
    context = composer.compose(command_id="document.write-body", invocation_id="remote-success-" + str(uuid4()))
    projection = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "document.write-body", readme_mutation(hosted))
    assert isinstance(projection.result, Ok)
    assert (hosted.root / "README.md").read_text().endswith("remote mutation marker\n")
    lookup = context.authorisation.receipts.read(OutcomeReference(context.invocation_id))
    assert lookup.outcome.receipt.state is ReceiptState.COMMITTED


def test_revocation_after_committed_mutation_preserves_receipt_and_withholds_output(hosted):
    original = next(entry for entry in hosted.catalogue.entries if entry.command_id == "document.write-body")
    def write_then_revoke(context, request):
        result = original.executor(context, request)
        assert isinstance(result, Ok)
        hosted.registry.revoke(hosted.credentials[("one", EntrySurface.MCP)].credential_id)
        return result
    altered = replace(hosted.catalogue, entries=tuple(replace(entry, executor=write_then_revoke)
        if entry.command_id == original.command_id else entry for entry in hosted.catalogue.entries))
    composer, _bound = hosted.create(catalogue=altered)
    context = composer.compose(command_id="document.write-body", invocation_id="remote-after-effect-" + str(uuid4()))
    projection = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "document.write-body", readme_mutation(hosted))
    assert (hosted.root / "README.md").read_text().endswith("remote mutation marker\n")
    lookup = context.authorisation.receipts.read(OutcomeReference(context.invocation_id))
    assert lookup.outcome.receipt.state is ReceiptState.COMMITTED
    assert projection.structured_content["delivery"]["reason"] == "disclosure_ended"
    assert projection.structured_content["result"] is None


def test_revocation_after_source_execution_withholds_private_output(hosted):
    catalogue = hosted.catalogue
    original = next(entry for entry in catalogue.entries if entry.command_id == "vault.read-file")
    executed = []
    def read_then_revoke(context, request):
        result = original.executor(context, request)
        assert isinstance(result, Ok)
        executed.append(True)
        hosted.registry.revoke(hosted.credentials[("one", EntrySurface.MCP)].credential_id)
        return result
    altered = replace(catalogue, entries=tuple(replace(entry, executor=read_then_revoke)
        if entry.command_id == original.command_id else entry for entry in catalogue.entries))
    composer, _bound = hosted.create(catalogue=altered)
    projection = invoke(composer, "vault.read-file", {"path": "README.md"})
    assert executed == [True]
    assert projection.structured_content["delivery"]["reason"] == "disclosure_ended"
    assert projection.structured_content["result"] is None


def test_replacement_composer_reuses_owner_consent_new_owner_starts_fresh(hosted):
    first, bound = hosted.create()
    context = first.compose(command_id="access.status")
    service = context.authorisation.service
    command = "artefact.delete"
    assert service.state(command) == "authorisation_required"
    decision = service.request(request_id="grant-" + str(uuid4()), scope=ConsentScope.COMMAND,
        command_id=command, review=service.command_review(command))
    assert decision.changed
    first.close()
    replacement, same_bound = hosted.create(bound=bound)
    assert same_bound is bound
    assert replacement.compose(command_id="access.status").authorisation.service.state(command) == "authorised"
    fresh, _other_bound = hosted.create(generation="new-service-generation")
    assert fresh.compose(command_id="access.status").authorisation.service.state(command) == "authorisation_required"


def test_bound_owner_cannot_be_rebound_or_used_after_close(hosted):
    composer, bound = hosted.create()
    with pytest.raises(ValueError):
        bound._resolver.bind_owner(bound.current().credential, owner=bound.owner)
    bound.owner.close()
    with pytest.raises(StoreClosedError):
        composer.compose(command_id="vault.read-file")


def test_result_holder_does_not_transfer_between_principals(hosted):
    first, _bound = hosted.create()
    projection = invoke(first, "vault.read-file", {"path": "README.md"})
    credential = projection.result_session_credential
    assert credential
    second, _bound = hosted.create(name="two")
    with pytest.raises(InvalidResultSession):
        second.compose(command_id="result.read", result_session=credential)


def test_failed_composer_construction_closes_only_new_channel(hosted, monkeypatch):
    original, bound = hosted.create()
    original.close()
    opened = []
    connect = bound.owner.connect
    def track_connection():
        connection = connect()
        opened.append(connection)
        return connection
    from _command_interface import direct
    def fail_store(*_args, **_kwargs):
        raise RuntimeError("fixture construction failure")
    with monkeypatch.context() as patch:
        patch.setattr(bound.owner, "connect", track_connection)
        patch.setattr(direct, "FileDerivedSnapshotStore", fail_store)
        with pytest.raises(RuntimeError, match="fixture construction failure"):
            RemoteContextComposer(authority=bound)
    assert len(opened) == 1
    from _bootstrap.consent_owner import OwnerConnectionError
    with pytest.raises(OwnerConnectionError):
        opened[0].snapshot(())
    replacement, _same = hosted.create(bound=bound)
    assert isinstance(invoke(replacement, "vault.read-file", {"path": "README.md"}).result, Ok)


@pytest.mark.parametrize("entry", ["identity", "admission"])
def test_old_authority_cannot_overwrite_new_composer_identity(hosted, monkeypatch, entry):
    composer, bound = hosted.create()
    role = threading.local()
    old_ready, release_old = threading.Event(), threading.Event()
    new_lock_examined = threading.Event()
    new_entered = []

    class ObservedLock:
        def __init__(self):
            self.lock = threading.RLock()
        def __enter__(self):
            if getattr(role, "value", None) == "new" and not new_lock_examined.is_set():
                acquired = self.lock.acquire(blocking=False)
                new_entered.append(acquired)
                new_lock_examined.set()
                if not acquired:
                    self.lock.acquire()
            else:
                self.lock.acquire()
            return self
        def __exit__(self, *_args):
            self.lock.release()

    current = bound.current
    def pause_old_snapshot():
        authority = current()
        if getattr(role, "value", None) == "old":
            old_ready.set()
            if not release_old.wait(5):
                raise RuntimeError("fixture old authority was not released")
        return authority
    monkeypatch.setattr(composer, "_lock", ObservedLock())
    monkeypatch.setattr(bound, "current", pause_old_snapshot)
    def resolve(name):
        role.value = name
        return composer.identity() if entry == "identity" else composer._admit_identity("vault.read-file")
    with ThreadPoolExecutor(max_workers=2) as workers:
        old = workers.submit(resolve, "old")
        try:
            assert old_ready.wait(3)
            raw = deepcopy(hosted.raw)
            raw["vault"]["profiles"]["remote-narrow"] = {"allow": ["vault.read-file"]}
            raw["vault"]["operators"][0]["profile"] = "remote-narrow"
            hosted.path.write_text(dump_mapping_text(raw))
            new = workers.submit(resolve, "new")
            assert new_lock_examined.wait(3)
            # In the broken ordering, force newer publication before the older
            # snapshot returns. Correct ordering blocks the new call at the lock.
            if new_entered == [True]:
                new.result(timeout=3)
        finally:
            release_old.set()
        old_identity, new_identity = old.result(timeout=3), new.result(timeout=3)
    assert old_identity.allowed_tools
    assert new_identity.allowed_tools == {"vault.read-file"}
    assert composer._identity is new_identity
