"""Tests for session.py — canonical bootstrap model and CLI."""

import json
from pathlib import Path
import sys
import types

import pytest

import session


MINIMAL_SESSION_CORE = "# Session Core\n\n## Core Docs\n\n## Standards\n"


@pytest.fixture(autouse=True)
def _managed_runtime_env(monkeypatch):
    monkeypatch.setenv("BRAIN_SKIP_BOOTSTRAP", "1")


def _minimal_router(vault_root):
    core = Path(vault_root) / ".brain-core"
    core.mkdir(parents=True, exist_ok=True)
    route_source = Path(session.__file__).resolve().parents[1] / "command-catalogue.json"
    (core / "command-catalogue.json").write_text(
        route_source.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return {
        "meta": {
            "brain_core_version": "0.25.0",
            "compiled_at": "2026-04-12T20:00:00+10:00",
        },
        "environment": {
            "vault_root": str(vault_root),
            "platform": "darwin",
            "cli_available": False,
        },
        "always_rules": ["Keep artefacts in typed folders."],
        "triggers": [],
        "artefacts": [],
        "memories": [],
        "skills": [],
        "plugins": [],
        "styles": [],
    }


def test_persist_session_markdown_skips_byte_identical_write(tmp_path, monkeypatch):
    output = tmp_path / ".brain/local/session.md"
    output.parent.mkdir(parents=True)
    output.write_text("same session\n", encoding="utf-8")
    writes = []

    monkeypatch.setattr(
        session,
        "render_session_markdown",
        lambda _model: "same session\n",
    )
    monkeypatch.setattr(
        session,
        "safe_write",
        lambda *_args, **_kwargs: writes.append("write"),
    )

    assert session.persist_session_markdown({}, tmp_path) is False
    assert writes == []


@pytest.mark.parametrize("kind", ["record", "parent"])
def test_session_mirror_refuses_redirected_scope_before_read_or_write(tmp_path, monkeypatch, kind):
    import builtins
    from _bootstrap.owned_paths import UnsafeFilesystemLayoutError

    root = tmp_path / "vault"
    root.mkdir()
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    sentinel = ordinary / "session.md"
    sentinel.write_text("Unrelated synthetic content")
    if kind == "record":
        directory = root / ".brain/local"
        directory.mkdir(parents=True)
        (directory / "session.md").symlink_to(sentinel)
    else:
        (root / ".brain").mkdir()
        (root / ".brain/local").symlink_to(ordinary, target_is_directory=True)
    original = builtins.open

    def observed(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path).resolve() == sentinel:
            pytest.fail("mirror refusal opened unrelated content")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", observed)
    monkeypatch.setattr(session, "render_session_markdown", lambda _: "Generated session\n")
    with pytest.raises(UnsafeFilesystemLayoutError):
        session.persist_session_markdown({}, root)
    assert sentinel.read_text() == "Unrelated synthetic content"
    assert set(ordinary.iterdir()) == {sentinel}


class TestBuildSessionModel:
    def test_includes_only_the_bounded_static_command_route(self, tmp_path):
        (tmp_path / ".brain-core").mkdir()
        (tmp_path / ".brain-core" / "session-core.md").write_text(
            MINIMAL_SESSION_CORE
        )

        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            load_config_if_missing=False,
            include_command_catalogue=True,
        )

        route = model["command_catalogue"]
        route_source = Path(session.__file__).resolve().parents[1] / "command-catalogue.json"
        expected_route = json.loads(route_source.read_text(encoding="utf-8"))
        assert route == {
            **expected_route,
            "brain_core_version": "0.25.0",
            "list": "Use command.list (MCP command_list) for filtered, paginated discovery.",
            "describe": (
                "Use command.describe (MCP command_describe) for one complete contract."
            ),
        }
        assert len(json.dumps(route, separators=(",", ":")).encode("utf-8")) <= 512
        assert "commands" not in route
        assert "properties" not in route

    def test_extracts_core_docs_and_strips_reference_sections(self, tmp_path):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(
            "# Session Core\n\n"
            "## Principles\n\n"
            "Keep instruction files lean.\n\n"
            "## Core Docs\n\n"
            "- [Extend the vault](standards/extending/README.md)\n"
            "- malformed bullet without a loadable link\n\n"
            "## Standards\n\n"
            "- [[.brain-core/standards/provenance|Track provenance]]\n\n"
            "Always:\n"
            "- Prefer `brain_list` for exhaustive enumeration.\n"
        )

        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            load_config_if_missing=False,
        )

        assert "## Principles" in model["core_bootstrap"]
        assert "## Core Docs" not in model["core_bootstrap"]
        assert "## Standards" not in model["core_bootstrap"]
        assert "Prefer `brain_list`" not in model["core_bootstrap"]
        assert model["core_docs"] == [
            {
                "section": "Core Docs",
                "docs": [
                    {
                        "title": "Extend the vault",
                        "path": ".brain-core/standards/extending/README.md",
                    }
                ],
            },
            {
                "section": "Standards",
                "docs": [
                    {
                        "title": "Track provenance",
                        "path": ".brain-core/standards/provenance.md",
                    }
                ],
            },
        ]

    def test_includes_workspace_metadata_when_provided(self, tmp_path):
        workspace_dir = tmp_path / "demo-workspace"
        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            workspace_dir=str(workspace_dir),
            workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
            load_config_if_missing=False,
        )

        assert model["workspace"] == {
            "directory": str(workspace_dir),
            "name": "demo-workspace",
            "location": "external",
        }
        assert model["workspace_configuration"] == {
            "surface": "local CLI",
            "binding_status": "unconfigured",
            "canonical_workspace": None,
            "guidance": None,
            "purpose": "Configure a local folder as a Brain workspace.",
            "command": (
                "brain workspace register --brain <registered-local-brain-id> "
                "--workspace <absolute-local-workspace-path> "
                "--request-json '{\"slug\":\"<workspace-key>\"}'"
            ),
            "selection": (
                "Run on the agent's local machine; select the intended registered Brain "
                "with --brain, or use --vault <local-vault-path> instead. For a missing hub, "
                "run the returned workspace.create creation command, then retry. "
                "Registration needs operator permission and exceptional consent in a local "
                "brain session run job when not initially authorised; MCP consent does not transfer."
            ),
            "remote_boundary": (
                "MCP cannot configure the connecting agent's local filesystem."
            ),
            "effect": (
                "Attaches an existing active workspace, then writes "
                ".brain/local/workspace.yaml; reports each boundary separately."
            ),
        }

    def test_surfaces_workspace_configuration_without_workspace_context(self, tmp_path):
        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            load_config_if_missing=False,
        )

        assert model["workspace_configuration"]["binding_status"] == (
            "unconfigured"
        )
        assert model["workspace_configuration"]["surface"] == "local CLI"
        assert model["workspace_configuration"]["command"] == (
            "brain workspace register --brain <registered-local-brain-id> "
            "--workspace <absolute-local-workspace-path> "
            "--request-json '{\"slug\":\"<workspace-key>\"}'"
        )

    def test_workspace_configuration_does_not_embed_server_paths(self, tmp_path):
        vault_root = tmp_path / "Brain Vault"
        workspace_dir = tmp_path / "Agent Skills"

        model = session.build_session_model(
            _minimal_router(vault_root),
            str(vault_root),
            workspace_dir=str(workspace_dir),
            workspace_verdict=session.classify_session_folder(str(vault_root), _minimal_router(vault_root), str(workspace_dir)),
            load_config_if_missing=False,
        )

        assert model["workspace_configuration"]["command"] == (
            "brain workspace register --brain <registered-local-brain-id> "
            "--workspace <absolute-local-workspace-path> "
            "--request-json '{\"slug\":\"<workspace-key>\"}'"
        )
        assert str(vault_root) not in model["workspace_configuration"]["command"]
        assert str(workspace_dir) not in model["workspace_configuration"]["command"]

    def test_includes_workspace_defaults_and_record_from_manifest(self, tmp_path):
        workspace_dir = tmp_path / "demo-workspace"
        (workspace_dir / ".brain" / "local").mkdir(parents=True)
        (workspace_dir / ".brain" / "local" / "workspace.yaml").write_text(
            "slug: demo-workspace\n"
            "links:\n"
            "  workspace: brain-demo\n"
            "defaults:\n"
            "  tags:\n"
            "    - workspace/brain-demo\n"
            "    - project/brain\n"
        )

        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            workspace_dir=str(workspace_dir),
            workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
            load_config_if_missing=False,
        )

        assert "workspace_record" not in model
        assert model["workspace_configuration"]["binding_status"] == "configured_invalid"
        assert model["workspace_configuration"]["canonical_workspace"] is None
        assert model["workspace_defaults"] == {
            "tags": ["workspace/brain-demo", "project/brain"],
        }

    def test_falls_back_to_legacy_workspace_manifest(self, tmp_path):
        workspace_dir = tmp_path / "demo-workspace"
        (workspace_dir / ".brain").mkdir(parents=True)
        (workspace_dir / ".brain" / "workspace.yaml").write_text(
            "slug: demo-workspace\n"
            "defaults:\n"
            "  tags:\n"
            "    - workspace/legacy\n"
        )

        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            workspace_dir=str(workspace_dir),
            workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
            load_config_if_missing=False,
        )

        assert model["workspace_defaults"] == {
            "tags": ["workspace/legacy"],
        }

    def test_invalid_workspace_manifest_is_reported_with_its_details(self, tmp_path):
        workspace_dir = tmp_path / "demo-workspace"
        (workspace_dir / ".brain" / "local").mkdir(parents=True)
        manifest = workspace_dir / ".brain" / "local" / "workspace.yaml"
        manifest.write_text("defaults: [broken\n")

        model = session.build_session_model(
            _minimal_router(tmp_path),
            str(tmp_path),
            workspace_dir=str(workspace_dir),
            workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
            load_config_if_missing=False,
        )

        configuration = model["workspace_configuration"]
        assert configuration["binding_status"] == "configured_invalid"
        assert configuration["details"]["reason"] == "malformed_manifest"
        assert configuration["details"]["next_commands"] == []
        assert str(manifest) in configuration["details"]["manual_fix"]

    def test_registry_cannot_fabricate_an_unresolved_workspace_record(self, tmp_path, monkeypatch, capsys):
        from _bootstrap.workspace_binding import read_workspace_metadata

        fake_registry = types.SimpleNamespace(
            list_workspaces=lambda _vault: (_ for _ in ()).throw(ValueError("registry is broken"))
        )
        monkeypatch.setitem(sys.modules, "workspace_registry", fake_registry)
        folder = tmp_path / "demo-workspace"
        manifest = folder / ".brain/local/workspace.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("links:\n  workspace: brain-demo\n")

        resolution = session.classify_session_folder(str(tmp_path), {}, folder)
        record = session._resolve_workspace_record(
            {"directory": str(folder), "location": "external"}, {}, resolution)

        assert record is None
        assert capsys.readouterr().err == ""


class TestSessionCli:
    def test_main_writes_session_markdown_and_prints_json(self, tmp_path, monkeypatch, capsys):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(
            "# Session Core\n\n"
            "## Principles\n\n"
            "Keep instruction files lean.\n\n"
            "## Core Docs\n\n"
            "- [Extend the vault](standards/extending/README.md)\n\n"
            "## Standards\n"
        )

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(tmp_path), "--json"],
        )

        assert session.main() == 0

        stdout = capsys.readouterr().out
        payload = json.loads(stdout)
        assert payload["core_docs"][0]["docs"][0]["path"] == ".brain-core/standards/extending/README.md"

        session_path = tmp_path / ".brain" / "local" / "session.md"
        assert session_path.exists()
        content = session_path.read_text()
        assert "# Brain Session" in content
        assert "[Extend the vault](../../.brain-core/standards/extending/README.md)" in content

    def test_main_includes_workspace_metadata_when_provided(self, tmp_path, monkeypatch, capsys):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        workspace_dir = tmp_path / "demo-workspace"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "session.py",
                "--vault", str(tmp_path),
                "--workspace-dir", str(workspace_dir),
                "--json",
            ],
        )

        assert session.main() == 0

        payload = json.loads(capsys.readouterr().out)
        assert payload["workspace"] == {
            "directory": str(workspace_dir),
            "name": "demo-workspace",
            "location": "external",
        }

        content = (tmp_path / ".brain" / "local" / "session.md").read_text()
        assert "## Workspace" in content
        assert "`name`: `demo-workspace`" in content
        assert f"`directory`: `{workspace_dir}`" in content
        assert "`location`: `external`" in content
        assert "## Workspace Configuration" in content
        assert "`surface`: `local CLI`" in content
        assert (
            "brain workspace register --brain <registered-local-brain-id> "
            "--workspace <absolute-local-workspace-path> "
            "--request-json '{\"slug\":\"<workspace-key>\"}'"
        ) in content

    def test_main_includes_workspace_defaults_when_manifest_present(
        self, tmp_path, monkeypatch, capsys
    ):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        workspace_dir = tmp_path / "demo-workspace"
        (workspace_dir / ".brain" / "local").mkdir(parents=True)
        (workspace_dir / ".brain" / "local" / "workspace.yaml").write_text(
            "slug: demo-workspace\n"
            "defaults:\n"
            "  tags:\n"
            "    - workspace/demo-workspace\n"
            "    - project/brain\n"
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "session.py",
                "--vault", str(tmp_path),
                "--workspace-dir", str(workspace_dir),
                "--json",
            ],
        )

        assert session.main() == 0

        payload = json.loads(capsys.readouterr().out)
        assert payload["workspace_defaults"] == {
            "tags": ["workspace/demo-workspace", "project/brain"],
        }

        content = (tmp_path / ".brain" / "local" / "session.md").read_text()
        assert "## Workspace Defaults" in content
        assert '`tags`: `["workspace/demo-workspace", "project/brain"]`' in content

    def test_main_emits_degraded_json_when_compiled_router_is_missing(self, tmp_path, monkeypatch, capsys):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(tmp_path), "--json"],
        )

        assert session.main() == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "degraded"
        assert "compiled router not found" in payload["message"]
        assert payload["recovery"]["action"] == "Rebuild the compiled router, then rerun session.py."

    def test_main_emits_degraded_json_when_compiled_router_is_invalid(
        self, tmp_path, monkeypatch, capsys
    ):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text("{not-json\n")

        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(tmp_path), "--json"],
        )

        assert session.main() == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "degraded"
        assert payload["recovery"]["action"] == "Rebuild the compiled router, then rerun session.py."
        assert "repair.py router" in payload["recovery"]["command"]

    def test_main_emits_degraded_json_when_bootstrap_fails(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            session,
            "handoff_current_script_to_managed_runtime",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("managed runtime unavailable")),
        )

        workspace_dir = tmp_path / "demo-workspace"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "session.py",
                "--vault", str(tmp_path),
                "--workspace-dir", str(workspace_dir),
                "--json",
            ],
        )

        assert session.main() == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "degraded"
        assert payload["vault_root"] == str(tmp_path)
        assert payload["workspace_dir"] == str(workspace_dir)
        assert payload["message"] == "managed runtime unavailable"
        assert payload["recovery"]["action"] == "Repair the canonical managed runtime, then rerun session.py."

    def test_main_reports_an_invalid_workspace_manifest_in_its_session(
        self, tmp_path, monkeypatch, capsys
    ):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        workspace_dir = tmp_path / "demo-workspace"
        (workspace_dir / ".brain" / "local").mkdir(parents=True)
        (workspace_dir / ".brain" / "local" / "workspace.yaml").write_text(
            "defaults: [broken\n"
        )

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "session.py",
                "--vault", str(tmp_path),
                "--workspace-dir", str(workspace_dir),
                "--json",
            ],
        )

        assert session.main() == 0

        payload = json.loads(capsys.readouterr().out)
        details = payload["workspace_configuration"]["details"]
        assert details["reason"] == "malformed_manifest"
        assert details["folder"] == str(workspace_dir)

    def test_main_emits_degraded_json_when_config_is_invalid(
        self, tmp_path, monkeypatch, capsys
    ):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text(MINIMAL_SESSION_CORE)

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        shared = tmp_path / ".brain"
        shared.mkdir(exist_ok=True)
        (shared / "config.yaml").write_text("defaults: [broken\n")

        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(tmp_path), "--json"],
        )

        assert session.main() == 2

        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "degraded"
        assert f"failed to load config for {tmp_path}" in payload["message"]
        assert payload["recovery"]["action"] == "Inspect and fix the broken Brain config file, then rerun session.py."
        assert str(tmp_path / ".brain" / "config.yaml") in payload["recovery"]["command"]
        assert str(tmp_path / ".brain" / "local" / "config.yaml") in payload["recovery"]["command"]

    def test_main_emits_degraded_json_when_session_core_is_malformed(
        self, tmp_path, monkeypatch, capsys
    ):
        bc = tmp_path / ".brain-core"
        bc.mkdir()
        (bc / "session-core.md").write_text("# Session Core\n\n## Core Docs\n\n")

        local = tmp_path / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(tmp_path))
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(tmp_path), "--json"],
        )

        assert session.main() == 2

        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "degraded"
        assert "## Standards" in payload["message"]
        assert payload["recovery"]["action"] == "Reinstall or upgrade the shipped .brain-core files for this vault, then rerun session.py."
        assert "install.sh --non-interactive --skip-mcp" in payload["recovery"]["command"]

    def test_main_uses_platform_neutral_reinstall_guidance_on_win32(
        self, tmp_path, monkeypatch, capsys
    ):
        vault = tmp_path / "Brain Vault"
        bc = vault / ".brain-core"
        bc.mkdir(parents=True)
        (bc / "session-core.md").write_text("# Session Core\n\n## Core Docs\n\n")

        local = vault / ".brain" / "local"
        local.mkdir(parents=True)
        (local / "compiled-router.json").write_text(
            json.dumps(_minimal_router(vault))
        )

        monkeypatch.setattr(session.sys, "platform", "win32")
        monkeypatch.setattr(
            sys,
            "argv",
            ["session.py", "--vault", str(vault), "--json"],
        )

        assert session.main() == 2

        payload = json.loads(capsys.readouterr().out)
        assert "install.sh" not in payload["recovery"]["command"]
        assert "upgrade.py" in payload["recovery"]["command"]
        assert f'"{vault}"' in payload["recovery"]["command"]


def test_includes_workspace_binding_when_manifest_declares_brain(tmp_path):
    workspace_dir = tmp_path / "demo-workspace"
    (workspace_dir / ".brain" / "local").mkdir(parents=True)
    (workspace_dir / ".brain" / "local" / "workspace.yaml").write_text(
        "schema_version: 1\n"
        "brain: brain\n"
        "slug: demo-workspace\n",
        encoding="utf-8",
    )

    model = session.build_session_model(
        _minimal_router(tmp_path),
        str(tmp_path),
        workspace_dir=str(workspace_dir),
        workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
        load_config_if_missing=False,
    )

    assert model["workspace_binding"] == {
        "brain": "brain",
        "slug": "demo-workspace",
    }
    assert model["workspace_configuration"]["binding_status"] == "configured_invalid"
    assert model["workspace_configuration"]["current_binding"] == {
        "brain": "brain",
        "slug": "demo-workspace",
    }


def test_omits_workspace_binding_when_manifest_binding_is_incomplete(tmp_path):
    workspace_dir = tmp_path / "demo-workspace"
    (workspace_dir / ".brain" / "local").mkdir(parents=True)
    (workspace_dir / ".brain" / "local" / "workspace.yaml").write_text(
        "brain: brain\n",
        encoding="utf-8",
    )

    model = session.build_session_model(
        _minimal_router(tmp_path),
        str(tmp_path),
        workspace_dir=str(workspace_dir),
        workspace_verdict=session.classify_session_folder(str(tmp_path), _minimal_router(tmp_path), str(workspace_dir)),
        load_config_if_missing=False,
    )

    assert "workspace_binding" not in model


def test_vault_self_ignores_workspace_metadata(tmp_path):
    manifest = tmp_path / ".brain/local/workspace.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("links: [malformed\n")
    model = session.build_session_model(_minimal_router(tmp_path), str(tmp_path),
                                       workspace_dir=str(tmp_path), load_config_if_missing=False)
    assert "workspace" not in model
    assert "workspace_binding" not in model
    assert model["workspace_configuration"]["binding_status"] == "unconfigured"
    assert manifest.read_text() == "links: [malformed\n"
