#!/usr/bin/env python3
"""Run a bounded exact-release-to-target Brain upgrade acceptance probe."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import warnings


MAX_CAPTURE_BYTES = 8 * 1024 * 1024
REQUIRED_MIGRATION_RECORDS = {
    "0.55.0",
    "0.56.0",
    "0.57.0",
    "0.59.0",
    "0.62.2@pre_compile_patch",
    "0.62.4",
}
RETIRED_CORE_SKILLS = ("code-review", "superpowers-brain", "swarm-test")
EXPECTED_CUSTOM_PROFILE_ALLOW = {
    "artefact.create",
    "artefact.read",
    "invocation.read",
    "resource.create",
    "resource.read",
    "runtime.read-environment",
    "vault.read-file",
    "vault.read-router",
    "workspace.read",
}
# A linked workspace the historical release creates, registers and binds; it sits beside the vault.
ACCEPTANCE_WORKSPACE_KEY = "upgrade-acceptance-workspace"
CUSTOM_BOOTSTRAP_PROSE = "Keep this user-authored bootstrap guidance unchanged."
CUSTOM_MEMORY_PROSE = "\nUpgrade acceptance user-memory marker.\n"


class AcceptanceFailure(RuntimeError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _terminate_process_group(process: subprocess.Popen[bytes], process_group_id: int) -> None:
    try:
        os.killpg(process_group_id, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if process.poll() is None:
        process.wait(timeout=5)


def _run(
    argv: list[str],
    *,
    cwd: Path,
    accepted: frozenset[int] | set[int] = frozenset({0}),
    timeout: float = 1800,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
    except OSError as exc:
        raise AcceptanceFailure(f"command could not start: {argv[0]}: {exc}") from exc
    assert process.stdout is not None and process.stderr is not None
    process_group_id = process.pid
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    totals = {"stdout": 0, "stderr": 0}
    overflow = threading.Event()
    stream_errors: list[Exception] = []

    def drain(name: str, stream: Any) -> None:
        try:
            while chunk := stream.read(64 * 1024):
                totals[name] += len(chunk)
                remaining = max(0, MAX_CAPTURE_BYTES - len(captured[name]))
                if remaining:
                    captured[name].extend(chunk[:remaining])
                if totals[name] > MAX_CAPTURE_BYTES:
                    overflow.set()
        except (OSError, ValueError) as exc:
            stream_errors.append(exc)

    readers = [
        threading.Thread(target=drain, args=("stdout", process.stdout), daemon=True),
        threading.Thread(target=drain, args=("stderr", process.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    while process.poll() is None:
        if overflow.is_set():
            _terminate_process_group(process, process_group_id)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _terminate_process_group(process, process_group_id)
            break
        time.sleep(0.01)
    for reader in readers:
        reader.join(timeout=0.1)
    if any(reader.is_alive() for reader in readers):
        _terminate_process_group(process, process_group_id)
        for reader in readers:
            reader.join(timeout=5)
        if any(reader.is_alive() for reader in readers):
            raise AcceptanceFailure(f"command streams did not close: {argv[0]}")
    if stream_errors:
        raise AcceptanceFailure(f"command stream could not be read: {argv[0]}: {stream_errors[0]}")
    if timed_out:
        raise AcceptanceFailure(f"command timed out: {argv[0]}")
    for name in ("stdout", "stderr"):
        if totals[name] > MAX_CAPTURE_BYTES:
            raise AcceptanceFailure(f"command {name} exceeded the acceptance bound: {argv[0]}")
    try:
        stdout = captured["stdout"].decode("utf-8")
        stderr = captured["stderr"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AcceptanceFailure(f"command output was not UTF-8: {argv[0]}") from exc
    completed = subprocess.CompletedProcess(
        args=argv,
        returncode=process.returncode,
        stdout=stdout,
        stderr=stderr,
    )
    receipt = {
        "argv": argv,
        "returncode": completed.returncode,
        "stdout_sha256": _digest(completed.stdout),
        "stderr_sha256": _digest(completed.stderr),
    }
    if completed.returncode not in accepted:
        raise AcceptanceFailure(
            f"command failed with exit {completed.returncode}: {argv!r}: {_output_detail(completed)}"
        )
    return completed, receipt


def _output_detail(completed: subprocess.CompletedProcess[str]) -> str:
    """The bounded tail of each non-empty stream; a JSON envelope on stdout is not hidden by a stderr notice."""
    return " | ".join(
        f"{name}: {text.strip()[-2000:]}"
        for name, text in (("stderr", completed.stderr), ("stdout", completed.stdout))
        if text.strip()
    )


def _run_json(
    argv: list[str],
    *,
    cwd: Path,
    accepted: frozenset[int] | set[int] = frozenset({0}),
    timeout: float = 1800,
    env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    completed, receipt = _run(argv, cwd=cwd, accepted=accepted, timeout=timeout, env=env)
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AcceptanceFailure(f"command returned invalid JSON: {argv!r}") from exc
    if not isinstance(value, dict):
        raise AcceptanceFailure(f"command JSON root is not an object: {argv!r}")
    return value, receipt


def _write_legacy_records(vault: Path) -> tuple[Path, Path]:
    inherited = vault / "Designs" / "Inherited.md"
    terminal = vault / "Designs" / "+Deprecated" / "Legacy.md"
    inherited.parent.mkdir(parents=True, exist_ok=True)
    terminal.parent.mkdir(parents=True, exist_ok=True)
    inherited.write_text(
        "---\n"
        "type: living/design\n"
        "tags:\n"
        "  - design\n"
        "status: shaping\n"
        "created: 2026-08-28T00:00:00+00:00\n"
        "modified: 2026-08-28T00:00:00+00:00\n"
        "---\n\n"
        "# Inherited missing key\n",
        encoding="utf-8",
    )
    terminal.write_text(
        "---\n"
        "type: living/design\n"
        "tags:\n"
        "  - design\n"
        "status: deprecated\n"
        "created: 2026-08-28T00:00:00+00:00\n"
        "modified: 2026-08-28T00:00:00+00:00\n"
        "---\n\n"
        "# Legacy terminal design\n\n"
        "> [!info] Deprecated — retained upgrade fixture\n",
        encoding="utf-8",
    )
    return inherited, terminal


def _yaml_helpers(target_source: Path):
    _target_scripts(target_source)
    from _common._yaml import dump_yaml_text, load_mapping_file

    return dump_yaml_text, load_mapping_file


def _prepare_upgrade_fixture(vault: Path, target_source: Path) -> tuple[dict[str, str], set[str]]:
    """Add representative legacy authority, bootstrap, and user-owned state.

    Returns the user-owned content the upgrade must preserve and the built-in
    profile names the shared file stores before the upgrade.
    """

    dump_yaml_text, load_mapping_file = _yaml_helpers(target_source)
    old_defaults = load_mapping_file(vault / ".brain-core" / "defaults" / "config.yaml")
    legacy_profiles = json.loads(json.dumps(old_defaults["vault"]["profiles"]))
    if set(legacy_profiles) != {"reader", "contributor", "operator"}:
        raise AcceptanceFailure("historical built-in profiles are not the expected three-profile set")
    legacy_profiles["author"] = {
        "allow": ["brain_read", "brain_create"],
        "description": "User-owned read and create authority.",
    }
    config = {
        "vault": {
            "brain_name": "Upgrade Acceptance Brain",
            "profiles": legacy_profiles,
        },
        "defaults": {"default_profile": "operator"},
    }
    config_path = vault / ".brain" / "config.yaml"
    config_path.write_text(dump_yaml_text(config), encoding="utf-8")

    for filename in ("AGENTS.md", "CLAUDE.md"):
        path = vault / filename
        content = path.read_text(encoding="utf-8")
        if "brain_session" not in content:
            raise AcceptanceFailure(f"historical {filename} does not carry the expected bootstrap")
        path.write_text(f"{content.rstrip()}\n\n{CUSTOM_BOOTSTRAP_PROSE}\n", encoding="utf-8")

    memory = vault / "_Config" / "Memories" / "README.md"
    original_memory = memory.read_text(encoding="utf-8")
    memory.write_text(original_memory + CUSTOM_MEMORY_PROSE, encoding="utf-8")
    user_skill = vault / "_Config" / "Skills" / "upgrade-acceptance-user-skill" / "SKILL.md"
    user_skill.parent.mkdir(parents=True)
    user_skill.write_text(
        "---\n"
        "name: upgrade-acceptance-user-skill\n"
        "description: User-owned upgrade acceptance skill.\n"
        "---\n\n"
        "# Upgrade acceptance user skill\n",
        encoding="utf-8",
    )
    return {
        str(memory.relative_to(vault)): memory.read_text(encoding="utf-8"),
        str(user_skill.relative_to(vault)): user_skill.read_text(encoding="utf-8"),
    }, set(old_defaults["vault"]["profiles"])


def bind_historical_workspace(vault: Path, workspace: Path, target_source: Path) -> list[dict[str, Any]]:
    """Create, register and bind a linked workspace with the historical release's own scripts.

    The historical Core writes its own shapes: a workspace hub, a row in its
    workspace registry, and a manifest with a top-level ``brain`` and ``slug``
    and no schema version. The upgrade's workspace phase then has a real
    folder in an older shape to migrate. Returns the command receipts.
    """
    scripts = vault / ".brain-core" / "scripts"
    workspace.mkdir()
    commands = []
    for argv in (
        [sys.executable, str(scripts / "create.py"), "--vault", str(vault), "--type", "living/workspace",
         "--title", "Upgrade Acceptance Workspace", "--key", ACCEPTANCE_WORKSPACE_KEY,
         "--frontmatter", json.dumps({"workspace_mode": "linked"}), "--json"],
        [sys.executable, str(scripts / "workspace_registry.py"), "--vault", str(vault),
         "--register", ACCEPTANCE_WORKSPACE_KEY, str(workspace), "--json"],
        [sys.executable, str(scripts / "configure.py"), "--vault", str(vault), "workspace", "binding",
         "--path", str(workspace), "--slug", ACCEPTANCE_WORKSPACE_KEY, "--json"],
    ):
        _, receipt = _run_json(argv, cwd=vault)
        commands.append(receipt)
    _, load_mapping_file = _yaml_helpers(target_source)
    manifest = load_mapping_file(workspace / ".brain" / "local" / "workspace.yaml")
    if manifest.get("slug") != ACCEPTANCE_WORKSPACE_KEY or "schema_version" in manifest:
        raise AcceptanceFailure("historical workspace binding did not write the historical manifest shape")
    return commands


def _workspace_row(envelope: Any, workspace: Path, command: str) -> dict[str, Any]:
    """The one folder outcome for ``workspace`` in a complete ``workspace.upgrade`` result."""
    result = _require_ok_envelope(envelope if isinstance(envelope, dict) else {}, command)
    if result.get("complete") is not True:
        raise AcceptanceFailure(f"{command} did not complete for every folder")
    folders = result.get("folders")
    rows = [row for row in folders if isinstance(row, dict) and row.get("path") == str(workspace)] if isinstance(
        folders, list) else []
    if len(rows) != 1:
        raise AcceptanceFailure(f"{command} did not report the acceptance workspace exactly once")
    return rows[0]


def _verdict_state(row: dict[str, Any], key: str) -> Any:
    verdict = row.get(key)
    return verdict.get("state") if isinstance(verdict, dict) else None


def require_workspace_upgraded(
    vault: Path, workspace: Path, target_source: Path, commands: list[dict[str, Any]],
) -> dict[str, Any]:
    """The upgrade migrated the historical workspace, and the target launcher's ``workspace upgrade`` finds it valid.

    The upgrade's workspace phase must have changed the folder from an invalid
    verdict to a valid one, leaving its manifest at the target's schema. A
    later ``brain workspace upgrade``, run by the target CLI's launcher from its
    bundled Core, must then find the folder valid with nothing to change.
    """
    upgrade_log = json.loads((vault / ".brain" / "local" / "last-upgrade.json").read_text(encoding="utf-8"))
    phase = upgrade_log.get("workspace_upgrade")
    if not isinstance(phase, dict) or phase.get("outcome") != "ok":
        message = phase.get("message") if isinstance(phase, dict) else None
        raise AcceptanceFailure(f"brain upgrade's workspace phase did not complete: {message}")
    migrated = _workspace_row(phase.get("result"), workspace, "brain upgrade's workspace phase")
    before = migrated.get("before") if isinstance(migrated.get("before"), dict) else {}
    # The historical manifest has no schema version, so the folder is invalid only because it needs this upgrade.
    if (migrated.get("status"), before.get("state"), before.get("reason"), _verdict_state(migrated, "after")) != (
            "changed", "configured_invalid", "upgrade_required", "valid"):
        raise AcceptanceFailure("brain upgrade's workspace phase did not migrate the historical workspace to valid")

    _, load_mapping_file = _yaml_helpers(target_source)
    from _bootstrap.workspace_schema import SCHEMA_VERSION

    manifest = load_mapping_file(workspace / ".brain" / "local" / "workspace.yaml")
    if (manifest.get("schema_version"), manifest.get("slug")) != (SCHEMA_VERSION, ACCEPTANCE_WORKSPACE_KEY):
        raise AcceptanceFailure("the upgraded workspace manifest is not at the target's schema")

    rerun, receipt = _run_json(
        ["brain", "workspace", "upgrade", "--vault", str(vault),
         "--request-json", json.dumps({"scope": "brain"}, separators=(",", ":")), "--json"],
        cwd=vault,
    )
    commands.append(receipt)
    row = _workspace_row(rerun, workspace, "brain workspace upgrade")
    if (row.get("status"), _verdict_state(row, "before"), _verdict_state(row, "after")) != ("noop", "valid", "valid"):
        raise AcceptanceFailure("brain workspace upgrade did not find the upgraded workspace valid and current")
    return {
        "workspace_reason_before_upgrade": (migrated.get("before") or {}).get("reason"),
        "workspace_upgraded": True,
    }


def _portable_manifest(vault: Path) -> dict[str, tuple[str, str]]:
    """Hash upgrade-owned and user-owned state, excluding local runtime records."""

    manifest = {}
    for path in sorted(vault.rglob("*")):
        relative = path.relative_to(vault)
        if relative.parts[:2] == (".brain", "local"):
            continue
        key = relative.as_posix()
        if path.is_symlink():
            manifest[key] = ("symlink", os.readlink(path))
        elif path.is_file():
            manifest[key] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
        elif path.is_dir():
            manifest[key] = ("directory", "")
    return manifest


def _effective_profiles(vault: Path, target_source: Path) -> dict[str, Any]:
    """The profiles the target Core resolves: template defaults deep-merged with the shared file."""

    _target_scripts(target_source)
    import config

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        profiles = config.load_config(str(vault))["vault"]["profiles"]
    if recorded:
        raise AcceptanceFailure(
            "the target Core reports configuration issues: "
            + "; ".join(str(item.message) for item in recorded)
        )
    return profiles


def _assert_migrated_user_state(
    vault: Path,
    target_source: Path,
    preserved: dict[str, str],
    stored_builtins: set[str],
) -> None:
    _, load_mapping_file = _yaml_helpers(target_source)
    config = load_mapping_file(vault / ".brain" / "config.yaml")
    stored_profiles = config["vault"]["profiles"]
    current_defaults = load_mapping_file(
        vault / ".brain-core" / "defaults" / "config.yaml"
    )["vault"]["profiles"]
    # The vault config zone is a deep merge of the template and the shared
    # file: a stored built-in is frozen as written, an absent one keeps
    # receiving the template's grants. Since 0.68.0 the pre-compile conversion
    # rewrites the stored shipped profiles before 0.55.0 runs, so the built-ins
    # the historical vault never stored stay absent and track the template.
    profiles = _effective_profiles(vault, target_source)
    expected_names = set(current_defaults) | {"author"}
    if set(profiles) != expected_names:
        raise AcceptanceFailure(
            "effective profiles are not the current built-ins plus the custom profile: "
            f"{sorted(profiles)}"
        )
    for name, expected in current_defaults.items():
        if profiles[name]["allow"] != expected["allow"]:
            raise AcceptanceFailure(
                f"effective built-in profile {name!r} does not carry the template's grants"
            )
    stored_now = set(stored_profiles) & set(current_defaults)
    if stored_now != stored_builtins:
        raise AcceptanceFailure(
            "upgrade changed which built-in profiles the shared file stores: "
            f"{sorted(stored_builtins)} before, {sorted(stored_now)} after"
        )
    if set(profiles["author"]["allow"]) != EXPECTED_CUSTOM_PROFILE_ALLOW:
        raise AcceptanceFailure("upgrade changed or widened the custom profile unexpectedly")
    if profiles["author"].get("description") != "User-owned read and create authority.":
        raise AcceptanceFailure("upgrade did not preserve custom profile metadata")
    if config["vault"].get("brain_name") != "Upgrade Acceptance Brain":
        raise AcceptanceFailure("upgrade did not preserve the shared Brain name")
    if config.get("defaults", {}).get("default_profile") != "operator":
        raise AcceptanceFailure("upgrade did not preserve the configured default profile")

    for filename in ("AGENTS.md", "CLAUDE.md"):
        content = (vault / filename).read_text(encoding="utf-8")
        if "Call MCP `session.start`" not in content or "brain_session" in content:
            raise AcceptanceFailure(f"upgrade did not rewrite the {filename} bootstrap")
        if CUSTOM_BOOTSTRAP_PROSE not in content:
            raise AcceptanceFailure(f"upgrade did not preserve custom prose in {filename}")
    for relative, expected in preserved.items():
        if (vault / relative).read_text(encoding="utf-8") != expected:
            raise AcceptanceFailure(f"upgrade did not preserve user-owned content: {relative}")
    for skill in RETIRED_CORE_SKILLS:
        if (vault / ".brain-core" / "skills" / skill).exists():
            raise AcceptanceFailure(f"retired Core skill remains installed: {skill}")


def _payload(value: dict[str, Any]) -> dict[str, Any]:
    result = value.get("result")
    return result if isinstance(result, dict) else value


def _findings(value: dict[str, Any]) -> list[dict[str, Any]]:
    findings = _payload(value).get("findings")
    if not isinstance(findings, list) or not all(isinstance(item, dict) for item in findings):
        raise AcceptanceFailure("vault check did not return a findings array")
    return findings


def finding_identity(finding: dict[str, Any]) -> tuple[str, str, str]:
    values = (finding.get("severity"), finding.get("check"), finding.get("file"))
    if not all(value is None or isinstance(value, str) for value in values):
        raise AcceptanceFailure("vault check finding identity is invalid")
    return str(values[0] or ""), str(values[1] or ""), str(values[2] or "")


def finding_delta(
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
) -> dict[str, list[tuple[str, str, str]]]:
    before_ids = {finding_identity(item) for item in before}
    after_ids = {finding_identity(item) for item in after}
    return {
        "added": sorted(after_ids - before_ids),
        "removed": sorted(before_ids - after_ids),
        "retained": sorted(before_ids & after_ids),
    }


def _require_ok_envelope(value: dict[str, Any], command: str) -> dict[str, Any]:
    if value.get("status") != "ok":
        raise AcceptanceFailure(f"{command} did not return status=ok")
    result = value.get("result")
    if not isinstance(result, dict):
        raise AcceptanceFailure(f"{command} did not return an object result")
    return result


def _target_scripts(target_source: Path) -> str:
    scripts = str(target_source / "src" / "brain-core" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return scripts


def expected_migration_records(target_source: Path, target_core: str) -> set[str]:
    """Every ledger key the target source's migrations produce at or below ``target_core``.

    Read through the target source's own upgrader so the gate cannot disagree
    with the discovery and key rule that writes the ledger.
    """
    scripts = _target_scripts(target_source)
    import upgrade

    core = _version_tuple(target_core)
    migrations_dir = os.path.join(scripts, "migrations")
    records = set()
    for target in upgrade._MIGRATION_TARGETS:
        for version_tuple, version_str, _path, _handler in upgrade._discover_target_migrations(
            migrations_dir, target=target,
        ):
            if version_tuple <= core:
                records.add(upgrade.migration_record_key(version_str, target))
    return records


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def require_ledger_coverage(
    vault: Path,
    target_source: Path,
    historical_version: str,
    target_core: str,
) -> None:
    """VERSION is the commit witness; the ledger must cover every migration it implies.

    Records between the baseline and the target must have been run by this
    upgrade: a backfilled record there would hide a seeding hole rather than
    prove the migration ran.
    """
    try:
        ledger = json.loads(
            (vault / ".brain" / "local" / "migrations.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise AcceptanceFailure(f"migration ledger is unreadable: {exc}") from exc
    recorded = ledger.get("migrations") if isinstance(ledger, dict) else None
    if not isinstance(recorded, dict):
        raise AcceptanceFailure("migration ledger is invalid")
    _target_scripts(target_source)
    import upgrade  # the target source's own key rule, so a record decodes as it was written

    required = REQUIRED_MIGRATION_RECORDS | expected_migration_records(target_source, target_core)
    missing_records = sorted(required - set(recorded))
    if missing_records:
        raise AcceptanceFailure(f"migration ledger is missing required records: {missing_records}")
    baseline = _version_tuple(historical_version)
    core = _version_tuple(target_core)
    for record in sorted(required):
        if not baseline < _version_tuple(upgrade.migration_record_version(record)) <= core:
            continue
        entry = recorded[record]
        origin = entry.get("recorded_from") if isinstance(entry, dict) else None
        if origin != "runner":
            raise AcceptanceFailure(
                f"migration ledger record {record} was {origin!r}, not run by the upgrade"
            )


def require_upgrade_applied(applied: dict[str, Any], vault: Path, target_core: str) -> None:
    """An effectful ``brain.upgrade`` reports a change with effects and leaves the target VERSION installed."""
    applied_result = _require_ok_envelope(applied, "brain.upgrade")
    if applied_result.get("status") != "changed":
        raise AcceptanceFailure("brain.upgrade did not report a changed result")
    if not applied.get("committed_effects"):
        raise AcceptanceFailure("brain.upgrade did not report its committed effects")
    installed_core = (vault / ".brain-core" / "VERSION").read_text(encoding="utf-8").strip()
    if installed_core != target_core:
        raise AcceptanceFailure(f"installed Core {installed_core!r} does not match {target_core!r}")


def require_validation_delta(
    before_findings: list[dict[str, Any]],
    after_findings: list[dict[str, Any]],
    inherited: Path,
    terminal: Path,
) -> dict[str, list[tuple[str, str, str]]]:
    """The upgrade adds no finding, keeps the inherited one and resolves the terminal record by key."""
    delta = finding_delta(before_findings, after_findings)
    if delta["added"]:
        raise AcceptanceFailure(f"upgrade introduced unexplained findings: {delta['added']}")
    if not any(item.get("file") == "Designs/Inherited.md" for item in after_findings):
        raise AcceptanceFailure("controlled inherited finding was not preserved after upgrade")
    if any(item.get("file") == "Designs/+Deprecated/Legacy.md" for item in after_findings):
        raise AcceptanceFailure("terminal-status compatibility finding remains after upgrade")
    if "key:" not in terminal.read_text(encoding="utf-8"):
        raise AcceptanceFailure("terminal-status compatibility migration did not add a key")
    if "key:" in inherited.read_text(encoding="utf-8"):
        raise AcceptanceFailure("bounded compatibility migration changed the inherited root record")
    return delta


def require_first_session(session: dict[str, Any], target_core: str) -> None:
    """The first ``session.start`` selects the target Core."""
    session_result = _require_ok_envelope(session, "session.start")
    if session_result.get("brain_core_version") != target_core:
        raise AcceptanceFailure("first session.start selected the wrong Brain Core")


def require_user_skill(listing: dict[str, Any]) -> None:
    """``skill.list`` still reports the user-owned skill, effective, after the upgrade."""
    result = _require_ok_envelope(listing, "skill.list")
    items = result.get("items")
    if not isinstance(items, list) or result.get("total") != len(items):
        raise AcceptanceFailure("skill.list did not return its complete listing")
    if not any(
        isinstance(item, dict)
        and (item.get("name"), item.get("state"), item.get("effective"))
        == ("upgrade-acceptance-user-skill", "user_owned", True)
        for item in items
    ):
        raise AcceptanceFailure("skill.list did not preserve the user-owned skill")


def target_adapter_gate(target_source: Path, core_version: str, gate_id: str):
    """One health gate the target source's own compatibility adapter declares for ``core_version``.

    Gates moved with the product (the MCP tool contract went from legacy to
    canonical to the portable names of 0.64.0, for example), and the adapter
    manifest already owns what each Brain answers, so a gate is read from
    there rather than restated.
    """
    lab = str(target_source / "tools" / "brain-lab")
    if lab not in sys.path:
        sys.path.insert(0, lab)
    from brain_lab.compatibility import CompatibilityManifest

    adapter = CompatibilityManifest(Path(lab) / "compatibility.json").select(core_version)
    gates = [gate for gate in adapter.health if gate.gate_id == gate_id]
    if len(gates) != 1:
        raise AcceptanceFailure(f"adapter {adapter.adapter_id} declares no single {gate_id} gate")
    return gates[0]


def require_adapter_gate(gate, vault: Path, commands: list[dict[str, Any]], *, version: str) -> dict[str, Any]:
    """Run an adapter gate as baseline preparation does: its rendering, expected output and retry rule.

    ``version`` is the Brain's Core version, the ``{version}`` the gate expects.
    Returns the gate command's JSON output.
    """
    from brain_lab.compatibility import gate_output_matches, gate_retry_delay

    values = {"container_python": sys.executable, "vault": str(vault), "version": version}
    argv = list(gate.command)
    attempts = gate.retry.maximum_attempts if gate.retry else 1
    for attempt in range(1, attempts + 1):
        completed, receipt = _run(
            [part.format_map(values) for part in argv],
            cwd=vault,
            accepted=frozenset(range(256)),
            timeout=gate.timeout_seconds,
        )
        commands.append(receipt)
        if completed.returncode == 0 and gate_output_matches(gate, completed.stdout, values):
            break
        delay = gate_retry_delay(gate, completed.stdout)
        if delay is None or attempt == attempts:
            detail = completed.stderr.strip()[-2000:] or completed.stdout.strip()[-2000:]
            raise AcceptanceFailure(
                f"health gate {gate.gate_id} failed (exit {completed.returncode}): {detail}"
            )
        time.sleep(delay)
    return json.loads(completed.stdout)


# A local source's provenance record. An acquired release records its origin, ref, commit and tree instead.
LOCAL_INSTALL_SOURCE_SCHEMA = "brain.install-source/1"


def upgrade_request_for(source_root: Path) -> str:
    """The upgrade request naming the candidate source, so ``brain upgrade`` never acquires a published release."""
    return json.dumps(
        {"acknowledge_global_cli_cutover": True, "source_root": str(source_root)},
        separators=(",", ":"),
    )


_DISTRIBUTION_ID = re.compile(r'^BRAIN_DISTRIBUTION_ID="([^"]+)"$', re.MULTILINE)


def declared_distribution(binary: Path) -> str:
    """The distribution identity an installed bootloader declares it runs."""
    matched = _DISTRIBUTION_ID.findall(binary.read_text(encoding="utf-8"))
    if len(matched) != 1:
        raise AcceptanceFailure("the installed CLI does not declare its distribution")
    return matched[0]


def require_cli_version_line(text: str, cli_version: str, where: str) -> None:
    """``brain --version`` names the CLI on its first line; the lines after it name the Cores it supports."""
    if text.strip().splitlines()[:1] != [f"brain {cli_version}"]:
        raise AcceptanceFailure(f"brain --version does not name CLI {cli_version} {where}: {text.strip()[:200]!r}")


def doctor_brain_row(result: dict[str, Any], vault: Path) -> dict[str, Any]:
    """The one row Doctor's machine section reports for ``vault``."""
    brains = (result.get("machine") or {}).get("brains")
    rows = [row for row in brains if isinstance(row, dict) and row.get("vault_root") == str(vault)] if isinstance(
        brains, list) else []
    if len(rows) != 1:
        raise AcceptanceFailure(f"brain doctor did not report {vault} exactly once")
    return rows[0]


def installed_distribution_root(target_core: str) -> Path:
    """The installed candidate CLI's own distribution, which runs an upgrade naming it in-process.

    The bootloader declares its distribution identity; the root is beside the
    binary under ``lib/brain-cli``, as the bootloader resolves it.
    """
    binary = shutil.which("brain")
    if binary is None:
        raise AcceptanceFailure("the candidate CLI is not installed")
    root = (Path(binary).parent.resolve() / ".." / "lib" / "brain-cli" / declared_distribution(Path(binary))).resolve()
    version = root / "src" / "brain-core" / "VERSION"
    if not version.is_file() or version.read_text(encoding="utf-8").strip() != target_core:
        raise AcceptanceFailure(f"the installed CLI distribution {root} does not carry the target Core")
    return root


def target_cli_contract(target_source: Path) -> tuple[str, Any]:
    """The target CLI's full-support floor and its support classifier, from the target's own version contract."""
    cli = str(target_source / "cli")
    if cli not in sys.path:
        sys.path.insert(0, cli)
    from _version_contract import CLI_FULL_SUPPORT_CORE_VERSION, core_support

    return CLI_FULL_SUPPORT_CORE_VERSION, core_support


def require_upgrade_required(envelope: dict[str, Any], command: str, core_version: str, floor: str) -> None:
    """An application command for a below-floor Brain is refused with ``upgrade_required`` and names the upgrade."""
    error = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
    observed = (envelope.get("status"), envelope.get("command"), error.get("code"), error.get("details"),
                (error.get("next_action") or {}).get("command"))
    expected = ("error", command, "upgrade_required", {"brain_core_version": core_version, "required_version": floor},
                "brain.upgrade")
    if observed != expected:
        raise AcceptanceFailure(f"{command} for a below-floor Brain did not return upgrade_required: {observed}")


def require_recovery_only(envelope: dict[str, Any], vault: Path, support: str) -> list[str]:
    """Doctor reports a below-floor Brain recovery-only and names the upgrade's dry run, then the upgrade.

    The vault section runs none of the Brain's checks; the machine section
    classifies the Brain with exactly ``support`` and names the same two
    commands for it. Both select the Brain as Doctor does: by its registry ID
    when it has one, else by its path. Returns the commands.
    """
    result = _require_ok_envelope(envelope, "brain.doctor")
    row = doctor_brain_row(result, vault)
    selector = ["--brain", row["alias"]] if row.get("alias") else ["--vault", str(vault)]
    expected = [["brain", "upgrade", "--dry-run", *selector], ["brain", "upgrade", *selector]]
    vault_section = result.get("vault") if isinstance(result.get("vault"), dict) else {}
    named = vault_section.get("next_commands")
    if (vault_section.get("state"), vault_section.get("vault_root")) != ("recovery_only", str(vault)):
        raise AcceptanceFailure(f"brain doctor did not report the below-floor Brain recovery-only: "
                                f"{vault_section.get('state')!r}")
    for where, commands in (("vault", named), ("machine", row.get("next_commands"))):
        if not isinstance(commands, list) or [shlex.split(command) for command in commands] != expected:
            raise AcceptanceFailure(f"brain doctor's {where} section did not name the upgrade dry run and then the "
                                    f"upgrade: {commands!r}")
    if row.get("support") != support:
        raise AcceptanceFailure(f"brain doctor classified the below-floor Brain {row.get('support')!r}, not {support!r}")
    if result.get("healthy") is not False:
        raise AcceptanceFailure("brain doctor did not report the below-floor Brain as a support violation")
    return named


def require_below_floor_recovery(vault: Path, target_source: Path, historical_version: str,
                                 prepared: Prepared) -> dict[str, Any]:
    """Before its upgrade, the candidate CLI treats the historical Brain as below its floor.

    The CLI install that preceded this (with the acknowledgement a below-floor
    Brain needs) left the Brain's Core in place; ``--version`` works;
    application commands return ``upgrade_required``; Doctor reports the Brain
    recovery-only and names the upgrade's dry run and then the upgrade, which
    the gate runs next.
    """
    commands = prepared.commands
    floor, core_support = target_cli_contract(target_source)
    support = core_support(historical_version).value
    if support == "full":
        raise AcceptanceFailure(f"historical Core {historical_version} is not below the target's floor {floor}")
    installed = (vault / ".brain-core" / "VERSION").read_text(encoding="utf-8").strip()
    if installed != historical_version:
        raise AcceptanceFailure(f"the candidate CLI install changed the below-floor Brain's Core to {installed!r}")
    version, receipt = _run(["brain", "--version"], cwd=vault)
    commands.append(receipt)
    require_cli_version_line(version.stdout, prepared.target_cli, "beside a below-floor Brain")
    for command in ("session.start", "skill.list"):
        envelope, receipt = _run_json(
            ["brain", *command.split("."), "--vault", str(vault), "--request-json", "{}", "--json"],
            cwd=vault, accepted=frozenset(range(1, 256)),
        )
        commands.append(receipt)
        require_upgrade_required(envelope, command, historical_version, floor)
    doctor, receipt = _run_json(["brain", "--vault", str(vault), "doctor", "--json"], cwd=vault,
                                accepted=frozenset(range(1, 256)))
    commands.append(receipt)
    recovery = require_recovery_only(doctor, vault, support)
    return {"below_floor_support": support, "below_floor_recovery_commands": recovery}


def require_candidate_install_source(vault: Path, target_core: str) -> None:
    """The upgrade installed the local candidate Core, never a published release acquired from its origin."""
    expected = {"schema": LOCAL_INSTALL_SOURCE_SCHEMA, "kind": "local", "version": target_core}
    upgrade_log = json.loads((vault / ".brain" / "local" / "last-upgrade.json").read_text(encoding="utf-8"))
    recorded = json.loads((vault / ".brain" / "local" / "install-source.json").read_text(encoding="utf-8"))
    for name, source in (("the upgrade log", upgrade_log.get("install_source")), ("install-source.json", recorded)):
        if source != expected:
            raise AcceptanceFailure(f"{name} does not record the local candidate source: {source!r}")


def _target_versions(source: Path) -> tuple[str, str]:
    core = (source / "src" / "brain-core" / "VERSION").read_text(encoding="utf-8").strip()
    launcher = (source / "cli" / "brain").read_text(encoding="utf-8")
    matched = re.search(r'^BRAIN_CLI_VERSION="([0-9]+\.[0-9]+\.[0-9]+)"$', launcher, re.MULTILINE)
    if not core or matched is None:
        raise AcceptanceFailure("target source does not declare Core and CLI versions")
    return core, matched.group(1)


@dataclass(frozen=True)
class Prepared:
    """The historical vault made ready for an upgrade gate: fixture, pre-upgrade evidence and the target CLI."""

    target_core: str
    target_cli: str
    preserved: dict[str, str]
    stored_builtins: set[str]
    inherited: Path
    terminal: Path
    before_findings: list[dict[str, Any]]
    commands: list[dict[str, Any]]


def prepare_acceptance(vault: Path, target_source: Path, historical_version: str) -> Prepared:
    """Check the exact baseline, add the fixture and legacy records, record the pre-upgrade check and install the target CLI."""
    installed_historical = (
        vault / ".brain-core" / "VERSION"
    ).read_text(encoding="utf-8").strip()
    if installed_historical != historical_version:
        raise AcceptanceFailure(
            "historical acceptance requires the declared exact baseline "
            f"{historical_version}, found {installed_historical}"
        )
    target_core, target_cli = _target_versions(target_source)
    preserved, stored_builtins = _prepare_upgrade_fixture(vault, target_source)
    inherited, terminal = _write_legacy_records(vault)
    commands: list[dict[str, Any]] = []

    before, receipt = _run_json(
        [
            sys.executable,
            str(vault / ".brain-core" / "scripts" / "check.py"),
            "--vault",
            str(vault),
            "--json",
        ],
        cwd=vault,
        accepted={0, 1, 2},
    )
    commands.append(receipt)
    before_findings = _findings(before)
    if not any(item.get("file") == "Designs/Inherited.md" for item in before_findings):
        raise AcceptanceFailure("controlled inherited finding was not present before upgrade")
    if any(item.get("file") == "Designs/+Deprecated/Legacy.md" for item in before_findings):
        raise AcceptanceFailure("terminal fixture was not valid under the historical check contract")

    cli_binary = shutil.which("brain")
    if cli_binary is None:
        raise AcceptanceFailure("historical baseline did not install the brain CLI")
    _, receipt = _run(
        [
            sys.executable,
            str(target_source / "cli" / "_distribution.py"),
            str(target_source),
            cli_binary,
            # The historical Brain is below the target's floor until the upgrade that follows.
            "--acknowledge-global-cli-cutover",
        ],
        cwd=vault,
    )
    commands.append(receipt)
    return Prepared(
        target_core, target_cli, preserved, stored_builtins, inherited, terminal,
        before_findings, commands,
    )


def require_upgraded_state(
    vault: Path,
    target_source: Path,
    historical_version: str,
    prepared: Prepared,
) -> dict[str, Any]:
    """Everything an upgraded vault and its machine must satisfy, whatever route the upgrade took.

    CLI version, migrated and preserved user state, runtime readiness, ledger
    coverage, the validation delta, first-call ``session.start``, canonical
    runtime cleanup, Doctor tidiness, the adapter's MCP gate and active-path
    isolation. Returns the result fields these checks establish.
    """
    commands = prepared.commands
    target_core = prepared.target_core
    cli_version, receipt = _run(["brain", "--version"], cwd=vault)
    commands.append(receipt)
    require_cli_version_line(cli_version.stdout, prepared.target_cli, "after the upgrade")

    _assert_migrated_user_state(vault, target_source, prepared.preserved, prepared.stored_builtins)

    upgrade_log = json.loads(
        (vault / ".brain" / "local" / "last-upgrade.json").read_text(encoding="utf-8")
    )
    if upgrade_log.get("runtime_readiness", {}).get("outcome") != "ok":
        raise AcceptanceFailure("upgrade did not record completed runtime readiness")
    require_candidate_install_source(vault, target_core)
    require_ledger_coverage(vault, target_source, historical_version, target_core)

    after, receipt = _run_json(
        [
            "brain",
            "vault",
            "check",
            "--vault",
            str(vault),
            "--request-json",
            "{}",
            "--json",
        ],
        cwd=vault,
    )
    commands.append(receipt)
    after_findings = _findings(after)
    delta = require_validation_delta(
        prepared.before_findings, after_findings, prepared.inherited, prepared.terminal,
    )

    session, receipt = _run_json(
        ["brain", "session", "start", "--request-json", "{}", "--json"],
        cwd=vault,
    )
    commands.append(receipt)
    require_first_session(session, target_core)
    skills, receipt = _run_json(
        ["brain", "skill", "list", "--request-json", "{}", "--json"],
        cwd=vault,
    )
    commands.append(receipt)
    require_user_skill(skills)

    dry_cleanup, receipt = _run_json(
        ["brain", "runtime", "remove-orphans", "--dry-run", "--json"],
        cwd=vault,
    )
    commands.append(receipt)
    _require_ok_envelope(dry_cleanup, "runtime.remove-orphans dry run")
    cleanup, receipt = _run_json(
        ["brain", "runtime", "remove-orphans", "--json"],
        cwd=vault,
    )
    commands.append(receipt)
    _require_ok_envelope(cleanup, "runtime.remove-orphans")

    doctor, receipt = _run_json(
        [
            "brain",
            "doctor",
            "--vault",
            str(vault),
            "--json",
        ],
        cwd=vault,
    )
    commands.append(receipt)
    doctor_result = _require_ok_envelope(doctor, "brain.doctor")
    if doctor_result.get("machine", {}).get("tidy") is not True:
        raise AcceptanceFailure("machine runtime state is not tidy after canonical cleanup")

    mcp = require_adapter_gate(target_adapter_gate(target_source, target_core, "mcp-read-only"), vault, commands,
                               version=target_core)
    if not mcp.get("tool_count"):
        raise AcceptanceFailure("MCP read-only health gate listed no tools")

    paths, receipt = _run_json(
        [sys.executable, "/usr/local/lib/brain-lab/active_path_probe.py"],
        cwd=vault,
    )
    commands.append(receipt)
    if paths.get("safe") is not True:
        raise AcceptanceFailure("active Brain paths contain host-state leakage")

    return {
        "historical_core_version": historical_version,
        "target_core_version": target_core,
        "target_cli_version": prepared.target_cli,
        "profiles_migrated": True,
        "bootstraps_migrated": True,
        "user_state_preserved": True,
        "retired_core_skills_absent": list(RETIRED_CORE_SKILLS),
        "validation": {
            "before_count": len(prepared.before_findings),
            "after_count": len(after_findings),
            "added": [list(item) for item in delta["added"]],
            "removed": [list(item) for item in delta["removed"]],
            "retained": [list(item) for item in delta["retained"]],
        },
        "first_session_ready": True,
        "runtime_tidy": True,
        "mcp_tool_count": mcp["tool_count"],
        "active_paths_safe": True,
        "commands": commands,
    }


def run_acceptance(
    vault: Path,
    target_source: Path,
    historical_version: str,
) -> dict[str, Any]:
    vault = vault.resolve()
    target_source = target_source.resolve()
    workspace = vault.parent / ACCEPTANCE_WORKSPACE_KEY
    # Bound before the pre-upgrade check, so its hub is part of the validation baseline.
    binding = bind_historical_workspace(vault, workspace, target_source)
    prepared = prepare_acceptance(vault, target_source, historical_version)
    target_core = prepared.target_core
    # The copied-in candidate source: the upgrade runs its own lifecycle in the selected-source child.
    upgrade_request = upgrade_request_for(target_source)
    commands = prepared.commands
    commands[:0] = binding
    below_floor = require_below_floor_recovery(vault, target_source, historical_version, prepared)

    portable_before_preview = _portable_manifest(vault)
    preview, receipt = _run_json(
        [
            "brain",
            "--vault",
            str(vault),
            "upgrade",
            "--request-json",
            upgrade_request,
            "--dry-run",
            "--json",
        ],
        cwd=vault,
    )
    commands.append(receipt)
    preview_result = _require_ok_envelope(preview, "brain.upgrade dry run")
    if preview.get("committed_effects") != []:
        raise AcceptanceFailure("brain.upgrade dry run reported committed effects")
    if preview_result.get("status") != "planned":
        raise AcceptanceFailure("brain.upgrade dry run did not return a planned result")
    if preview_result.get("old_version") != historical_version:
        raise AcceptanceFailure("brain.upgrade dry run selected the wrong historical version")
    if preview_result.get("new_version") != target_core:
        raise AcceptanceFailure("brain.upgrade dry run selected the wrong target version")
    preview_migrations = preview_result.get("migrations")
    if not isinstance(preview_migrations, list) or not REQUIRED_MIGRATION_RECORDS <= set(
        preview_migrations
    ):
        raise AcceptanceFailure("brain.upgrade dry run omitted required migration previews")
    if not all(
        isinstance(preview_result.get(field), int) and preview_result[field] > 0
        for field in ("files_modified", "files_removed")
    ):
        raise AcceptanceFailure("brain.upgrade dry run omitted Core replacement effects")
    if _portable_manifest(vault) != portable_before_preview:
        raise AcceptanceFailure("brain.upgrade dry run changed portable vault state")

    applied, receipt = _run_json(
        [
            "brain",
            "--vault",
            str(vault),
            "upgrade",
            "--request-json",
            upgrade_request,
            "--json",
        ],
        cwd=vault,
        timeout=1800,
    )
    commands.append(receipt)
    require_upgrade_applied(applied, vault, target_core)

    upgraded = require_upgraded_state(vault, target_source, historical_version, prepared)
    return {
        "schema": "brain-lab.historical-upgrade-acceptance/1",
        "upgrade_preview_no_portable_effects": True,
        "migration_records": sorted(REQUIRED_MIGRATION_RECORDS),
        **below_floor,
        **upgraded,
        **require_workspace_upgraded(vault, workspace, target_source, commands),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--target-source", required=True, type=Path)
    parser.add_argument("--historical-version", required=True)
    args = parser.parse_args()
    try:
        result = run_acceptance(
            args.vault,
            args.target_source,
            args.historical_version,
        )
    except (AcceptanceFailure, OSError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
