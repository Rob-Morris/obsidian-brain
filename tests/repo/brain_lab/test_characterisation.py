from __future__ import annotations

import json
import gzip
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import time

import pytest

from brain_lab.compatibility import CompatibilityManifest
from brain_lab.container_contract import CONTAINER_PYTHON
from brain_lab.manifests import normalised_core_tree


REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_ROOT = REPO_ROOT / "tools" / "brain-lab"


def test_current_repository_version_has_an_exact_compatibility_owner():
    # Dev retains the published VERSION; release-version Lab checks cover new launcher grammar.
    version = (REPO_ROOT / "src" / "brain-core" / "VERSION").read_text().strip()
    adapter = CompatibilityManifest(TOOL_ROOT / "compatibility.json").select(version)

    assert any(gate.gate_id == "session" for gate in adapter.health)
    session = next(gate for gate in adapter.health if gate.gate_id == "session")
    assert session.command[:3] == ("brain", "session", "start")


@pytest.mark.parametrize(("version", "owner"), [
    ("0.70.11", "brain-0.70"),
    ("0.71.0", "brain-0.71"),
    ("0.71.1", "brain-0.71"),
    ("0.71.2", "brain-0.71"),
    ("0.72.0", "brain-0.72"),
    ("0.72.1", "brain-0.72"),
])
def test_supported_release_versions_select_their_declared_adapter(version, owner):
    manifest = CompatibilityManifest(TOOL_ROOT / "compatibility.json")

    assert manifest.select(version).adapter_id == owner


def test_rehydration_adapters_do_not_use_upgrade_or_definition_sync():
    manifest = CompatibilityManifest(TOOL_ROOT / "compatibility.json")

    for adapter in manifest.adapters:
        joined = " ".join(part for command in adapter.rehydrate for part in command)
        assert "upgrade.py" not in joined
        assert "sync_definitions" not in joined


def test_historical_dependency_pin_helper_accepts_only_exact_mcp_versions(tmp_path: Path):
    helper = TOOL_ROOT / "container" / "pin_mcp_requirement.py"
    completed = subprocess.run(
        [
            sys.executable,
            str(helper),
            "--vault",
            str(tmp_path),
            "--requirement",
            "mcp<2",
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert "only an exact mcp==VERSION" in completed.stderr


def test_acceptance_matrix_has_unique_executable_evidence_owners():
    matrix = json.loads((TOOL_ROOT / "acceptance-matrix.json").read_text(encoding="utf-8"))
    rows = matrix["rows"]

    assert matrix["schema"] == "brain-lab.acceptance-matrix/2"
    assert len({row["id"] for row in rows}) == len(rows) == 21
    for row in rows:
        assert all(row[field] for field in ("setup", "command", "predicate", "evidence", "owner"))
    targets = matrix["verification_targets"]
    assert set(targets) == {
        "test-brain-lab",
        "test-brain-lab-docker",
        "test-brain-lab-docker-configuration",
        "test-brain-lab-cli-compat-matrix-docker",
    }
    for target in targets.values():
        paths = target.get("paths", [target.get("path")])
        assert all(
            path is not None
            and ((TOOL_ROOT / path).exists() or (REPO_ROOT / path).exists())
            for path in paths
        )
    docker_target = targets["test-brain-lab-docker"]
    configuration_target = targets["test-brain-lab-docker-configuration"]
    assert configuration_target == {
        "kind": "pytest-native-docker",
        "path": "tests/repo/brain_lab/test_docker_configuration_native.py",
        "covers": ["docker-public-credential-isolation"],
    }
    automated = {row["id"] for row in rows if row["owner"] == "automated-docker"}
    assert automated == set(docker_target["covers"])
    # The matrix is a template the host renders per release row, so it is its own target, outside the group.
    matrix_target = targets["test-brain-lab-cli-compat-matrix-docker"]
    assert matrix_target == {
        "kind": "docker-scenario-template",
        "path": "scenarios/cli-compat-matrix.json",
        "renderer": "cli_compat_matrix.py",
        "covers": ["cli-compatibility-matrix"],
    }
    assert (TOOL_ROOT / matrix_target["renderer"]).is_file()
    assert {row["id"] for row in rows if row["owner"] == "automated-docker-cli-compat-matrix"} == {
        "cli-compatibility-matrix"}
    assert docker_target["kind"] == "docker-scenario-group"
    assert docker_target["paths"] == [
        "scenarios/current-template.json",
        "scenarios/historical-upgrade.json",
        "scenarios/killed-upgrade.json",
    ]
    scenarios = [
        json.loads((TOOL_ROOT / path).read_text(encoding="utf-8"))
        for path in docker_target["paths"]
    ]
    scenario = scenarios[0]
    operations = {step["operation"] for step in scenario["steps"]}
    assert {"baseline.prepare", "run.copy-in", "run.exec", "run.recreate"} <= operations
    assert scenario["host_state"] is not False
    manifest_commands = [
        step["request"]["argv"]
        for step in scenario["steps"]
        if step["operation"] == "run.exec"
        and any(argument.endswith("/tree_manifest.py") for argument in step["request"]["argv"])
    ]
    assert manifest_commands
    assert all(command[0] == CONTAINER_PYTHON for command in manifest_commands)
    historical = scenarios[1]
    historical_operations = [step["operation"] for step in historical["steps"]]
    assert historical_operations.count("source.capture") == 2
    assert "baseline.prepare" in historical_operations
    acceptance = next(
        step
        for step in historical["steps"]
        if step["operation"] == "run.exec"
        and any(
            argument.endswith("/historical_upgrade_acceptance.py")
            for argument in step["request"]["argv"]
        )
    )
    assert acceptance["request"]["argv"][0] == CONTAINER_PYTHON
    assert acceptance["request"]["argv"][-2:] == [
        "--historical-version",
        "0.53.5",
    ]
    assert historical["steps"][1]["request"]["ref"] == (
        "7bf6db30efc9e132aa84755bc6f448d575fdf85f"
    )
    assert historical["host_state"] is not False
    killed = scenarios[2]
    assert [step["operation"] for step in killed["steps"]] == historical_operations
    assert killed["steps"][1]["request"] == historical["steps"][1]["request"], (
        "the killed upgrade starts from the exact historical baseline"
    )
    killed_acceptance = next(
        step
        for step in killed["steps"]
        if step["operation"] == "run.exec"
        and any(
            argument.endswith("/killed_upgrade_acceptance.py")
            for argument in step["request"]["argv"]
        )
    )
    assert killed_acceptance["request"]["argv"][0] == CONTAINER_PYTHON
    assert killed_acceptance["request"]["argv"][-2:] == ["--historical-version", "0.53.5"]
    assert killed_acceptance["request"]["id"] == "${steps.5.resource.id}"
    assert killed["host_state"] is not False
    dockerfile = (TOOL_ROOT / "Dockerfile").read_text(encoding="utf-8")
    for script in ("historical_upgrade_acceptance.py", "killed_upgrade_acceptance.py",
                   "cli_compat_matrix_acceptance.py"):
        assert f"COPY container/{script} /usr/local/lib/brain-lab/{script}" in dockerfile


def test_historical_upgrade_delta_uses_stable_check_severity_and_path_identity():
    helper = runpy.run_path(
        str(TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"),
        run_name="historical_upgrade_acceptance_test",
    )
    before = [
        {
            "check": "living_key_fields",
            "severity": "error",
            "file": "Designs/Inherited.md",
            "message": "old wording",
        }
    ]
    after = [
        {
            "check": "living_key_fields",
            "severity": "error",
            "file": "Designs/Inherited.md",
            "message": "new wording",
        },
        {
            "check": "new_check",
            "severity": "warning",
            "file": None,
            "message": "new finding",
        },
    ]

    delta = helper["finding_delta"](before, after)

    assert delta["retained"] == [
        ("error", "living_key_fields", "Designs/Inherited.md")
    ]
    assert delta["added"] == [("warning", "new_check", "")]


def test_historical_upgrade_portable_manifest_excludes_only_local_runtime_state(
    tmp_path: Path,
):
    helper = runpy.run_path(
        str(TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"),
        run_name="historical_upgrade_manifest_test",
    )
    portable = tmp_path / "Notes" / "User.md"
    portable.parent.mkdir()
    portable.write_text("user state", encoding="utf-8")
    local = tmp_path / ".brain" / "local" / "runtime.json"
    local.parent.mkdir(parents=True)
    local.write_text("runtime state", encoding="utf-8")

    manifest = helper["_portable_manifest"](tmp_path)

    assert "Notes/User.md" in manifest
    assert ".brain/local/runtime.json" not in manifest


def test_historical_upgrade_runner_stops_output_above_its_bound(tmp_path: Path):
    helper = runpy.run_path(
        str(TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"),
        run_name="historical_upgrade_bound_test",
    )
    run = helper["_run"]
    run.__globals__["MAX_CAPTURE_BYTES"] = 32

    with pytest.raises(helper["AcceptanceFailure"], match="stdout exceeded"):
        run(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 64)"],
            cwd=tmp_path,
        )


def test_historical_upgrade_runner_kills_descendants_holding_output_pipe(tmp_path: Path):
    helper = runpy.run_path(
        str(TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"),
        run_name="historical_upgrade_descendant_test",
    )
    run = helper["_run"]
    run.__globals__["MAX_CAPTURE_BYTES"] = 32
    child_pid = tmp_path / "child.pid"
    survivor = tmp_path / "survived"
    child_code = (
        "import pathlib,signal,time;"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        "time.sleep(0.5);"
        f"pathlib.Path({str(survivor)!r}).write_text('survived');"
        "time.sleep(60)"
    )
    leader_code = (
        "import pathlib,subprocess,sys;"
        f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}]);"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(child.pid));"
        "sys.stdout.write('x'*64);sys.stdout.flush()"
    )

    try:
        with pytest.raises(helper["AcceptanceFailure"], match="stdout exceeded"):
            run([sys.executable, "-c", leader_code], cwd=tmp_path)
        time.sleep(0.7)
        assert not survivor.exists()
    finally:
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_package_input_recorder_captures_repository_content_and_package_versions(tmp_path: Path):
    root = tmp_path / "root"
    sources = root / "etc" / "apt" / "sources.list.d"
    sources.mkdir(parents=True)
    (sources / "ubuntu.sources").write_text("URIs: https://archive.ubuntu.com/ubuntu\n")
    status = root / "var" / "lib" / "dpkg" / "status"
    status.parent.mkdir(parents=True)
    status.write_text(
        "Package: bash\nStatus: install ok installed\nArchitecture: arm64\nVersion: 1.2.3\n\n"
    )
    script = TOOL_ROOT / "container" / "package_inputs.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--root", str(root)],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)

    assert payload["repositories"][0]["path"] == "/etc/apt/sources.list.d/ubuntu.sources"
    assert payload["repositories"][0]["content"].startswith("URIs:")
    assert payload["packages"] == [
        {"name": "bash", "version": "1.2.3", "architecture": "arm64"}
    ]


def test_prepared_manifest_normalises_only_declared_transient_state(tmp_path: Path):
    root = tmp_path / "home"
    colours = root / "vault" / ".obsidian" / "snippets" / "brain-folder-colours.css"
    colours.parent.mkdir(parents=True)
    colours.write_text("header\n   Generated: 2026-08-27 01:55\nbody\n")
    lock = root / ".config" / "brain" / "vaults.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("one")
    outcomes = root / ".local" / "state" / "brain" / "command-outcomes"
    outcomes.mkdir(parents=True)
    (outcomes / "first.json").write_text("one")
    stable = root / "vault" / "Designs" / "Stable.md"
    stable.parent.mkdir(parents=True)
    stable.write_text("stable")

    script = TOOL_ROOT / "container" / "tree_manifest.py"

    def capture():
        completed = subprocess.run(
            [sys.executable, str(script), "--root", str(root), "--scope", "prepared"],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(completed.stdout)

    before = capture()
    colours.write_text("header\n   Generated: 2026-08-27 02:00\nbody\n")
    lock.write_text("two")
    (outcomes / "first.json").unlink()
    (outcomes / "second.json").write_text("two")
    after = capture()

    assert before["tree_sha256"] == after["tree_sha256"]
    colour_entry = next(item for item in after["entries"] if item["path"].endswith("brain-folder-colours.css"))
    assert colour_entry["normalisation"] == "generated-timestamp"


def test_run_manifest_includes_generated_vault_state(tmp_path: Path):
    root = tmp_path / "home"
    local = root / "vault" / ".brain" / "local"
    local.mkdir(parents=True)
    script = TOOL_ROOT / "container" / "tree_manifest.py"

    def capture(scope: str):
        completed = subprocess.run(
            [sys.executable, str(script), "--root", str(root), "--scope", scope],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(completed.stdout)

    prepared_before = capture("prepared")
    run_before = capture("run")
    (local / "mutation").write_text("changed\n")

    assert capture("prepared")["tree_sha256"] == prepared_before["tree_sha256"]
    assert capture("run")["tree_sha256"] != run_before["tree_sha256"]


def test_container_manifest_has_deterministic_compressed_transport(tmp_path: Path):
    root = tmp_path / "home"
    root.mkdir()
    (root / "note.md").write_text("content\n")
    script = TOOL_ROOT / "container" / "tree_manifest.py"
    command = [
        sys.executable,
        str(script),
        "--root",
        str(root),
        "--scope",
        "run",
        "--gzip",
    ]

    first = subprocess.run(command, check=True, capture_output=True).stdout
    second = subprocess.run(command, check=True, capture_output=True).stdout

    assert first == second
    assert json.loads(gzip.decompress(first))["entries"][0]["path"] == "note.md"


def test_container_core_manifest_matches_host_manifest_wire_shape(tmp_path: Path):
    vault = tmp_path / "vault"
    core = vault / ".brain-core"
    core.mkdir(parents=True)
    (core / "VERSION").write_text("0.62.0\n")
    (core / "module.py").write_text("value = 1\n")
    scripts = core / "scripts"
    scripts.mkdir()
    (scripts / "upgrade.py").write_text("distribution-only bootstrap\n")
    (core / "relative-link").symlink_to("module.py")

    script = TOOL_ROOT / "container" / "tree_manifest.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--root", str(vault), "--scope", "core"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(completed.stdout)["tree_sha256"] == normalised_core_tree(core).tree_sha256


def test_restore_seed_paths_reinstates_only_declared_portable_files(tmp_path: Path):
    seed = tmp_path / "seed"
    vault = tmp_path / "vault"
    seed.mkdir()
    vault.mkdir()
    (seed / "Agents.md").write_text("original\n")
    (vault / "Agents.md").write_text("changed\n")
    (vault / "generated.md").write_text("generated\n")
    untouched = vault / "note.md"
    untouched.write_text("portable\n")

    script = TOOL_ROOT / "container" / "restore_seed_paths.py"
    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            "--seed",
            str(seed),
            "--vault",
            str(vault),
            "--path",
            "Agents.md",
            "--path",
            "generated.md",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert (vault / "Agents.md").read_text() == "original\n"
    assert not (vault / "generated.md").exists()
    assert untouched.read_text() == "portable\n"
    assert json.loads(completed.stdout) == {
        "restored": [
            {"action": "restored-file", "path": "Agents.md"},
            {"action": "removed-generated", "path": "generated.md"},
        ]
    }


def test_restore_seed_paths_rejects_escaping_path(tmp_path: Path):
    seed = tmp_path / "seed"
    vault = tmp_path / "vault"
    seed.mkdir()
    vault.mkdir()
    script = TOOL_ROOT / "container" / "restore_seed_paths.py"

    completed = subprocess.run(
        [
            sys.executable,
            str(script),
            "--seed",
            str(seed),
            "--vault",
            str(vault),
            "--path",
            "../outside",
        ],
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert "contained relative path" in completed.stderr


def test_clear_imported_state_removes_machine_state_and_preserves_unrelated_mcp(tmp_path: Path):
    vault = tmp_path / "vault"
    local = vault / ".brain" / "local"
    local.mkdir(parents=True)
    (local / "host-state.json").write_text("/Users/example\n")
    (vault / ".codex").mkdir()
    (vault / ".claude").mkdir()
    (vault / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "brain": {"command": "/Users/example/python"},
                    "undertask": {"command": "/opt/undertask"},
                }
            }
        )
    )
    note = vault / "note.md"
    note.write_text("portable\n")
    script = TOOL_ROOT / "container" / "clear_imported_state.py"

    completed = subprocess.run(
        [sys.executable, str(script), "--vault", str(vault)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert not local.exists()
    assert not (vault / ".codex").exists()
    assert not (vault / ".claude").exists()
    assert note.read_text() == "portable\n"
    assert json.loads((vault / ".mcp.json").read_text()) == {
        "mcpServers": {"undertask": {"command": "/opt/undertask"}}
    }
    assert json.loads(completed.stdout) == {
        "mcp_json": "brain-server-removed",
        "removed": {".brain/local": True, ".claude": True, ".codex": True},
    }


def test_active_path_probe_scopes_mcp_paths_to_the_brain_server(tmp_path: Path):
    script = TOOL_ROOT / "container" / "active_path_probe.py"
    inspect_brain_mcp = runpy.run_path(str(script))["inspect_brain_mcp"]
    config = tmp_path / ".mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "undertask": {"command": "/Users/example/undertask"},
                    "brain": {"command": "/home/brain/runtime/python"},
                }
            }
        )
    )

    assert inspect_brain_mcp(config) == []

    config.write_text(json.dumps({"mcpServers": {"brain": {"command": "/Users/example/python"}}}))
    violations = inspect_brain_mcp(config)
    assert len(violations) == 1
    assert violations[0]["scope"] == "mcpServers.brain"


def test_mcp_probe_uses_codex_brain_server_not_unrelated_claude_server(tmp_path: Path):
    script = TOOL_ROOT / "container" / "mcp_probe.py"
    load_server = runpy.run_path(str(script))["_load_server"]
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"undertask": {"command": "/Users/example/undertask"}}})
    )
    codex = tmp_path / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text(
        '[mcp_servers.brain]\ncommand = "/usr/bin/python3.12"\nargs = ["server.py"]\n'
        '[mcp_servers.brain.env]\nBRAIN_VAULT_ROOT = "/home/brain/vault"\n'
    )

    argv, environment = load_server(tmp_path)

    assert argv == ["/usr/bin/python3.12", "server.py"]
    assert environment["BRAIN_VAULT_ROOT"] == "/home/brain/vault"


def test_mcp_probe_validates_revision_appropriate_read_only_contracts():
    helper = runpy.run_path(str(TOOL_ROOT / "container" / "mcp_probe.py"))

    assert helper["_probe_request"]("legacy") == ("brain_init", {})
    helper["_validate_probe_payload"](
        "legacy",
        {"version": "1", "readiness": "ready", "warmup_state": "complete"},
    )
    assert helper["_probe_request"]("portable") == (
        "command_list",
        {"dependency_tier": "portable", "page_size": 1},
    )
    helper["_validate_probe_payload"]("portable", {"command": "command.list"})
    assert helper["_probe_request"]("canonical") == (
        "command.list",
        {"dependency_tier": "portable", "page_size": 1},
    )
    helper["_validate_probe_payload"](
        "canonical",
        {"command": "command.list", "ok": True, "result": {}},
    )


def test_mcp_probe_extracts_legacy_json_text_and_canonical_structured_content():
    payload = runpy.run_path(str(TOOL_ROOT / "container" / "mcp_probe.py"))[
        "_tool_call_payload"
    ]

    assert payload(
        {
            "content": [
                {
                    "type": "text",
                    "text": '{"version":"1","readiness":"ready"}',
                }
            ]
        }
    ) == {"version": "1", "readiness": "ready"}
    assert payload(
        {
            "structuredContent": {
                "command": "command.list",
                "ok": True,
            }
        }
    ) == {"command": "command.list", "ok": True}


def _acceptance_helper(name):
    return runpy.run_path(
        str(TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"), run_name=name,
    )


def _repo_version() -> str:
    return (REPO_ROOT / "src" / "brain-core" / "VERSION").read_text().strip()


def test_historical_upgrade_acceptance_reads_coverage_through_the_target_upgrader():
    """VERSION is the commit witness; the gate's record set is the runner's own discovery (DD-084)."""
    import upgrade

    script = TOOL_ROOT / "container" / "historical_upgrade_acceptance.py"
    helper = _acceptance_helper("historical_upgrade_coverage_test")
    version = _repo_version()
    core = tuple(int(part) for part in version.split("."))
    migrations_dir = str(REPO_ROOT / "src" / "brain-core" / "scripts" / "migrations")
    expected = {
        upgrade.migration_record_key(label, target)
        for target in upgrade._MIGRATION_TARGETS
        for version_tuple, label, _path, _handler in upgrade._discover_target_migrations(migrations_dir, target=target)
        if version_tuple <= core
    }

    records = helper["expected_migration_records"](REPO_ROOT, version)

    assert ".migrated-version" not in script.read_text(encoding="utf-8")
    assert records == expected
    assert helper["REQUIRED_MIGRATION_RECORDS"] <= records
    assert "0.68.0@pre_compile_patch" in records and "0.68.0" in records


def _ledger(vault, records):
    local = vault / ".brain" / "local"
    local.mkdir(parents=True)
    (local / "migrations.json").write_text(json.dumps({"schema_version": 1, "migrations": records}))


def _covering_records(helper, version, baseline="0.53.5"):
    base = tuple(int(part) for part in baseline.split("."))
    records = {}
    for record in helper["REQUIRED_MIGRATION_RECORDS"] | helper["expected_migration_records"](REPO_ROOT, version):
        parsed = tuple(int(part) for part in record.split("@", 1)[0].split("."))
        records[record] = {"status": "ok", "recorded_from": "runner" if parsed > base else f"installed-version:{baseline}"}
    return records


def test_historical_upgrade_gate_accepts_a_fully_covered_ledger(tmp_path):
    helper = _acceptance_helper("historical_upgrade_gate_ok_test")
    version = _repo_version()
    _ledger(tmp_path, _covering_records(helper, version))

    helper["require_ledger_coverage"](tmp_path, REPO_ROOT, "0.53.5", version)


def test_historical_upgrade_gate_rejects_a_missing_record(tmp_path):
    helper = _acceptance_helper("historical_upgrade_gate_missing_test")
    version = _repo_version()
    records = _covering_records(helper, version)
    records.pop("0.68.0@pre_compile_patch")
    _ledger(tmp_path, records)

    with pytest.raises(helper["AcceptanceFailure"], match=r"missing required records: \['0.68.0@pre_compile_patch'\]"):
        helper["require_ledger_coverage"](tmp_path, REPO_ROOT, "0.53.5", version)


def test_historical_upgrade_gate_rejects_a_backfilled_record_above_the_baseline(tmp_path):
    """A backfilled record between baseline and target would hide the seeding hole, not prove the run."""
    helper = _acceptance_helper("historical_upgrade_gate_backfilled_test")
    version = _repo_version()
    records = _covering_records(helper, version)
    records["0.62.4"] = {"status": "backfilled", "recorded_from": "installed-version:0.62.4"}
    _ledger(tmp_path, records)

    with pytest.raises(helper["AcceptanceFailure"], match="0.62.4 was 'installed-version:0.62.4', not run by the upgrade"):
        helper["require_ledger_coverage"](tmp_path, REPO_ROOT, "0.53.5", version)


@pytest.mark.parametrize(("gate_id", "version"), [("mcp-read-only", None), ("session", "0.76.0")])
def test_acceptance_gates_are_the_target_adapters_own(gate_id, version):
    """Gates moved with the product; the acceptance scripts read them from the adapter manifest."""
    helper = _acceptance_helper("historical_upgrade_adapter_gate_test")
    version = version or _repo_version()
    expected = next(
        gate
        for gate in CompatibilityManifest(TOOL_ROOT / "compatibility.json").select(version).health
        if gate.gate_id == gate_id
    )

    gate = helper["target_adapter_gate"](REPO_ROOT, version, gate_id)

    assert gate == expected


def test_an_adapter_gate_retries_while_its_error_is_retryable_then_returns_its_output(tmp_path):
    helper = _acceptance_helper("historical_upgrade_adapter_gate_retry_test")
    from brain_lab.compatibility import GateRetry, HealthGate

    marker = tmp_path / "attempted"
    script = (
        "import json, pathlib, sys\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "if not marker.exists():\n"
        "    marker.write_text('1')\n"
        "    print(json.dumps({'status': 'error', 'error': {'code': 'conflict', 'retryable': True}}))\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'status': 'ok', 'result': {'brain_core_version': '0.76.0'}}))\n"
    )
    probe = tmp_path / "probe.py"
    probe.write_text(script, encoding="utf-8")
    # Gate commands are rendered with format_map, so the probe lives in a file rather than inline.
    gate = HealthGate("session", ("{container_python}", str(probe)),
                      expected_json={"status": "ok", "result.brain_core_version": "{version}"},
                      retry=GateRetry(3, ("conflict",), 0.01))
    commands = []

    output = helper["require_adapter_gate"](gate, tmp_path, commands, version="0.76.0")

    assert output["result"]["brain_core_version"] == "0.76.0" and len(commands) == 2
    with pytest.raises(helper["AcceptanceFailure"], match="health gate session failed"):
        helper["require_adapter_gate"](gate, tmp_path, [], version="0.76.6")


def _migrated_vault(tmp_path: Path, stored_profiles: dict) -> Path:
    from _common._yaml import dump_yaml_text

    vault = tmp_path / "vault"
    defaults = vault / ".brain-core" / "defaults"
    defaults.mkdir(parents=True)
    shutil.copy(REPO_ROOT / "src" / "brain-core" / "defaults" / "config.yaml", defaults / "config.yaml")
    (vault / ".brain-core" / "skills").mkdir()
    (vault / ".brain").mkdir()
    (vault / ".brain" / "config.yaml").write_text(dump_yaml_text({
        "vault": {"brain_name": "Upgrade Acceptance Brain", "profiles": stored_profiles},
        "defaults": {"default_profile": "operator"},
    }), encoding="utf-8")
    for name in ("AGENTS.md", "CLAUDE.md"):
        (vault / name).write_text(
            "ALWAYS DO FIRST: Call MCP `session.start`.\n\nKeep this user-authored bootstrap guidance unchanged.\n",
            encoding="utf-8",
        )
    return vault


def _template_profiles() -> dict:
    from _common._yaml import load_mapping_file

    return load_mapping_file(REPO_ROOT / "src" / "brain-core" / "defaults" / "config.yaml")["vault"]["profiles"]


def _stored_historical_profiles(helper) -> dict:
    template = _template_profiles()
    stored = {name: json.loads(json.dumps(template[name])) for name in HISTORICAL_BUILTINS}
    stored["author"] = {
        "allow": sorted(helper["EXPECTED_CUSTOM_PROFILE_ALLOW"]),
        "description": "User-owned read and create authority.",
    }
    return stored


HISTORICAL_BUILTINS = {"reader", "contributor", "operator"}


def test_migrated_profiles_are_judged_as_the_target_core_resolves_them(tmp_path):
    """A historical vault stores three built-ins; the absent two track the template through the merge."""
    helper = _acceptance_helper("historical_upgrade_profiles_test")
    vault = _migrated_vault(tmp_path, _stored_historical_profiles(helper))

    helper["_assert_migrated_user_state"](vault, REPO_ROOT, {}, HISTORICAL_BUILTINS)


def test_migrated_profiles_reject_a_newly_stored_built_in_copy(tmp_path):
    helper = _acceptance_helper("historical_upgrade_profiles_copy_test")
    stored = _stored_historical_profiles(helper)
    stored["maintainer"] = json.loads(json.dumps(_template_profiles()["maintainer"]))
    vault = _migrated_vault(tmp_path, stored)

    with pytest.raises(helper["AcceptanceFailure"], match="changed which built-in profiles the shared file stores"):
        helper["_assert_migrated_user_state"](vault, REPO_ROOT, {}, HISTORICAL_BUILTINS)


def test_migrated_profiles_reject_a_frozen_built_in_that_lost_the_templates_grants(tmp_path):
    helper = _acceptance_helper("historical_upgrade_profiles_frozen_test")
    stored = _stored_historical_profiles(helper)
    stored["operator"]["allow"] = [grant for grant in stored["operator"]["allow"] if grant != "workspace.register"]
    vault = _migrated_vault(tmp_path, stored)

    with pytest.raises(helper["AcceptanceFailure"], match="effective built-in profile 'operator'"):
        helper["_assert_migrated_user_state"](vault, REPO_ROOT, {}, HISTORICAL_BUILTINS)


def test_migrated_profiles_fail_on_a_configuration_warning(tmp_path):
    helper = _acceptance_helper("historical_upgrade_profiles_warning_test")
    stored = _stored_historical_profiles(helper)
    stored["author"]["allow"].append("no.such-command")
    vault = _migrated_vault(tmp_path, stored)

    with pytest.raises(helper["AcceptanceFailure"], match="configuration issues"):
        helper["_assert_migrated_user_state"](vault, REPO_ROOT, {}, HISTORICAL_BUILTINS)


def _workspace_outcome(path, status, before, after=None):
    row = {"path": str(path), "status": status, "before": {"state": before[0], "reason": before[1]}}
    if after is not None:
        row["after"] = {"state": after}
    return row


def _upgraded_workspace(tmp_path, helper, *, phase_outcome="ok", migrated_status="changed",
                        schema="schema_version: 1\n", before=("configured_invalid", "upgrade_required")):
    vault = tmp_path / "vault"
    workspace = tmp_path / helper["ACCEPTANCE_WORKSPACE_KEY"]
    (vault / ".brain" / "local").mkdir(parents=True)
    (workspace / ".brain" / "local").mkdir(parents=True)
    migrated = _workspace_outcome(workspace, migrated_status, before, "valid")
    phase = {"outcome": phase_outcome, "message": "phase message",
             "result": {"status": "ok", "result": {"scope": "brain", "complete": True, "folders": [migrated]}}}
    (vault / ".brain" / "local" / "last-upgrade.json").write_text(json.dumps({"workspace_upgrade": phase}))
    (workspace / ".brain" / "local" / "workspace.yaml").write_text(
        f"brain: acceptance\nslug: {helper['ACCEPTANCE_WORKSPACE_KEY']}\n{schema}")
    return vault, workspace


def _launcher_rerun(helper, workspace, row, calls):
    def run_json(argv, *, cwd, **_):
        calls.append(argv)
        return {"status": "ok", "result": {"scope": "brain", "complete": True, "folders": [row]}}, {"argv": argv}

    helper["require_workspace_upgraded"].__globals__["_run_json"] = run_json


def test_historical_workspace_gate_accepts_a_migrated_workspace_the_launcher_finds_current(tmp_path):
    helper = _acceptance_helper("historical_upgrade_workspace_ok_test")
    vault, workspace = _upgraded_workspace(tmp_path, helper)
    calls, commands = [], []
    _launcher_rerun(helper, workspace, _workspace_outcome(workspace, "noop", ("valid", None), "valid"), calls)

    result = helper["require_workspace_upgraded"](vault, workspace, REPO_ROOT, commands)

    assert result == {"workspace_reason_before_upgrade": "upgrade_required", "workspace_upgraded": True}
    assert calls == [["brain", "workspace", "upgrade", "--vault", str(vault),
                      "--request-json", '{"scope":"brain"}', "--json"]]
    assert commands == [{"argv": calls[0]}]


@pytest.mark.parametrize(("change", "reason"), [
    ({"phase_outcome": "partial"}, "workspace phase did not complete: phase message"),
    ({"migrated_status": "noop"}, "did not migrate the historical workspace"),
    ({"before": ("configured_invalid", "hub_missing")}, "did not migrate the historical workspace"),
    ({"before": ("valid", None)}, "did not migrate the historical workspace"),
    ({"schema": ""}, "not at the target's schema"),
])
def test_historical_workspace_gate_rejects_an_unmigrated_workspace(tmp_path, change, reason):
    helper = _acceptance_helper("historical_upgrade_workspace_unmigrated_test")
    vault, workspace = _upgraded_workspace(tmp_path, helper, **change)
    _launcher_rerun(helper, workspace, _workspace_outcome(workspace, "noop", ("valid", None), "valid"), [])

    with pytest.raises(helper["AcceptanceFailure"], match=reason):
        helper["require_workspace_upgraded"](vault, workspace, REPO_ROOT, [])


@pytest.mark.parametrize("row", [
    {"status": "changed", "before": ("configured_invalid", "upgrade_required"), "after": "valid"},
    {"status": "noop", "before": ("valid", None), "after": None},
    {"status": "blocked", "before": ("configured_invalid", "hub_missing"), "after": None},
])
def test_historical_workspace_gate_rejects_a_launcher_rerun_with_work_left(tmp_path, row):
    helper = _acceptance_helper("historical_upgrade_workspace_rerun_test")
    vault, workspace = _upgraded_workspace(tmp_path, helper)
    _launcher_rerun(helper, workspace, _workspace_outcome(workspace, row["status"], row["before"], row["after"]), [])

    with pytest.raises(helper["AcceptanceFailure"], match="did not find the upgraded workspace valid and current"):
        helper["require_workspace_upgraded"](vault, workspace, REPO_ROOT, [])


def test_historical_workspace_gate_requires_the_workspace_reported_once(tmp_path):
    helper = _acceptance_helper("historical_upgrade_workspace_missing_test")
    vault, workspace = _upgraded_workspace(tmp_path, helper)
    _launcher_rerun(helper, workspace, _workspace_outcome(tmp_path / "other", "noop", ("valid", None), "valid"), [])

    with pytest.raises(helper["AcceptanceFailure"], match="did not report the acceptance workspace exactly once"):
        helper["require_workspace_upgraded"](vault, workspace, REPO_ROOT, [])


def test_historical_workspace_binding_refuses_a_manifest_not_in_the_historical_shape(tmp_path):
    helper = _acceptance_helper("historical_upgrade_workspace_binding_test")
    vault, workspace = tmp_path / "vault", tmp_path / helper["ACCEPTANCE_WORKSPACE_KEY"]
    scripts = vault / ".brain-core" / "scripts"
    calls = []

    def run_json(argv, *, cwd, **_):
        calls.append(argv[1:4])
        if argv[1].endswith("configure.py"):
            (workspace / ".brain" / "local").mkdir(parents=True)
            (workspace / ".brain" / "local" / "workspace.yaml").write_text(
                f"schema_version: 1\nbrain: acceptance\nslug: {helper['ACCEPTANCE_WORKSPACE_KEY']}\n")
        return {}, {"argv": argv}

    helper["bind_historical_workspace"].__globals__["_run_json"] = run_json

    with pytest.raises(helper["AcceptanceFailure"], match="historical manifest shape"):
        helper["bind_historical_workspace"](vault, workspace, REPO_ROOT)
    assert calls == [
        [str(scripts / "create.py"), "--vault", str(vault)],
        [str(scripts / "workspace_registry.py"), "--vault", str(vault)],
        [str(scripts / "configure.py"), "--vault", str(vault)],
    ]


def test_historical_upgrade_requests_name_the_candidate_source(tmp_path):
    helper = _acceptance_helper("historical_upgrade_request_test")

    request = json.loads(helper["upgrade_request_for"](tmp_path / "target-source"))

    assert request == {"acknowledge_global_cli_cutover": True, "source_root": str(tmp_path / "target-source")}


def test_installed_distribution_root_is_the_bootloaders_declared_distribution(tmp_path):
    helper = _acceptance_helper("historical_upgrade_distribution_test")
    binary = tmp_path / "home" / ".local" / "bin" / "brain"
    root = tmp_path / "home" / ".local" / "lib" / "brain-cli" / "6.3.2-0.76.6-abc"
    binary.parent.mkdir(parents=True)
    binary.write_text('#!/bin/bash\nBRAIN_DISTRIBUTION_ID="6.3.2-0.76.6-abc"\n')
    (root / "src" / "brain-core").mkdir(parents=True)
    (root / "src" / "brain-core" / "VERSION").write_text("0.76.6\n")
    helper["installed_distribution_root"].__globals__["shutil"] = type(
        "Which", (), {"which": staticmethod(lambda name: str(binary))})

    assert helper["installed_distribution_root"]("0.76.6") == root.resolve()
    with pytest.raises(helper["AcceptanceFailure"], match="does not carry the target Core"):
        helper["installed_distribution_root"]("0.77.0")


def _install_source(vault, logged, recorded):
    local = vault / ".brain" / "local"
    local.mkdir(parents=True)
    (local / "last-upgrade.json").write_text(json.dumps({"install_source": logged}))
    (local / "install-source.json").write_text(json.dumps(recorded))


def test_candidate_install_source_accepts_only_the_local_target(tmp_path):
    helper = _acceptance_helper("historical_upgrade_install_source_test")
    local = {"schema": "brain.install-source/1", "kind": "local", "version": "0.76.6"}
    _install_source(tmp_path, local, local)

    helper["require_candidate_install_source"](tmp_path, "0.76.6")


@pytest.mark.parametrize("source", [
    {"schema": "brain.source-acquisition/1", "origin": "https://example.invalid/brain.git",
     "ref": "refs/tags/v0.76.6", "commit": "0" * 40, "tree": "1" * 40, "version": "0.76.6"},
    {"schema": "brain.install-source/1", "kind": "local", "version": "0.76.5"},
    None,
])
def test_candidate_install_source_rejects_a_published_or_other_source(tmp_path, source):
    helper = _acceptance_helper("historical_upgrade_install_source_reject_test")
    local = {"schema": "brain.install-source/1", "kind": "local", "version": "0.76.6"}
    _install_source(tmp_path, source, local)

    with pytest.raises(helper["AcceptanceFailure"], match="does not record the local candidate source"):
        helper["require_candidate_install_source"](tmp_path, "0.76.6")


def _skill_listing(items, total=None):
    return {"status": "ok", "result": {"items": items, "total": len(items) if total is None else total}}


def test_user_skill_gate_reads_the_skill_listing():
    helper = _acceptance_helper("historical_upgrade_skill_test")
    skill = {"name": "upgrade-acceptance-user-skill", "state": "user_owned", "effective": True}

    helper["require_user_skill"](_skill_listing([{"name": "shaping", "state": "core", "effective": True}, skill]))


@pytest.mark.parametrize(("listing", "reason"), [
    (_skill_listing([{"name": "upgrade-acceptance-user-skill", "state": "user_owned", "effective": False}]),
     "did not preserve the user-owned skill"),
    (_skill_listing([{"name": "upgrade-acceptance-user-skill", "state": "core", "effective": True}]),
     "did not preserve the user-owned skill"),
    (_skill_listing([], total=1), "complete listing"),
])
def test_user_skill_gate_rejects_a_missing_or_partial_listing(listing, reason):
    helper = _acceptance_helper("historical_upgrade_skill_reject_test")

    with pytest.raises(helper["AcceptanceFailure"], match=reason):
        helper["require_user_skill"](listing)


def test_command_failure_detail_keeps_a_json_envelope_beside_a_stderr_notice(tmp_path):
    helper = _acceptance_helper("historical_upgrade_failure_detail_test")
    script = 'import sys; sys.stderr.write("notice\\n"); print("{\\"status\\": \\"error\\"}"); sys.exit(4)'

    with pytest.raises(helper["AcceptanceFailure"]) as failure:
        helper["_run"]([sys.executable, "-c", script], cwd=tmp_path)

    assert 'stderr: notice | stdout: {"status": "error"}' in str(failure.value)


def test_installed_distribution_root_refuses_a_bootloader_without_a_distribution_id(tmp_path):
    helper = _acceptance_helper("historical_upgrade_distribution_missing_test")
    binary = tmp_path / "bin" / "brain"
    binary.parent.mkdir()
    binary.write_text('#!/bin/bash\nBRAIN_CLI_VERSION="6.3.2"\n')
    helper["installed_distribution_root"].__globals__["shutil"] = type(
        "Which", (), {"which": staticmethod(lambda name: str(binary))})

    with pytest.raises(helper["AcceptanceFailure"], match="does not declare its distribution"):
        helper["installed_distribution_root"]("0.76.6")


def _upgrade_required(command, core="0.53.5", floor="0.76.0"):
    return {"status": "error", "command": command, "result": None, "error": {
        "code": "upgrade_required", "message": "The selected Brain predates the canonical command interface.",
        "details": {"brain_core_version": core, "required_version": floor},
        "next_action": {"command": "brain.upgrade", "arguments": {}}}}


def test_below_floor_application_commands_must_return_upgrade_required():
    helper = _acceptance_helper("historical_upgrade_upgrade_required_test")

    helper["require_upgrade_required"](_upgrade_required("skill.list"), "skill.list", "0.53.5", "0.76.0")
    for envelope in ({"status": "ok", "command": "skill.list", "result": {"items": []}},
                     _upgrade_required("skill.list", floor="0.55.0"),
                     _upgrade_required("session.start")):
        with pytest.raises(helper["AcceptanceFailure"], match="did not return upgrade_required"):
            helper["require_upgrade_required"](envelope, "skill.list", "0.53.5", "0.76.0")


def _recovery_doctor(vault, alias="vault", commands=None, state="recovery_only", healthy=False,
                     support="no_command_interface"):
    selector = f"--brain {alias}" if alias else f"--vault {vault}"
    commands = commands or [f"brain upgrade --dry-run {selector}", f"brain upgrade {selector}"]
    return {"status": "ok", "result": {
        "healthy": healthy, "exit_code": 0 if healthy else 1,
        "machine": {"brains": [{"alias": alias, "vault_root": str(vault), "core_version": "0.53.5",
                                "support": support, "next_commands": commands}]},
        "vault": {"state": state, "vault_root": str(vault), "next_commands": commands}}}


@pytest.mark.parametrize("alias", ["vault", None])
def test_below_floor_doctor_names_the_upgrade_dry_run_then_the_upgrade(tmp_path, alias):
    helper = _acceptance_helper("historical_upgrade_recovery_only_test")

    named = helper["require_recovery_only"](_recovery_doctor(tmp_path, alias), tmp_path, "no_command_interface")

    assert named[0].startswith("brain upgrade --dry-run ")


@pytest.mark.parametrize(("changes", "reason"), [
    ({"state": "checked"}, "recovery-only"),
    ({"commands": ["brain upgrade --brain vault", "brain upgrade --dry-run --brain vault"]}, "dry run and then"),
    ({"commands": ["brain upgrade --dry-run --vault /elsewhere", "brain upgrade --vault /elsewhere"]},
     "dry run and then"),
    ({"healthy": True}, "support violation"),
    ({"support": "recovery_only"}, "not 'no_command_interface'"),
])
def test_below_floor_doctor_rejects_a_checked_or_misordered_recovery(tmp_path, changes, reason):
    helper = _acceptance_helper("historical_upgrade_recovery_only_reject_test")

    with pytest.raises(helper["AcceptanceFailure"], match=reason):
        helper["require_recovery_only"](_recovery_doctor(tmp_path, **changes), tmp_path, "no_command_interface")
