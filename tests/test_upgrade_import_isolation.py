"""A migration import context leaves the scripts tree's loaded modules as it found them.

Each case runs in a fresh interpreter, so what is loaded before the context is
exactly what the case sets up, not what earlier tests imported.
"""

from pathlib import Path
import subprocess
import sys
import textwrap

from _common import serialize_frontmatter

SCRIPTS = Path(__file__).resolve().parents[1] / "src" / "brain-core" / "scripts"
PREFLIGHT = SCRIPTS / "_lifecycle" / "workspace_upgrade.py"


def _run(body: str, *args: str) -> None:
    program = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(SCRIPTS)!r})
        import upgrade
    """) + textwrap.dedent(body)
    completed = subprocess.run([sys.executable, "-B", "-c", program, *args],
                               capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr


def test_a_bootstrap_module_first_imported_inside_does_not_keep_the_contexts_copies():
    _run(f"""
        with upgrade._MigrationImportContext({str(PREFLIGHT)!r}):
            import _bootstrap.workspace_binding
        assert "_bootstrap.workspace_binding" not in sys.modules
        # The parent package must not still bind the evicted module: this form reads that attribute first.
        from _bootstrap import workspace_binding as binding
        import _bootstrap.workspace_validity as validity
        import _common._workspace as workspace
        assert sys.modules["_bootstrap.workspace_binding"] is binding
        assert binding.MetadataObservation is workspace.MetadataObservation
        assert validity.MetadataObservation is workspace.MetadataObservation
    """)


def test_bootstrap_modules_loaded_on_entry_are_shared_with_the_context():
    """The running operation's branch-guard identity and error class reach code imported inside."""
    _run(f"""
        import _bootstrap.branch_guard as guard
        import _common._workspace as outer
        with upgrade._MigrationImportContext({str(PREFLIGHT)!r}):
            import _bootstrap.branch_guard as inside
            import _common._workspace as isolated
            assert inside is guard
            assert isolated is not outer
        import _bootstrap.branch_guard as after
        import _common._workspace as restored
        assert after is guard and after.BranchGuardError is guard.BranchGuardError
        assert restored is outer
    """)


def _put(root: Path, path: str, **fields) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(serialize_frontmatter(fields, body="# Note\n"))


def test_the_workspace_classifier_agrees_with_binding_metadata_after_the_preflight(command_vault_clone):
    """The upgrade's preflight runs before its workspace phase classifies folders in the same process."""
    vault = command_vault_clone.vault_root
    _put(vault, "Workspaces/Alpha.md", type="living/workspace", key="alpha", status="active")
    _put(vault, "Projects/Local.md", type="living/project", key="local", status="active",
         workspace="workspace/alpha")
    _run(f"""
        result = upgrade._workspace_compatibility_preflight(sys.argv[1], {str(SCRIPTS.parent)!r})
        assert result["outcome"] == "ready", result
        from _bootstrap.workspace_binding import MetadataObservation as written
        from _bootstrap.workspace_validity import MetadataObservation as judged
        from _common._workspace import MetadataObservation
        assert written is judged is MetadataObservation
    """, str(vault))
