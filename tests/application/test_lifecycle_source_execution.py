"""Selected lifecycle policy and its imports come from one source snapshot."""

import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from _bootstrap import machine_cli

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "cli") not in sys.path:
    sys.path.insert(0, str(REPO / "cli"))
from _local_cli import main
from _launcher.version import read_cli_version_facts


@pytest.fixture
def selected_source(tmp_path):
    source = tmp_path / "selected"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")
    shutil.copytree(REPO / "cli", source / "cli", ignore=ignore)
    shutil.copytree(REPO / "src/brain-core/scripts", source / "src/brain-core/scripts", ignore=ignore)
    core = source / "src/brain-core"
    shutil.copy2(REPO / "src/brain-core/VERSION", core / "VERSION")
    shutil.copy2(REPO / "src/brain-core/command-catalogue.json", core / "command-catalogue.json")
    (core / "brain_mcp").mkdir()
    shutil.copy2(REPO / "src/brain-core/brain_mcp/_interface_protocol.py", core / "brain_mcp/_interface_protocol.py")
    (source / "template-vault").mkdir()
    (core / "scripts/release_helper.py").write_text("MESSAGE = 'policy from selected B'\n")
    return source


def test_selecting_b_does_not_reuse_a_install_policy_or_cached_helpers(
    selected_source, tmp_path, monkeypatch, capsys,
):
    import install
    monkeypatch.setattr(install, "_destination_error", lambda *_: "policy from running A")
    monkeypatch.setitem(sys.modules, "release_helper", SimpleNamespace(MESSAGE="cached A"))
    (selected_source / "src/brain-core/scripts/install.py").write_text(
        "from release_helper import MESSAGE\ndef _destination_error(*args):\n    return MESSAGE\n"
    )
    binary = tmp_path / "brain"
    binary.write_text('BRAIN_CLI_VERSION="8.0.0"\n')
    monkeypatch.setenv("BRAIN_CLI_BINARY", str(binary))
    monkeypatch.setenv("BRAIN_CLI_DISTRIBUTION_ROOT", str(REPO))
    monkeypatch.delenv(machine_cli.LIFECYCLE_SOURCE_ENV, raising=False)
    code = main.run(["install", "--dry-run", "--json", "--request-json", json.dumps({
        "source_root": str(selected_source), "vault_root": str(tmp_path / "target"), "brain_id": "test", "mcp_scope": "skip",
    })])
    captured = capsys.readouterr()
    assert code == 2, captured
    assert json.loads(captured.out)["error"]["message"] == "policy from selected B"
    assert not (tmp_path / "target").exists()
    assert binary.read_text() == 'BRAIN_CLI_VERSION="8.0.0"\n'


@pytest.mark.parametrize(("identity", "replace_cli"), [("uninstalled", False), ("unknown", True), ("8.0.0", False)])
def test_source_upgrade_uses_selected_helper_and_honest_cli_identity(
    selected_source, tmp_path, monkeypatch, identity, replace_cli,
):
    version = (selected_source / "src/brain-core/VERSION").read_text().strip()
    (selected_source / "src/brain-core/scripts/upgrade.py").write_text(
        "from pathlib import Path\nfrom release_helper import MESSAGE\n"
        "def upgrade(vault, core, **kwargs):\n"
        "    kwargs['prepare_cutover']()\n"
        "    return {'status':'ok', 'old_version':'0.55.0', "
        "'new_version':Path(core, 'VERSION').read_text().strip(), 'files_modified':[MESSAGE]}\n"
    )
    binary = tmp_path / "brain"
    if identity == "8.0.0":  # a CLI that answers the version probe, as installed CLIs do
        report = json.dumps({
            "schema": "brain.command-result/1", "command": "brain.version", "command_version": 2,
            "status": "ok", "warnings": [], "committed_effects": [],
            "result": {"cli_version": "8.0.0", "distributed_with_core_version": "0.55.0",
                       "full_support_core_version": "0.76.0", "launcher_catalogue_schema": "brain.launcher-catalogue/1",
                       "launcher_catalogue_fingerprint": "sha256:0", "launcher_command_count": 1},
        })
        binary.write_text(f"#!/bin/sh\nprintf '%s\\n' '{report}'\n")
        binary.chmod(0o755)
    elif identity == "unknown":
        binary.write_text("working wrapper without declaration\n")
    vault = tmp_path / "vault"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core/VERSION").write_text("0.55.0\n")
    registry = tmp_path / "config/brain/vaults"
    registry.parent.mkdir(parents=True)
    registry.write_text(f"# brain registry v2\ntest\tlocal\t{vault}\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    request = {"source_root": str(selected_source), "replace_cli": replace_cli}
    completed = machine_cli.run_source_cli(selected_source, binary, [
        "upgrade", "--vault", str(vault), "--dry-run", "--json", "--request-json", json.dumps(request),
    ], capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    result = json.loads(completed.stdout)["result"]
    assert result["files_modified"] == 1
    assert result["new_version"] == version
    assert result["preflight"]["old_cli_version"] == identity
    # Replacement is explicit; a CLI bundling an older Core is refreshed when needed; a missing one is not installed.
    refreshed = identity != "uninstalled"
    assert result["preflight"]["new_cli_version"] == (read_cli_version_facts(selected_source).cli_version if refreshed else identity)
    assert binary.exists() is (identity != "uninstalled")
    assert (vault / ".brain-core/VERSION").read_text() == "0.55.0\n"


@pytest.mark.parametrize(("request_fields", "bundled", "cli_step", "warning"), [
    ({}, "0.76.0", "Would refresh the shared Brain CLI, which bundles an older Brain Core.", None),
    ({"skip_cli": True}, "0.76.0", "Shared Brain CLI refresh skipped (skip_cli).", "was not refreshed"),
    ({}, "source", "The shared Brain CLI is current and was preserved.", None),
])
def test_an_installed_cli_upgrade_runs_its_workspace_phase_with_the_selected_sources_rules(
    selected_source, tmp_path, monkeypatch, capsys, request_fields, bundled, cli_step, warning,
):
    """The phase applies the target Core's rules, never the running installed CLI's bundle.

    The installed CLI (this repository, A) hands the upgrade to the selected
    source (B) in a child process whose imports are B's, so the workspace phase
    runs B's launcher and Core modules whether A's CLI is refreshed, skipped or
    already current.
    """
    version = (selected_source / "src/brain-core/VERSION").read_text().strip()
    workspace = selected_source / "cli/_launcher/workspace.py"
    workspace.write_text(workspace.read_text() + (
        "\n\ndef invoke_upgrade_phase(context, *, dry_run=False, source_core=None):\n"
        "    import _bootstrap.workspace_schema as schema\n"
        "    return {'outcome': 'planned', 'message': 'phase ' + __file__ + ' rules ' + schema.__file__}\n"
    ))
    (selected_source / "src/brain-core/scripts/upgrade.py").write_text(
        "from pathlib import Path\n"
        "def upgrade(vault, core, **kwargs):\n"
        "    kwargs['prepare_cutover']()\n"
        "    phase = kwargs['workspace_callback'](dry_run=kwargs['dry_run'], source_core=Path(core))\n"
        "    return {'status': 'ok', 'old_version': '0.76.0', "
        "'new_version': Path(core, 'VERSION').read_text().strip(), 'workspace_upgrade': phase}\n"
    )
    report = json.dumps({
        "schema": "brain.command-result/1", "command": "brain.version", "command_version": 2,
        "status": "ok", "warnings": [], "committed_effects": [],
        "result": {"cli_version": "6.3.0", "distributed_with_core_version": version if bundled == "source" else bundled,
                   "full_support_core_version": "0.76.0", "launcher_catalogue_schema": "brain.launcher-catalogue/1",
                   "launcher_catalogue_fingerprint": "sha256:0", "launcher_command_count": 1},
    })
    binary = tmp_path / "brain"
    binary.write_text(f"#!/bin/sh\nprintf '%s\\n' '{report}'\n")
    binary.chmod(0o755)
    vault = tmp_path / "vault"
    (vault / ".brain-core").mkdir(parents=True)
    (vault / ".brain-core/VERSION").write_text("0.76.0\n")
    registry = tmp_path / "config/brain/vaults"
    registry.parent.mkdir(parents=True)
    registry.write_text(f"# brain registry v2\ntest\tlocal\t{vault}\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("BRAIN_CLI_BINARY", str(binary))
    monkeypatch.setenv("BRAIN_CLI_DISTRIBUTION_ROOT", str(REPO))
    monkeypatch.delenv(machine_cli.LIFECYCLE_SOURCE_ENV, raising=False)

    code = main.run(["upgrade", "--vault", str(vault), "--dry-run", "--json", "--request-json",
                     json.dumps({"source_root": str(selected_source), **request_fields})])

    captured = capsys.readouterr()
    assert code == 0, captured
    envelope = json.loads(captured.out)
    steps = {step["name"]: step["message"] for step in envelope["result"]["post_commit_reconciliation"]}
    assert steps["workspace_upgrade"] == (
        f"phase {selected_source.resolve() / 'cli/_launcher/workspace.py'} "
        f"rules {selected_source.resolve() / 'src/brain-core/scripts/_bootstrap/workspace_schema.py'}")
    assert steps["shared_cli"] == cli_step
    warnings = [item["message"] for item in envelope["warnings"]]
    if warning is None:
        assert warnings == []
    else:
        assert len(warnings) == 1 and warning in warnings[0]


def test_source_child_refuses_a_lost_pin_without_acquiring(selected_source, tmp_path):
    binary = tmp_path / "absent-brain"
    completed = machine_cli.run_source_cli(selected_source, binary, [
        "upgrade", "--json", "--dry-run", "--request-json", '{"version":"latest"}',
    ], capture_output=True, text=True, timeout=30)
    assert completed.returncode == 2
    assert "lost its source pin" in completed.stderr


@pytest.mark.parametrize('stdout', ['', '{}', 'not-json'])
def test_selected_source_cannot_succeed_without_a_valid_json_receipt(tmp_path, monkeypatch, stdout):
    common = SimpleNamespace(vault=None, brain_id=None, workspace=None, operator_key=None,
                             dry_run=False, json_mode=True)
    monkeypatch.setattr(machine_cli, 'run_source_cli', lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout=stdout, stderr=''))
    with pytest.raises(main.CliError, match='invalid receipt'):
        main._run_selected_lifecycle(['install'], common, {'source_root': str(tmp_path / 'source')},
                                     tmp_path / 'brain', REPO, None)


def test_a_floor_refusal_names_upgrade_all_and_both_spellings_upgrade_every_brain(
    selected_source, tmp_path, monkeypatch, capsys,
):
    import shlex

    version = (selected_source / "src/brain-core/VERSION").read_text().strip()
    (selected_source / "src/brain-core/scripts/upgrade.py").write_text(
        "from pathlib import Path\n"
        "def upgrade(vault, core, **kwargs):\n"
        "    try:\n"
        "        if kwargs.get('prepare_cutover') is not None:\n"
        "            kwargs['prepare_cutover']()\n"
        "    except ValueError as exc:  # as the real upgrader refuses a preflight\n"
        "        return {'status': 'error', 'rollback_verified': True, 'message': f'Upgrade refused — {exc}'}\n"
        "    return {'status': 'ok', 'old_version': Path(vault, '.brain-core/VERSION').read_text().strip(), "
        "'new_version': Path(core, 'VERSION').read_text().strip()}\n"
    )
    # An installed CLI from before floor enforcement: version report v1, whose floor was advisory.
    report = json.dumps({
        "schema": "brain.command-result/1", "command": "brain.version", "command_version": 1,
        "status": "ok", "warnings": [], "committed_effects": [],
        "result": {"cli_version": "6.3.0", "distributed_with_core_version": "0.76.0",
                   "full_support_core_version": "0.76.0", "launcher_catalogue_schema": "brain.launcher-catalogue/1",
                   "launcher_catalogue_fingerprint": "sha256:0", "launcher_command_count": 1},
    })
    binary = tmp_path / "brain"
    binary.write_text(f"#!/bin/sh\nprintf '%s\\n' '{report}'\n")
    binary.chmod(0o755)
    vaults = {}
    for name, core in (("old", "0.75.0"), ("selected", "0.76.0")):
        vaults[name] = (tmp_path / name).resolve()
        (vaults[name] / ".brain-core").mkdir(parents=True)
        (vaults[name] / ".brain-core/VERSION").write_text(core + "\n")
    registry = tmp_path / "config/brain/vaults"
    registry.parent.mkdir(parents=True)
    registry.write_text("# brain registry v2\n" + "".join(f"{name}\tlocal\t{path}\n" for name, path in vaults.items()))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("BRAIN_CLI_BINARY", str(binary))
    monkeypatch.setenv("BRAIN_CLI_DISTRIBUTION_ROOT", str(REPO))
    monkeypatch.delenv(machine_cli.LIFECYCLE_SOURCE_ENV, raising=False)
    source = json.dumps({"source_root": str(selected_source)})

    code = main.run(["upgrade", "--vault", str(vaults["selected"]), "--dry-run", "--json", "--request-json", source])

    captured = capsys.readouterr()
    assert code == 2, captured
    message = json.loads(captured.out)["error"]["message"]
    assert "old (Core 0.75.0): brain upgrade --brain old" in message
    spelled = message.split("at once with: ", 1)[1].split(" (a CLI that predates --all: ", 1)
    every, older = spelled[0], spelled[1].split(")", 1)[0] + ")"
    assert every == "brain upgrade --all"
    older_argv = shlex.split(older.rsplit(")", 1)[0])
    assert older_argv[:3] == ["brain", "upgrade", "--request-json"]

    for argv in (["upgrade", "--all", "--request-json", source],
                 [*older_argv[1:3], json.dumps({**json.loads(older_argv[3]), **json.loads(source)})]):
        code = main.run([*argv, "--dry-run", "--json"])

        captured = capsys.readouterr()
        assert code == 0, captured
        result = json.loads(captured.out)["result"]
        assert result["vault_root"] is None and result["new_version"] == version
        assert [(step["name"], step["status"]) for step in result["post_commit_reconciliation"]
                if step["name"].startswith("brain_upgrade:")] == [("brain_upgrade:old", "planned"),
                                                                  ("brain_upgrade:selected", "planned")]
        assert result["preflight"]["floor_raised"] is True and result["preflight"]["affected_brain_ids"] == []


def test_upgrade_all_takes_no_brain_selector_and_belongs_to_upgrade_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BRAIN_CLI_BINARY", str(tmp_path / "brain"))
    monkeypatch.setenv("BRAIN_CLI_DISTRIBUTION_ROOT", str(REPO))
    monkeypatch.delenv(machine_cli.LIFECYCLE_SOURCE_ENV, raising=False)
    (tmp_path / "brain").write_text('BRAIN_CLI_VERSION="8.0.0"\n')
    source = json.dumps({"source_root": str(REPO)})

    for argv, refusal in (
        (["doctor", "--all"], "--all applies only to brain upgrade"),
        (["upgrade", "--all", "--vault", str(tmp_path), "--request-json", source], "takes no --vault"),
        (["upgrade", "--brain", "x", "--request-json", json.dumps({"scope": "all", "source_root": str(REPO)})],
         "takes no --vault"),
        (["upgrade", "--all", "--request-json", json.dumps({"scope": "selected", "source_root": str(REPO)})],
         "conflicts with the request's scope"),
    ):
        assert main.run(argv) == 2
        assert refusal in capsys.readouterr().err
