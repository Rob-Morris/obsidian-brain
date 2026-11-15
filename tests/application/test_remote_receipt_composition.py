"""Canonical receipt-only composition preserves current authority and bounded output."""

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

import config
from brain_connection import EntrySurface, RemoteCredential
from _application.adapter import ApplicationAdapter
from _application.consent import ConsentScope
from _application.consent import ConsentError
from _application.receipts import (
    AdmissionIntent, CommittedEffect, ExecutionState, InvocationOutcome,
    OutcomeReceipt, OutcomeReference, ReceiptLookupState, ReceiptOwnership,
    ReceiptOwnershipError, ReceiptState,
)
from _application.registry import current_application_catalogue, current_request_resolver
from _application.results import Ok
from _bootstrap import private_files
from _bootstrap.consent_owner import ConsentOwner
from _command_interface import direct, result_store
from _command_interface.direct import DirectContextComposer, InvalidResultSession
from _command_interface.receipts import OwnedReceiptStore
from _command_interface.remote import RemoteContextComposer
from _command_interface.remote_authorisation import RemoteAuthorisationResolver, RemoteAuthorityError
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.result_store import FileResultStore
from _common import hash_key
from _common._yaml import dump_mapping_text


@pytest.fixture
def hosted(command_vault_clone, tmp_path):
    root = command_vault_clone.vault_root
    (root / "README.md").write_text("# Receipt-control fixture\n")
    catalogue = current_application_catalogue()
    raw = {"vault": {"profiles": {"remote-full": {"allow": [entry.command_id for entry in catalogue.entries]}},
                     "operators": [{"id": name, "profile": "remote-full",
                                    "auth": {"type": "key", "hash": hash_key("local-" + name)}}
                                   for name in ("one", "two")]}}
    path = root / ".brain/config.yaml"
    path.write_text(dump_mapping_text(raw))
    directory = tmp_path.resolve() / "credentials"
    private_files.create_dir(directory)
    registry = CredentialRegistry(directory)
    resource, generation = str(uuid4()), str(uuid4())
    credentials = {}
    for name, surface in (("one", EntrySurface.MCP), ("one", EntrySurface.CLI), ("two", EntrySurface.MCP)):
        credential = RemoteCredential.generate(resource, surface)
        _, binding = config.authenticate_operator_binding("local-" + name, raw)
        registry.issue(credential, binding)
        credentials[(name, surface)] = credential
    clock = SimpleNamespace(now=lambda: datetime.now(timezone.utc))
    with ExitStack() as cleanup:
        def create(*, name="one", surface=EntrySurface.MCP):
            credential = credentials[(name, surface)]
            resolver = RemoteAuthorisationResolver(vault_root=root, resource_id=resource,
                service_generation=generation, catalogue=catalogue, credentials=registry)
            verified = resolver.authenticate(credential.bearer, surface=surface).credential
            owner = ConsentOwner(root)
            cleanup.callback(owner.close)
            authority = resolver.bind_owner(verified, owner=owner)
            composer = RemoteContextComposer(authority=authority, clock=clock)
            cleanup.callback(composer.close)
            return composer, authority
        yield SimpleNamespace(root=root, raw=raw, path=path, resource=resource,
                              create=create, catalogue=catalogue, clock=clock)


def saved_receipt(hosted, composer, *, large=False):
    principal = composer.identity().principal
    ownership = ReceiptOwnership(hosted.resource, principal, "mcp-instance", "old-owner-" + uuid4().hex)
    store = OwnedReceiptStore(hosted.root, hosted.clock, ownership)
    reference = OutcomeReference("business-" + uuid4().hex)
    now = hosted.clock.now()
    store.begin(AdmissionIntent(reference, "document.write-body", 1, now, "initial",
                               "fixture-permission-generation", "host-request"))
    subjects = tuple("Private/effect-" + str(index) + ("x" * 180 if large else "")
                     for index in range(80 if large else 1))
    receipt = OutcomeReceipt(reference, "document.write-body", 1, ReceiptState.COMMITTED,
                             now + timedelta(microseconds=1),
                             tuple(CommittedEffect("document", subject) for subject in subjects))
    store.finalise(InvocationOutcome(receipt, ExecutionState.SUCCEEDED))
    return SimpleNamespace(store=store, reference=reference, subjects=subjects, ownership=ownership)


def lookup(composer, saved, *, holder=None):
    # The lookup gets its OWN fresh ID. The target is only business request data.
    context = composer.compose_receipt_read(result_session=holder)
    assert context.invocation_id != saved.reference.invocation_id
    context = replace(context, receipt_reader=saved.store)
    service = context.authorisation.service
    opening = service.result_delivery_stamp("invocation.read") if holder is None else None
    projection = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "invocation.read", {"invocation_id": saved.reference.invocation_id})
    if holder is None:
        # The context primitive does not perform final disclosure. This is the
        # canonical guard required of its eventual host STATUS workflow.
        service.check_result_delivery("invocation.read", opening)
    return context, projection


def result_read(composer, holder, result_id, **selection):
    context = composer.compose(command_id="result.read", result_session=holder)
    return ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "result.read", {"result_id": result_id, **selection})


@pytest.mark.parametrize("surface", [EntrySurface.MCP, EntrySurface.CLI])
def test_holderless_receipt_context_allocates_no_results_and_runs_no_provider_probe(hosted, monkeypatch, surface):
    composer, authority = hosted.create(surface=surface)
    saved = saved_receipt(hosted, composer)
    def forbidden(*_args, **_kwargs):
        pytest.fail("holderless receipt control reached result storage or provider execution")
    with monkeypatch.context() as patch:
        patch.setattr(result_store, "FileResultStore", forbidden)
        patch.setattr(direct._Probe, "probe", forbidden)
        context, projection = lookup(composer, saved)
        wire = projection.structured_content
    assert context.result_delivery is None
    assert context.workspace_dir is None and context.maintenance is None
    assert context.authorisation.service.identity.context_id == authority.context_id
    assert isinstance(projection.result, Ok)
    assert projection.result.result.state is ReceiptLookupState.FOUND
    assert wire["result"]["state"] == "found"
    assert wire["result"]["outcome"]["execution"] == "succeeded"
    assert wire["result"]["outcome"]["receipt"]["state"] == "committed"


def test_new_public_seam_is_fixed_to_receipt_read_and_ordinary_composition_keeps_results(hosted, monkeypatch):
    composer, _authority = hosted.create()
    with pytest.raises(TypeError):
        composer.compose_receipt_read(command_id="document.write-body")
    with pytest.raises(TypeError):
        composer.compose_receipt_read(operation_id="foreign-prepared-operation")
    def output_path(*_args, **_kwargs):
        raise AssertionError("ordinary composition still selects output storage")
    monkeypatch.setattr(result_store, "FileResultStore", output_path)
    with pytest.raises(AssertionError, match="ordinary composition"):
        composer.compose(command_id="invocation.read")
    local = DirectContextComposer(vault_root=hosted.root, operator_key="local-one")
    try:
        with pytest.raises(AssertionError, match="ordinary composition"):
            local.compose(command_id="invocation.read")
    finally:
        local.close()


def test_large_holderless_receipt_is_canonical_output_unavailable_not_origin_success(hosted, monkeypatch):
    composer, _authority = hosted.create()
    saved = saved_receipt(hosted, composer, large=True)
    def forbidden(*_args, **_kwargs):
        pytest.fail("oversized holderless projection attempted result storage")
    with monkeypatch.context() as patch:
        patch.setattr(result_store, "FileResultStore", forbidden)
        context, projection = lookup(composer, saved)
        wire = projection.structured_content
    assert context.result_delivery is None
    # The real canonical owner found the final receipt. Wire status refers only
    # to that lookup; its unavailable payload provides NO originating outcome.
    assert projection.result.result.state is ReceiptLookupState.FOUND
    assert projection.result.result.outcome.execution is ExecutionState.SUCCEEDED
    assert wire["command"] == "invocation.read" and wire["status"] == "ok"
    assert wire["result"] is None
    assert wire["delivery"]["status"] == "unavailable"
    assert not any(subject in json.dumps(wire) for subject in saved.subjects)


def detail_references(value):
    if isinstance(value, dict):
        if isinstance(value.get("detail_reference"), str):
            yield value["detail_reference"]
        for child in value.values():
            yield from detail_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from detail_references(child)


def test_repeat_read_with_explicit_holder_recovers_all_large_receipt_details_without_replay(hosted, monkeypatch):
    composer, _authority = hosted.create()
    saved = saved_receipt(hosted, composer, large=True)
    _, missing = lookup(composer, saved)
    assert missing.structured_content["delivery"]["status"] == "unavailable"
    store = FileResultStore(hosted.root, hosted.resource, composer.identity().principal)
    holder = store.issue()  # Existing holder proof is supplied to the retry.
    context, retained = lookup(composer, saved, holder=holder)
    first = retained.structured_content
    assert context.result_delivery is not None
    assert retained.result_session_credential is None  # No replacement was issued.
    result_id = first["delivery"]["result_id"]
    assert first["delivery"]["availability"] == "available"
    assert isinstance(retained.result, Ok) and retained.result.result.state is ReceiptLookupState.FOUND
    before = (hosted.root / "README.md").read_bytes()
    def no_receipt_replay(*_args, **_kwargs):
        pytest.fail("retained navigation re-executed its receipt source")
    monkeypatch.setattr(saved.store, "read", no_receipt_replay)
    frames = [first]
    queue = [{"detail": reference} for reference in detail_references(first.get("result"))]
    if first["delivery"].get("continuation"):
        queue.append({"continuation": first["delivery"]["continuation"]})
    visited = set()
    while queue:
        selection = queue.pop(0)
        key = tuple(selection.items())
        if key in visited:
            continue
        visited.add(key)
        assert len(visited) < 256, "fixture navigation must make bounded progress"
        page = result_read(composer, holder, result_id, **selection).structured_content
        assert page["delivery"]["availability"] == "available"
        frames.append(page)
        queue.extend({"detail": reference} for reference in detail_references(page.get("result")))
        if page["delivery"].get("continuation"):
            queue.append({"continuation": page["delivery"]["continuation"]})
    recovered = "\n".join(json.dumps(frame) for frame in frames)
    assert len(frames) > 2
    assert all(subject in recovered for subject in saved.subjects)
    assert (hosted.root / "README.md").read_bytes() == before
    assert context.invocation_id != saved.reference.invocation_id
    owner_id = store.authenticate(holder)
    assert store.result_id_for_invocation(owner_id, context.invocation_id) == result_id


@pytest.mark.parametrize("case", ["new", "invalid", "foreign"])
def test_supplied_bad_holder_hard_refuses_without_replacement(hosted, monkeypatch, case):
    composer, _authority = hosted.create()
    if case == "foreign":
        other, _other = hosted.create(name="two")
        holder = FileResultStore(hosted.root, hosted.resource, other.identity().principal).issue()
    else:
        holder = "new" if case == "new" else "not-a-valid-holder"
    def no_issue(*_args, **_kwargs):
        pytest.fail("bad holder silently issued a replacement")
    monkeypatch.setattr(FileResultStore, "issue", no_issue)
    with pytest.raises(InvalidResultSession):
        composer.compose_receipt_read(result_session=holder)


def test_reader_only_rebinding_preserves_consent_and_current_effect_writer(hosted):
    composer, authority = hosted.create()
    initial = composer.compose_receipt_read()
    service = initial.authorisation.service
    exceptional = "artefact.delete"
    assert service.state(exceptional) == "authorisation_required"
    service.request(request_id="grant-" + uuid4().hex, scope=ConsentScope.COMMAND,
                    command_id=exceptional, review=service.command_review(exceptional))
    saved = saved_receipt(hosted, composer)
    context, lookup_result = lookup(composer, saved)
    assert isinstance(lookup_result.result, Ok)
    assert context.authorisation.service.state(exceptional) == "authorised"
    assert context.authorisation.service.identity.context_id == authority.context_id
    assert context.authorisation.receipts.ownership.context_id == authority.context_id
    assert context.receipt_reader.ownership == saved.ownership
    assert context.receipt_reader is not context.authorisation.receipts
    from _portable.vault_files import read_vault_file
    source = read_vault_file(hosted.root, "README.md")
    effect = composer.compose(command_id="document.write-body", invocation_id="effect-" + uuid4().hex)
    result = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(effect, "document.write-body", {
        "document": {"resource": "file", "reference": "README.md"},
        "expected_revision": source.revision, "operation": "append",
        "content": {"source": "inline", "content": "ordinary current-owner effect\n"},
    })
    assert isinstance(result.result, Ok)
    assert effect.authorisation.receipts.read(OutcomeReference(effect.invocation_id)).outcome.receipt.state is ReceiptState.COMMITTED
    with pytest.raises(ReceiptOwnershipError):
        saved.store.read(OutcomeReference(effect.invocation_id))


def test_permission_loss_after_composition_refuses_before_receipt_read(hosted, monkeypatch):
    composer, _authority = hosted.create()
    saved = saved_receipt(hosted, composer, large=True)
    context = replace(composer.compose_receipt_read(), receipt_reader=saved.store)
    denied = deepcopy(hosted.raw)
    denied["vault"]["profiles"]["remote-full"]["allow"].remove("invocation.read")
    hosted.path.write_text(dump_mapping_text(denied))
    def forbidden(*_args, **_kwargs):
        pytest.fail("revoked permission reached private receipt content")
    monkeypatch.setattr(saved.store, "read", forbidden)
    projection = ApplicationAdapter(composer.catalogue, current_request_resolver()).invoke(
        context, "invocation.read", {"invocation_id": saved.reference.invocation_id})
    assert not isinstance(projection.result, Ok)
    assert not any(subject in projection.json_text for subject in saved.subjects)


@pytest.mark.parametrize("restore", [False, True], ids=["permission-lost", "policy-restored"])
def test_canonical_host_guard_rejects_policy_change_during_receipt_read(hosted, monkeypatch, restore):
    composer, _authority = hosted.create()
    saved = saved_receipt(hosted, composer)
    denied = deepcopy(hosted.raw)
    denied["vault"]["profiles"]["remote-full"]["allow"].remove("invocation.read")
    native_read = saved.store.read
    read_completed = []

    def change_after_read(reference):
        value = native_read(reference)
        read_completed.append(reference)
        hosted.path.write_text(dump_mapping_text(denied))
        if restore:
            hosted.path.write_text(dump_mapping_text(hosted.raw))
        return value

    monkeypatch.setattr(saved.store, "read", change_after_read)
    with pytest.raises(ConsentError):
        lookup(composer, saved)
    assert read_completed == [saved.reference]


def test_receipt_seam_retains_positive_identity_revocation_latch(hosted):
    composer, _authority = hosted.create()
    composer.compose_receipt_read()
    removed = deepcopy(hosted.raw)
    removed["vault"]["operators"] = removed["vault"]["operators"][1:]
    hosted.path.write_text(dump_mapping_text(removed))
    with pytest.raises(RemoteAuthorityError) as caught:
        composer.compose_receipt_read()
    assert caught.value.reason == "authentication"
    hosted.path.write_text(dump_mapping_text(hosted.raw))
    with pytest.raises(RemoteAuthorityError) as caught:
        composer.compose_receipt_read()
    assert caught.value.reason == "context_changed"
