"""Fixtures shared by the application command suites."""

import pytest


@pytest.fixture
def scoped(command_vault_clone, tmp_path):
    """A Brain with workspaces alpha and beta, and a folder registered and bound to alpha with local defaults."""
    import vault_registry
    import workspace_registry
    from _application.artefact.create import ArtefactCreateRequest
    from _application.workspace.create import WorkspaceCreateRequest
    from _application.workspace.update_policy import WorkspaceUpdatePolicyRequest
    from _application.workspace_context import WorkspaceSelector
    from _bootstrap.workspace_binding import save_workspace_manifest_data
    from command_application import application_for

    root = command_vault_clone.vault_root
    app = application_for(root)
    for key in ("alpha", "beta"):
        result = app.invoke(WorkspaceCreateRequest(key))
        assert result.status == "ok", result
    parents = {}
    for key in ("shared", "local"):
        result = app.invoke(ArtefactCreateRequest("living/project", key.title(), key=key,
            workspace_context=WorkspaceSelector("workspace/alpha")))
        assert result.status == "ok", result
        parents[key] = result.result.path
    policy = app.invoke(WorkspaceUpdatePolicyRequest("workspace/alpha", "project/shared",
        default_tags=("shared", "both")))
    assert policy.status == "ok", policy
    assert app.invoke(WorkspaceUpdatePolicyRequest("workspace/beta", "workspace/beta",
        default_tags=("beta",))).status == "ok"
    workspace = tmp_path / "repo"
    workspace.mkdir()
    vault_registry.register(root, "brain")
    save_workspace_manifest_data(workspace, {"schema_version": 1, "brain": "brain", "slug": "alpha", "defaults": {"parent": "project/local", "tags": ["local", "both"]}})
    workspace_registry.register_workspace(root, "alpha", workspace)
    return root, workspace, application_for(root, workspace_dir=workspace), parents


