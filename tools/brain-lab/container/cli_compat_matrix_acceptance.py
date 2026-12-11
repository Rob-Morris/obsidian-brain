#!/usr/bin/env python3
"""Prove the candidate CLI against a Brain installed at one historical release, without upgrading it.

One row of the CLI compatibility matrix (``scenarios/cli-compat-matrix.json``,
rendered once per row by ``cli_compat_matrix.py``). The run's Brain and CLI
were installed from one released Core at or above the candidate CLI's
full-support floor. The row installs the candidate CLI from the copied-in
candidate source, proves the installed distribution is that source's, and
proves the install left the Brain untouched. It then runs launcher commands
(``--version``, ``version``, ``doctor``) and application commands (the
adapter's ``session`` gate with a continued page through ``result.read``,
``skill.list``, ``artefact.list`` and discovery's ``command.list``) through the
candidate CLI. Each must succeed with the released Core's structured results,
Doctor must report the Brain as fully supported, and after the install and
after every command the Brain's Core tree and receipts must be unchanged.
Nothing installs or upgrades the Brain, so no Brain install source is written.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from historical_upgrade_acceptance import (  # noqa: E402
    AcceptanceFailure,
    _require_ok_envelope,
    _run,
    _run_json,
    _target_versions,
    declared_distribution,
    doctor_brain_row,
    require_adapter_gate,
    require_cli_version_line,
    target_adapter_gate,
    target_cli_contract,
)
from tree_manifest import manifest as tree_manifest  # noqa: E402

# Brain receipts a CLI install must leave alone, beside the Core tree, relative to the vault.
BRAIN_RECEIPTS = (".brain-core/VERSION", ".brain/local/install-source.json")
# The most changed paths a failure names.
NAMED_CHANGES = 10


def brain_state(vault: Path) -> dict[str, Any]:
    """The Brain's Core tree (bytecode ignored, as the Lab's Core manifest does) and receipts."""
    core = {entry["path"]: (entry["kind"], entry["mode"], entry["sha256"], entry["link_target"])
            for entry in tree_manifest(vault, "core")["entries"]}
    receipts = {relative: (vault / relative).read_text(encoding="utf-8") if (vault / relative).is_file() else None
                for relative in BRAIN_RECEIPTS}
    return {"core": core, "receipts": receipts}


def require_brain_untouched(vault: Path, before: dict[str, Any], when: str) -> None:
    after = brain_state(vault)
    changed = sorted(path for path in before["core"].keys() | after["core"].keys()
                     if before["core"].get(path) != after["core"].get(path))
    changed = [f".brain-core/{path}" for path in changed]
    changed += [relative for relative in BRAIN_RECEIPTS if before["receipts"][relative] != after["receipts"][relative]]
    if changed:
        more = f" and {len(changed) - NAMED_CHANGES} more" if len(changed) > NAMED_CHANGES else ""
        raise AcceptanceFailure(f"the Brain changed {when}: {changed[:NAMED_CHANGES]}{more}")


def candidate_identity(candidate: Path, cli_version: str, core_version: str) -> str:
    """The distribution identity the candidate source installs as, computed by the candidate's installer."""
    target_cli_contract(candidate)  # puts the candidate's CLI on the import path
    import _distribution

    return _distribution._source_identity(candidate, cli_version, core_version)[0]


def require_candidate_installed(installed: dict[str, Any], binary: Path, identity: str,
                                target_cli: str, target_core: str) -> None:
    """The install reports the candidate's versions, and the bootloader now runs the candidate's distribution."""
    reported = (installed.get("cli_version"), installed.get("brain_core_version"))
    if reported != (target_cli, target_core):
        raise AcceptanceFailure(f"the CLI install reported {reported}, not the candidate's {(target_cli, target_core)}")
    root = installed.get("distribution_root")
    if not isinstance(root, str) or Path(root).name != identity:
        raise AcceptanceFailure(f"the CLI install placed {root!r}, not the candidate distribution {identity}")
    running = declared_distribution(binary)
    if running != identity:
        raise AcceptanceFailure(f"the installed CLI runs {running}, not the candidate distribution {identity}")


def require_version_report(envelope: dict[str, Any], target_cli: str, target_core: str, floor: str) -> None:
    result = _require_ok_envelope(envelope, "brain.version")
    reported = (result.get("cli_version"), result.get("distributed_with_core_version"),
                result.get("full_support_core_version"))
    if reported != (target_cli, target_core, floor):
        raise AcceptanceFailure(f"brain version reported {reported}, not the candidate's {(target_cli, target_core, floor)}")


def require_fully_supported(envelope: dict[str, Any], vault: Path, brain_version: str) -> None:
    """Doctor checks the Brain and reports it fully supported, with nothing to restore."""
    result = _require_ok_envelope(envelope, "brain.doctor")
    vault_section = result.get("vault") if isinstance(result.get("vault"), dict) else {}
    if (vault_section.get("state"), vault_section.get("vault_root")) != ("checked", str(vault)):
        raise AcceptanceFailure(f"brain doctor did not check the Brain: {vault_section.get('state')!r} "
                                f"{vault_section.get('message')!r}")
    row = doctor_brain_row(result, vault)
    observed = (row.get("core_version"), row.get("support"), row.get("newer_than_cli"), row.get("next_commands"))
    if observed != (brain_version, "full", False, []):
        raise AcceptanceFailure(f"brain doctor does not report Core {brain_version} as fully supported: {observed}")
    if result.get("healthy") is not True or result.get("exit_code") != 0:
        raise AcceptanceFailure(f"brain doctor is not healthy: machine {(result.get('machine') or {}).get('healthy')!r}, "
                                f"cli {result.get('cli')!r}")


def require_session(envelope: dict[str, Any], brain_version: str) -> tuple[str, str, int]:
    """``session.start`` selects the Brain's own Core and leaves a page to continue: its result, continuation, end."""
    result = _require_ok_envelope(envelope, "session.start")
    if result.get("brain_core_version") != brain_version:
        raise AcceptanceFailure(f"session.start selected Core {result.get('brain_core_version')!r}, not {brain_version}")
    delivery = envelope.get("delivery") if isinstance(envelope.get("delivery"), dict) else {}
    end = (result.get("content_range") or {}).get("end")
    if (delivery.get("has_more") is not True or not isinstance(delivery.get("continuation"), str)
            or not isinstance(delivery.get("result_id"), str) or not isinstance(end, int)):
        raise AcceptanceFailure("session.start did not deliver a first page with a continuation")
    if not isinstance(envelope.get("result_session_file"), str):
        raise AcceptanceFailure("session.start did not return its result session")
    return delivery["result_id"], delivery["continuation"], end


def require_next_page(envelope: dict[str, Any], start: int) -> None:
    """``result.read`` continues the session text where the first page ended."""
    if envelope.get("command") != "session.start":
        raise AcceptanceFailure(f"result.read returned {envelope.get('command')!r}, not the session.start result")
    result = _require_ok_envelope(envelope, "result.read")
    content_range = result.get("content_range") if isinstance(result.get("content_range"), dict) else {}
    if content_range.get("start") != start or not result.get("content"):
        raise AcceptanceFailure(f"result.read did not continue the session at {start}: {content_range!r}")


def require_listing(envelope: dict[str, Any], command: str, *, populated: bool) -> int:
    """A listing returns its items; ``populated`` when the Brain is known to hold some.

    A template Brain ships Core skills but no artefacts, so only ``skill.list`` must list something.
    """
    result = _require_ok_envelope(envelope, command)
    items = result.get("items")
    if not isinstance(items, list) or (populated and not items):
        raise AcceptanceFailure(f"{command} returned no items")
    return len(items)


def require_discovery(payload: dict[str, Any]) -> int:
    """Discovery composes the released Core's application catalogue with the candidate's launcher catalogue."""
    catalogues = payload.get("catalogues") if isinstance(payload.get("catalogues"), dict) else {}
    entries = payload.get("entries") if isinstance(payload.get("entries"), list) else []
    owners = {entry.get("owner") for entry in entries if isinstance(entry, dict)}
    if payload.get("schema") != "brain.local-command-list/2" or set(catalogues) != {"application", "launcher"}:
        raise AcceptanceFailure(f"command list did not compose both catalogues: {sorted(catalogues)}")
    if owners != {"application", "launcher"}:
        raise AcceptanceFailure(f"command list entries do not come from both catalogues: {sorted(map(str, owners))}")
    return len(entries)


def run_row(vault: Path, candidate: Path, brain_version: str) -> dict[str, Any]:
    vault, candidate = vault.resolve(), candidate.resolve()
    installed_core = (vault / ".brain-core" / "VERSION").read_text(encoding="utf-8").strip()
    if installed_core != brain_version:
        raise AcceptanceFailure(f"the row requires Core {brain_version}, found {installed_core}")
    target_core, target_cli = _target_versions(candidate)
    floor, core_support = target_cli_contract(candidate)
    if core_support(brain_version).value != "full":
        raise AcceptanceFailure(f"Core {brain_version} is below the candidate's full-support floor {floor}")
    identity = candidate_identity(candidate, target_cli, target_core)
    session_gate = target_adapter_gate(candidate, brain_version, "session")
    before = brain_state(vault)
    binary = shutil.which("brain")
    if binary is None:
        raise AcceptanceFailure("the release baseline did not install the brain CLI")
    binary = Path(binary)
    released_distribution = declared_distribution(binary)
    commands: list[dict[str, Any]] = []

    def run_json(label: str, argv: list[str], **options) -> dict[str, Any]:
        """Run one command and require the Brain unchanged after it, naming the command."""
        value, receipt = _run_json(argv, cwd=vault, **options)
        commands.append(receipt)
        require_brain_untouched(vault, before, f"after {label}")
        return value

    # Replace, never --when-needed: a release whose Core equals the candidate's would otherwise keep its own CLI.
    # No acknowledgement: a Brain at or above the floor must not need one.
    installed = run_json("the candidate CLI install",
                         [sys.executable, str(candidate / "cli" / "_distribution.py"), str(candidate), str(binary)])
    require_candidate_installed(installed, binary, identity, target_cli, target_core)

    version_text, receipt = _run(["brain", "--version"], cwd=vault)
    commands.append(receipt)
    require_brain_untouched(vault, before, "after brain --version")
    require_cli_version_line(version_text.stdout, target_cli, "after the candidate install")
    version = run_json("brain version", ["brain", "version", "--json"])
    require_version_report(version, target_cli, target_core, floor)
    doctor = run_json("brain doctor", ["brain", "--vault", str(vault), "doctor", "--json"],
                      accepted=frozenset(range(256)))
    require_fully_supported(doctor, vault, brain_version)

    # The adapter's own session gate: its command, expected Core and retry while a Brain owner restarts.
    session = require_adapter_gate(session_gate, vault, commands, version=brain_version)
    require_brain_untouched(vault, before, "after the session gate")
    result_id, continuation, end = require_session(session, brain_version)
    page = run_json("result.read", ["brain", "result", "read", "--vault", str(vault), "--result-session-file",
                     session["result_session_file"], "--request-json",
                     json.dumps({"result_id": result_id, "continuation": continuation}), "--json"])
    require_next_page(page, end)
    skill_count = require_listing(
        run_json("skill.list", ["brain", "skill", "list", "--vault", str(vault), "--request-json", "{}", "--json"]),
        "skill.list", populated=True)
    artefact_count = require_listing(
        run_json("artefact.list", ["brain", "artefact", "list", "--vault", str(vault),
                                   "--request-json", '{"page_size":5}', "--json"]),
        "artefact.list", populated=False)
    discovery = run_json("command list", ["brain", "command", "list", "--vault", str(vault), "--json"])
    command_count = require_discovery(discovery)
    return {
        "schema": "brain-lab.cli-compat-matrix-row/1",
        "brain_core_version": brain_version,
        "candidate_core_version": target_core,
        "candidate_cli_version": target_cli,
        "full_support_core_version": floor,
        "released_distribution": released_distribution,
        "candidate_distribution": identity,
        "brain_untouched": True,
        "core_paths_checked": len(before["core"]),
        "doctor_support": "full",
        "skill_count": skill_count,
        "artefact_page_count": artefact_count,
        "discovered_command_count": command_count,
        "commands": commands,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--candidate-source", required=True, type=Path)
    parser.add_argument("--brain-version", required=True)
    args = parser.parse_args()
    try:
        result = run_row(args.vault, args.candidate_source, args.brain_version)
    except (AcceptanceFailure, OSError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
