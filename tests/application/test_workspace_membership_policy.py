"""Workspace identity and policy behavior across the two setup boundaries."""

from dataclasses import replace
import json

import pytest
import vault_registry
from _bootstrap.workspace_binding import read_workspace_manifest, save_workspace_manifest_data
from _common._workspace import (membership, resolve_workspace_binding, validate_ownership,
                               workspace_policy, workspace_reference)
from _application.workspace.register import WorkspaceRegisterRequest, execute as setup, prepare_register
from _application.workspace.create import WorkspaceCreateRequest
from _application.workspace.update_policy import WorkspaceUpdatePolicyRequest
from _application.workspace.update_metadata import WorkspaceUpdateMetadataRequest
from command_application import application_for
from compile_router import _hash_index_payload
from test_workspace_skill_preparation import MatchingAdmission


from brain_test_support import caller_application as application


def router():
    return {"artefacts": [{"frontmatter_type": "living/workspace", "frontmatter": {"terminal_statuses": ["completed"]}},
                          {"frontmatter_type": "living/project", "frontmatter": {"terminal_statuses": ["completed"]}}],
            "artefact_index": {"workspace/demo": {"type": "living/workspace", "status": "active", "path": "Workspaces/Demo.md"},
                               "project/owner": {"type": "living/project", "status": "active", "workspace": "workspace/demo"}}}


def test_canonical_membership_never_uses_relationship_tags():
    assert workspace_reference("demo", bare=True) == "workspace/demo"
    assert workspace_reference("workspace~demo") == "workspace/demo"
    with pytest.raises(ValueError):
        workspace_reference("project/demo")
    assert membership("project/demo", {"type": "living/project", "tags": ["workspace/demo"]}) is None
    assert membership("workspace/demo", {"type": "living/workspace"}) == "workspace/demo"
    with pytest.raises(ValueError, match="self-scoped"):
        membership("workspace/demo", {"type": "living/workspace", "workspace": "workspace/other"})


@pytest.mark.parametrize("child,parent,valid", [(None, None, True), ("workspace/demo", "workspace/demo", True),
                                               (None, "workspace/demo", False), ("workspace/demo", None, False),
                                               ("workspace/demo", "workspace/other", False)])
def test_ownership_edges_have_one_membership(child, parent, valid):
    entry = {"type": "living/project", "workspace": child, "parent": "project/owner"}
    index = {"project/owner": {"type": "living/project", "workspace": parent}}
    if valid:
        validate_ownership("project/child", entry, index)
    else:
        with pytest.raises(ValueError, match="share one workspace"):
            validate_ownership("project/child", entry, index)


def test_shared_and_local_policy_use_same_parent_rule():
    view = router()
    shared = workspace_policy(view, "workspace/demo", {"default_parent": "project~owner", "default_tags": ["a", "a", "b"]})
    local = workspace_policy(view, "workspace/demo", {"parent": "project/owner", "tags": ["a", "b"]}, local=True)
    assert shared == local
    view["artefact_index"]["project/owner"]["status"] = "completed"
    with pytest.raises(ValueError, match="terminal"):
        workspace_policy(view, "workspace/demo", {"default_parent": "project/owner"})
    with pytest.raises(ValueError, match="list"):
        workspace_policy(view, "workspace/demo", {"default_tags": "bad"})


@pytest.mark.parametrize("parent", ["project/owner", "project/global", "workspace/demo", "project/missing", ""])
def test_workspace_identity_rejects_any_structural_parent(parent):
    from _common._workspace import OwnershipRuleError, require_workspace

    view = router()
    entry = view["artefact_index"]["workspace/demo"]
    entry["parent"] = parent
    for validate in (lambda: validate_ownership("workspace/demo", entry, view["artefact_index"]),
                     lambda: require_workspace(view, "workspace/demo")):
        with pytest.raises(OwnershipRuleError, match="structural parent") as error:
            validate()
        assert error.value.cause == "workspace_parent"


@pytest.mark.parametrize("explicit_membership", [False, True])
def test_workspace_root_keeps_identity_and_independent_content_policy(explicit_membership):
    from _common._workspace import require_workspace

    view = router()
    entry = view["artefact_index"]["workspace/demo"]
    entry.update(parent=None, default_parent="project/owner")
    if explicit_membership:
        entry["workspace"] = "workspace/demo"
    assert require_workspace(view, "workspace/demo") is entry
    assert membership("workspace/demo", entry) == "workspace/demo"
    assert workspace_policy(view, "workspace/demo", entry).parent == "project/owner"
    validate_ownership("project/member", {"type": "living/project", "workspace": "workspace/demo",
                                        "parent": "workspace/demo"}, view["artefact_index"])


@pytest.mark.parametrize("scope", [None, "workspace/other"])
def test_default_parent_rejects_unscoped_and_other_workspace_ownership(scope):
    view = router()
    view["artefact_index"]["project/owner"]["workspace"] = scope
    with pytest.raises(ValueError, match="must belong"):
        workspace_policy(view, "workspace/demo", {"default_parent": "project/owner"})


def test_binding_states_are_exact_and_terminal_identity_survives():
    from _bootstrap.workspace_schema import WorkspaceSchemaError, classify_workspace_manifest
    from _common._workspace import (BindingObservation, BindingState, BrainObservation, BrainRow, HubObservation,
                                    InvalidBindingCause, MetadataObservation, RegistrationObservation,
                                    WorkspaceRegistryState)

    def resolve(view, manifest, row=BrainRow.LIVE_AT_SELECTED):
        try:
            classification, error = classify_workspace_manifest(manifest), None
        except WorkspaceSchemaError as exc:
            classification, error = None, exc
        observed = BindingObservation(
            MetadataObservation(manifest, None, classification, error), False,
            BrainObservation(row, "demo-brain"), HubObservation(file_present=True),
            RegistrationObservation(WorkspaceRegistryState.HEALTHY, (manifest or {}).get("slug"), False, False))
        return resolve_workspace_binding(view, observed)

    view = router()
    assert resolve(view, None)[0] is BindingState.UNCONFIGURED
    assert resolve(view, {"slug": "demo", "defaults": {"tags": ["x"]}})[0] == "unconfigured"
    manifest = {"schema_version": 1, "brain": "demo-brain", "slug": "demo"}
    assert resolve(view, {"links": "not-a-mapping"})[0] == "configured_invalid"
    assert resolve(view, manifest, BrainRow.LIVE_ELSEWHERE).cause is InvalidBindingCause.BRAIN_MISMATCH
    assert resolve(view, {**manifest, "slug": "nope"}).cause is InvalidBindingCause.HUB_MISSING
    assert resolve(view, {**manifest, "defaults": {"parent": "project/nope"}}).cause is InvalidBindingCause.LOCAL_DEFAULTS_INVALID
    assert resolve(view, manifest)[:2] == ("valid", "workspace/demo")
    assert resolve(view, manifest).cause is None
    view["artefact_index"]["workspace/demo"]["status"] = "completed"
    assert resolve(view, manifest)[0] == "terminal_inactive"
    view["artefact_index"]["workspace/demo"]["status"] = "active"
    view["artefact_index"]["workspace/demo"]["default_parent"] = "project/nope"
    assert resolve(view, manifest).cause is InvalidBindingCause.HUB_POLICY_INVALID


@pytest.mark.parametrize("field,value", [("workspace", "workspace/demo"), ("status", "completed"),
                                        ("default_parent", "project/owner"), ("default_tags", ["tag"])])
def test_index_source_fingerprint_tracks_membership_lifecycle_and_policy(field, value):
    fields = {"type": "living/workspace", "key": "demo"}
    assert _hash_index_payload(fields) != _hash_index_payload({**fields, field: value})
    assert _hash_index_payload({**fields, "body": "irrelevant"}) == _hash_index_payload(fields)


def test_setup_attaches_and_keeps_explicit_link(command_vault_clone, tmp_path):
    root = command_vault_clone.vault_root
    workspace = tmp_path / "repo"
    workspace.mkdir()
    vault_registry.register(root, "demo-brain")
    save_workspace_manifest_data(workspace, {"schema_version": 1, "brain": "demo-brain", "slug": "canonical", "defaults": {"tags": ["local"]}})
    app = application(root, workspace)
    created = app.invoke(WorkspaceCreateRequest("canonical"))
    assert created.status == "ok", created
    result = app.invoke(WorkspaceRegisterRequest())
    assert result.status == "ok", result
    assert result.result.registration.reference == "workspace/canonical"
    assert result.result.registration.status == "attached"
    assert result.result.binding.slug == "canonical"
    assert read_workspace_manifest(workspace)["defaults"] == {"tags": ["local"]}
    again = app.invoke(WorkspaceRegisterRequest())
    assert again.status == "ok", again
    assert again.result.registration.status == "attached"
    assert again.committed_effects == ()
    compiled = json.loads((root / ".brain/local/compiled-router.json").read_text())
    assert "workspace/canonical" in compiled["artefact_index"]


def test_setup_one_admission_with_nested_locks_and_known_second_boundary_partial(command_vault_clone, tmp_path, monkeypatch):
    """Lock order is vault, then folder: the folder lock is only ever taken inside the vault lock."""
    from contextlib import contextmanager
    import _common
    from _bootstrap import workspace_binding

    root = command_vault_clone.vault_root
    workspace = tmp_path / "repo"
    workspace.mkdir()
    vault_registry.register(root, "demo-brain")
    app = application(root, workspace)
    assert app.invoke(WorkspaceCreateRequest("repo")).status == "ok"
    context = app._context
    request = WorkspaceRegisterRequest(slug="repo")
    admission = MatchingAdmission(prepare_register(context, request))
    held, nested = [], []
    original_lock = _common.vault_mutation_lock
    @contextmanager
    def distinct_locks(path, *args, **kwargs):
        assert not held or (held == [root] and path == workspace), (held, path)
        nested.append(tuple(held) + (path,))
        held.append(path)
        try:
            with original_lock(path, *args, **kwargs):
                yield
        finally:
            held.pop()
    monkeypatch.setattr(_common, "vault_mutation_lock", distinct_locks)
    from _bootstrap import file_transaction
    original_save = file_transaction.apply_file_changes
    def fail(changes, **kwargs):
        if any(change.path.name == "workspace.yaml" for change in changes):
            raise OSError("local disk refused write")
        return original_save(changes, **kwargs)
    monkeypatch.setattr(file_transaction, "apply_file_changes", fail)
    result = setup(replace(context, admission=admission), request)
    assert result.status == "partial", result
    assert admission.calls == 1
    assert (root, workspace) in nested, "the manifest is written under the folder lock inside the vault lock"
    assert [effect.kind for effect in result.committed_effects] == ["workspace.path-registered"]
    monkeypatch.setattr(file_transaction, "apply_file_changes", original_save)
    retry = application(root, workspace).invoke(request)
    assert retry.status == "ok", retry
    assert retry.result.registration.status == "attached"


def test_policy_update_validates_default_parent_and_local_clear(command_vault_clone, tmp_path):
    root = command_vault_clone.vault_root
    workspace = tmp_path / "repo"
    workspace.mkdir()
    vault_registry.register(root, "demo-brain")
    app = application(root, workspace)
    created = app.invoke(WorkspaceCreateRequest("demo"))
    assert created.status == "ok", created
    save_workspace_manifest_data(workspace, {"schema_version": 1, "brain": "demo-brain", "slug": "demo", "defaults": {"tags": ["local"]}})
    # A hub is a living, self-scoped eligible default parent.
    policy = app.invoke(WorkspaceUpdatePolicyRequest("workspace/demo", "workspace/demo", default_tags=("shared", "shared")))
    assert policy.status == "ok", policy
    assert policy.result.default_tags == ("shared",)
    local = app.invoke(WorkspaceUpdateMetadataRequest(parent="workspace/demo"))
    assert local.status == "ok", local
    assert read_workspace_manifest(workspace)["defaults"] == {"tags": ["local"], "parent": "workspace/demo"}
    cleared = app.invoke(WorkspaceUpdateMetadataRequest(clear_parent=True))
    assert cleared.status == "ok", cleared
    assert read_workspace_manifest(workspace)["defaults"] == {"tags": ["local"]}
    invalid = app.invoke(WorkspaceUpdatePolicyRequest("workspace/demo", "project/missing"))
    assert invalid.status == "error"
    assert invalid.effects == "none"


def test_setup_preparation_is_read_only_without_machine_registration(command_vault_clone, tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    path = vault_registry.registry_path()
    context = application(command_vault_clone.vault_root, workspace)._context
    from pathlib import Path
    before = Path(path).read_bytes() if Path(path).exists() else None
    with pytest.raises(ValueError, match="not registered on this machine"):
        prepare_register(context, WorkspaceRegisterRequest(slug="repo"))
    assert (Path(path).read_bytes() if Path(path).exists() else None) == before


def test_shared_policy_preparation_rejects_live_hub_revision_drift(command_vault_clone):
    from _application.workspace.update_policy import prepare, execute

    root = command_vault_clone.vault_root
    app = application(root)
    created = app.invoke(WorkspaceCreateRequest("demo"))
    assert created.status == "ok", created
    request = WorkspaceUpdatePolicyRequest("workspace/demo", default_tags=("shared",))
    context = app._context
    admission = MatchingAdmission(prepare(context, request))
    path = root / created.result.path
    changed = path.read_text() + "\nConcurrent body edit\n"
    path.write_text(changed)
    result = execute(replace(context, admission=admission), request)
    assert result.status == "error", result
    assert admission.calls == 0
    assert path.read_text() == changed


@pytest.mark.parametrize("terminal", [False, True])
def test_generic_writers_cannot_bypass_workspace_policy(command_vault_clone, terminal):
    from _application.artefact.create import ArtefactCreateRequest
    from _application.artefact.set_status import ArtefactSetStatusRequest
    from _application.document._types import DocumentLocator, DocumentResource
    from _application.document.update_frontmatter import DocumentUpdateFrontmatterRequest
    from _application._mutation_support import FrontmatterField
    from _common import document_revision_at
    from _lifecycle.derived_cache_state import inspect_router_cache, require_fresh_compiled_router

    root = command_vault_clone.vault_root
    app = application(root)
    hub = app.invoke(WorkspaceCreateRequest("demo"))
    other = app.invoke(WorkspaceCreateRequest("other"))
    assert hub.status == other.status == "ok"
    if terminal:
        closed = app.invoke(ArtefactSetStatusRequest("workspace/other", "completed"))
        assert closed.status == "ok", closed
    invalid = app.invoke(WorkspaceUpdatePolicyRequest("workspace/demo", "workspace/other"))
    assert invalid.status == "error"
    assert ("terminal" if terminal else "must belong") in invalid.error.message
    path = root / hub.result.path
    before = path.read_bytes()
    index_before = require_fresh_compiled_router(str(root))["artefact_index"]
    for field, value in (("default_parent", "workspace/other"), ("default_tags", ("bad-bypass",))):
        created = app.invoke(ArtefactCreateRequest("living/workspace", "Bypass", key="bypass",
            frontmatter=(FrontmatterField(field, value),)))
        edited = app.invoke(DocumentUpdateFrontmatterRequest(
            DocumentLocator(DocumentResource.ARTEFACT, "workspace/demo"), document_revision_at(path),
            (FrontmatterField(field, value),)))
        cleared = app.invoke(DocumentUpdateFrontmatterRequest(
            DocumentLocator(DocumentResource.ARTEFACT, "workspace/demo"), document_revision_at(path),
            (FrontmatterField(field, None),)))
        for result in (created, edited, cleared):
            assert result.status == "error", result
            assert result.effects == "none"
            assert "workspace.update-policy" in result.error.message
    assert path.read_bytes() == before
    assert not inspect_router_cache(root, verify_content=True).stale
    assert require_fresh_compiled_router(str(root))["artefact_index"] == index_before
    valid = app.invoke(WorkspaceUpdatePolicyRequest("workspace/demo", "workspace/demo", default_tags=("owned",)))
    assert valid.status == "ok", valid
    indexed = require_fresh_compiled_router(str(root))["artefact_index"]["workspace/demo"]
    assert indexed["default_parent"] == "workspace/demo"
    assert indexed["default_tags"] == ["owned"]


def test_metadata_cannot_relink_and_clear_preserves_binding_registry(command_vault_clone, tmp_path):
    import workspace_registry
    import configure
    from _application.workspace.update_metadata import WorkspaceMetadataLink

    root = command_vault_clone.vault_root
    workspace = tmp_path / "repo"
    workspace.mkdir()
    vault_registry.register(root, "demo-brain")
    app = application(root, workspace)
    assert app.invoke(WorkspaceCreateRequest("repo")).status == "ok"
    assert app.invoke(WorkspaceRegisterRequest(slug="repo")).status == "ok"
    original = read_workspace_manifest(workspace)
    registry = workspace_registry.load_registry(root)
    for name in ("workspace", " workspace "):
        rejected = app.invoke(WorkspaceUpdateMetadataRequest(links=(WorkspaceMetadataLink(name, "other"),)))
        assert rejected.status == "error", rejected
        assert rejected.effects == "none"
        assert read_workspace_manifest(workspace) == original
    direct = configure.configure_workspace_metadata_action(root, workspace_dir=workspace, tags=[],
        links=["workspace=other"], clear_tags=False, clear_links=False)
    assert direct["status"] == "error"
    assert app.invoke(WorkspaceUpdateMetadataRequest(links=(WorkspaceMetadataLink("repository", "repo"),))).status == "ok"
    assert app.invoke(WorkspaceUpdateMetadataRequest(clear_links=True)).status == "ok"
    assert read_workspace_manifest(workspace) == original
    assert workspace_registry.load_registry(root) == registry
    retry = app.invoke(WorkspaceRegisterRequest(slug="repo"))
    assert retry.status == "ok" and retry.committed_effects == ()


@pytest.mark.parametrize("alias", ["brain-b", "missing-alias"])
def test_session_rejects_manifest_bound_to_another_or_missing_brain(command_vault_clone, tmp_path, alias):
    from session import build_session_model, classify_session_folder
    from _lifecycle.derived_cache_state import require_fresh_compiled_router

    root = command_vault_clone.vault_root
    assert application(root).invoke(WorkspaceCreateRequest("same-key")).status == "ok"
    other = tmp_path / "other-brain"
    (other / ".brain-core").mkdir(parents=True)
    (other / ".brain-core/VERSION").write_text("0.1.0\n")
    vault_registry.register(root, "brain-a")
    vault_registry.register(other, "brain-b")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    manifest = {"schema_version": 1, "brain": alias, "slug": "same-key"}
    save_workspace_manifest_data(workspace, manifest)
    view = require_fresh_compiled_router(str(root))
    model = build_session_model(view, str(root), workspace_dir=str(workspace),
                              workspace_verdict=classify_session_folder(str(root), view, str(workspace)))
    assert model["workspace_configuration"]["binding_status"] == "configured_invalid"
    assert "selected Brain" in model["workspace_configuration"]["guidance"]
    assert model.get("workspace_record") is None
    save_workspace_manifest_data(workspace, {**manifest, "brain": "brain-a"})
    import workspace_registry
    workspace_registry.register_workspace(root, "same-key", workspace)
    valid = build_session_model(view, str(root), workspace_dir=str(workspace),
                              workspace_verdict=classify_session_folder(str(root), view, str(workspace)))
    assert valid["workspace_configuration"]["binding_status"] == "valid"
