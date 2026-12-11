"""Typed effect-free owner for machine and optional Brain diagnosis."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import subprocess
from typing import ClassVar

from _version_contract import CLI_FULL_SUPPORT_CORE_VERSION, CoreSupport, core_support, version_tuple

from .context import LauncherContext
from .approvals import ApprovalTargetStatus
from .contracts import Ok, validate_command_id


class DoctorSeverity(str, Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class DoctorRegistryState(str, Enum):
    """The vault registry is current, or stale when rows point at non-Brains."""

    CURRENT = "current"
    STALE = "stale"


class DoctorVaultState(str, Enum):
    NOT_SCOPED = "not_scoped"
    UNAVAILABLE = "unavailable"
    # Below this CLI's full-support floor: none of the Brain's checks run, and next_commands recover it.
    RECOVERY_ONLY = "recovery_only"
    CHECKED = "checked"


def _validate_absolute(value: str, field: str) -> None:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f"{field} must be an absolute path")


def _validate_optional_text(value: str | None, field: str) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{field} must be non-empty when present")


@dataclass(frozen=True, slots=True)
class DoctorCliStatus:
    version: str
    binary: str
    binary_dir: str
    path_ok: bool
    launcher_python: str | None
    launcher_version: str | None
    launcher_probe_failed: bool
    mcp_bootstrap_available: bool = False
    mcp_bootstrap_message: str | None = None
    # The Brain Core this CLI bundles, which each Brain is compared with; None when its metadata cannot be read.
    bundled_core_version: str | None = None
    # Why the CLI's own version metadata cannot be read; it makes Doctor unhealthy.
    metadata_problem: str | None = None

    def __post_init__(self) -> None:
        if not self.version.strip():
            raise ValueError("Doctor CLI version must be non-empty")
        if self.bundled_core_version is not None and (
                self.metadata_problem is not None or version_tuple(self.bundled_core_version) is None):
            raise ValueError("Doctor CLI bundled Core must be a semantic version, and only when its metadata reads")
        _validate_optional_text(self.metadata_problem, "Doctor CLI metadata problem")
        _validate_absolute(self.binary, "Doctor CLI binary")
        _validate_absolute(self.binary_dir, "Doctor CLI binary directory")
        if self.launcher_python is not None:
            _validate_absolute(self.launcher_python, "Doctor launcher Python")
        _validate_optional_text(self.launcher_version, "Doctor launcher version")
        if not isinstance(self.path_ok, bool) or not isinstance(
            self.launcher_probe_failed,
            bool,
        ):
            raise ValueError("Doctor CLI health flags must be boolean")


@dataclass(frozen=True, slots=True)
class DoctorRegistryStatus:
    state: DoctorRegistryState
    path: str
    brains_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.state, DoctorRegistryState):
            raise ValueError("Doctor registry state must be closed and typed")
        _validate_absolute(self.path, "Doctor vault registry")
        if self.brains_count < 0:
            raise ValueError("Doctor registry Brain count cannot be negative")


@dataclass(frozen=True, slots=True)
class DoctorPathEntry:
    alias: str | None
    path: str
    # For a stale vault registry row: why it is stale, the one command that recovers it (None: none), and why in words.
    reason: str | None = None
    guidance: str | None = None
    explanation: str | None = None

    def __post_init__(self) -> None:
        _validate_optional_text(self.alias, "Doctor path alias")
        _validate_absolute(self.path, "Doctor path entry")
        _validate_optional_text(self.reason, "Doctor stale reason")
        _validate_optional_text(self.guidance, "Doctor stale guidance")
        _validate_optional_text(self.explanation, "Doctor stale explanation")


@dataclass(frozen=True, slots=True)
class DoctorRepairFinding:
    """A per-Brain finding and the repair family that owns it, if one does.

    ``check``, ``file`` and ``code`` carry the finding's own identity, so a
    finding without a repair family (``scope`` and ``command_id`` both
    ``None``) is still distinguishable from its neighbours. ``scope`` and
    ``command_id`` are always set or absent together: a scope the repair
    table does not name is a producer defect, not a finding without a family.
    """

    check: str
    scope: str | None
    message: str
    command_id: str | None
    file: str | None = None
    code: str | None = None

    def __post_init__(self) -> None:
        if not self.check.strip() or not self.message.strip():
            raise ValueError("Doctor repair findings require check and message")
        _validate_optional_text(self.scope, "Doctor repair scope")
        _validate_optional_text(self.file, "Doctor repair finding file")
        _validate_optional_text(self.code, "Doctor repair finding code")
        if (self.scope is None) != (self.command_id is None):
            raise ValueError("Doctor repair scope and command must be set or absent together")
        if self.command_id is not None:
            validate_command_id(self.command_id)


@dataclass(frozen=True, slots=True)
class DoctorBrainStatus:
    alias: str | None
    vault_root: str
    sources: tuple[str, ...]
    runtime_status: str
    runtime_message: str
    selected_runtime: str | None
    # None when the Brain's runtime contract cannot be read, so its runtime cannot be named.
    expected_runtime: str | None
    legacy_runtime_present: bool
    repair_findings: tuple[DoctorRepairFinding, ...]
    # The Brain's .brain-core/VERSION; None when it is not a readable semantic version.
    core_version: str | None
    # What this CLI offers the Brain; None when its version cannot be read.
    support: CoreSupport | None
    # The Brain's Core is newer than the Core this CLI bundles, so launcher work would apply older rules.
    newer_than_cli: bool
    # The commands that restore the CLI/Brain version invariant, in order; empty when it holds or none does.
    next_commands: tuple[str, ...]
    # Set exactly when the Brain's VERSION cannot be read: the cause and the manual fix, since no command recovers it.
    manual_fix: str | None

    def __post_init__(self) -> None:
        _validate_optional_text(self.alias, "Doctor Brain alias")
        _validate_absolute(self.vault_root, "Doctor Brain root")
        if not self.sources or any(not value.strip() for value in self.sources):
            raise ValueError("Doctor Brain sources must be non-empty")
        if len(self.sources) != len(set(self.sources)):
            raise ValueError("Doctor Brain sources must be unique")
        if not self.runtime_status.strip() or not self.runtime_message.strip():
            raise ValueError("Doctor Brain runtime status must be complete")
        if self.selected_runtime is not None:
            _validate_absolute(self.selected_runtime, "Doctor selected runtime")
        if self.expected_runtime is not None:
            _validate_absolute(self.expected_runtime, "Doctor expected runtime")
        if not isinstance(self.legacy_runtime_present, bool):
            raise ValueError("Doctor legacy-runtime state must be boolean")
        if any(
            not isinstance(finding, DoctorRepairFinding)
            for finding in self.repair_findings
        ):
            raise ValueError("Doctor Brain repair findings must be typed")
        if (self.core_version is None) != (self.support is None) or (
                self.support is not None and not isinstance(self.support, CoreSupport)):
            raise ValueError("Doctor Brain support must be typed and present exactly with its Core version")
        if (self.core_version is None) != (self.manual_fix is not None):
            raise ValueError("Doctor Brain manual fix belongs exactly to an unreadable Core version")
        _validate_optional_text(self.manual_fix, "Doctor Brain manual fix")
        if self.newer_than_cli and self.support is not CoreSupport.FULL:
            raise ValueError("a Brain newer than the CLI is above its full-support floor")
        violated = self.newer_than_cli or self.support in {CoreSupport.RECOVERY_ONLY, CoreSupport.NO_COMMAND_INTERFACE}
        if violated != bool(self.next_commands) or any(not command.strip() for command in self.next_commands):
            raise ValueError("Doctor Brain next commands must name exactly the fix for a version violation")


@dataclass(frozen=True, slots=True)
class DoctorMachineCounts:
    brains: int
    repair_findings: int
    stale_vault_registry_entries: int
    unregistered_brains: int
    runtimes: int
    orphan_candidates: int

    def __post_init__(self) -> None:
        if any(
            value < 0
            for value in (
                self.brains,
                self.repair_findings,
                self.stale_vault_registry_entries,
                self.unregistered_brains,
                self.runtimes,
                self.orphan_candidates,
            )
        ):
            raise ValueError("Doctor machine counts cannot be negative")


@dataclass(frozen=True, slots=True)
class DoctorHeavyProcess:
    pid: int
    footprint_bytes: int
    command: str

    def __post_init__(self) -> None:
        if self.pid <= 0 or self.footprint_bytes < 0 or not self.command:
            raise ValueError("Doctor heavy process must have a pid, footprint and command")


@dataclass(frozen=True, slots=True)
class DoctorMemoryStatus:
    """Advisory physical footprint of live Brain runtime processes."""

    process_count: int
    measured_count: int
    total_bytes: int
    process_warn_bytes: int
    total_warn_bytes: int
    total_over_threshold: bool
    heavy_processes: tuple[DoctorHeavyProcess, ...]

    def __post_init__(self) -> None:
        if min(self.process_count, self.measured_count, self.total_bytes) < 0:
            raise ValueError("Doctor memory counts cannot be negative")
        if self.measured_count > self.process_count:
            raise ValueError("Doctor memory cannot measure more processes than are live")
        if any(not isinstance(item, DoctorHeavyProcess) for item in self.heavy_processes):
            raise ValueError("Doctor heavy processes must be typed")
        if any(item.footprint_bytes <= self.process_warn_bytes for item in self.heavy_processes):
            raise ValueError("Doctor heavy processes must exceed the per-process threshold")
        if self.total_over_threshold != (self.total_bytes > self.total_warn_bytes):
            raise ValueError("Doctor memory total flag must agree with the threshold")


@dataclass(frozen=True, slots=True)
class DoctorMcpRegistration:
    path: str
    state: str
    client: str | None
    scope: str | None
    message: str | None
    action: str


@dataclass(frozen=True, slots=True)
class DoctorMachineStatus:
    healthy: bool
    tidy: bool
    live_process_scan_available: bool
    venvs_root: str
    registry: DoctorRegistryStatus
    counts: DoctorMachineCounts
    stale_vault_registry_entries: tuple[DoctorPathEntry, ...]
    unregistered_brains: tuple[str, ...]
    brains: tuple[DoctorBrainStatus, ...]
    orphan_runtime_pythons: tuple[str, ...]
    memory: DoctorMemoryStatus | None
    mcp_registrations: tuple[DoctorMcpRegistration, ...] = ()
    registration_coverage_complete: bool = True
    # Registered Brain roots and linked folders absent on this machine: reported, never unhealthy.
    unreachable_locations: tuple[DoctorPathEntry, ...] = ()
    # Brains whose own runtime contract cannot be read (guidance: the upgrade command); they pause orphan detection.
    unreadable_runtime_contracts: tuple[DoctorPathEntry, ...] = ()

    def __post_init__(self) -> None:
        if self.memory is not None and not isinstance(self.memory, DoctorMemoryStatus):
            raise ValueError("Doctor machine memory must be typed")
        if any(
            not isinstance(value, bool)
            for value in (
                self.healthy,
                self.tidy,
                self.live_process_scan_available,
            )
        ):
            raise ValueError("Doctor machine health flags must be boolean")
        _validate_absolute(self.venvs_root, "Doctor central runtime root")
        if not isinstance(self.registry, DoctorRegistryStatus) or not isinstance(
            self.counts,
            DoctorMachineCounts,
        ):
            raise ValueError("Doctor vault registry status and counts must be typed")
        typed_collections = (
            (self.stale_vault_registry_entries, DoctorPathEntry),
            (self.brains, DoctorBrainStatus),
            (self.unreachable_locations, DoctorPathEntry),
            (self.unreadable_runtime_contracts, DoctorPathEntry),
        )
        if any(
            not isinstance(item, expected)
            for values, expected in typed_collections
            for item in values
        ):
            raise ValueError("Doctor machine collections must be typed")
        for path in self.unregistered_brains:
            _validate_absolute(path, "Doctor unregistered Brain")
        for path in self.orphan_runtime_pythons:
            _validate_absolute(path, "Doctor orphan runtime")
        if self.orphan_runtime_pythons != tuple(sorted(set(self.orphan_runtime_pythons))):
            raise ValueError("Doctor orphan runtimes must be sorted and unique")
        if (
            self.counts.brains != len(self.brains)
            or self.counts.stale_vault_registry_entries
            != len(self.stale_vault_registry_entries)
            or self.counts.unregistered_brains != len(self.unregistered_brains)
            or self.counts.orphan_candidates != len(self.orphan_runtime_pythons)
        ):
            raise ValueError("Doctor machine counts must agree with projected rows")
        if (self.registry.state is DoctorRegistryState.STALE) != bool(self.stale_vault_registry_entries):
            raise ValueError("Doctor registry state must agree with the stale vault registry rows")
        if self.healthy and any(brain.next_commands or brain.manual_fix for brain in self.brains):
            raise ValueError("a machine with a Brain outside the CLI's supported range is unhealthy")


@dataclass(frozen=True, slots=True)
class DoctorVaultSummary:
    errors: int
    warnings: int
    info: int

    def __post_init__(self) -> None:
        if min(self.errors, self.warnings, self.info) < 0:
            raise ValueError("Doctor vault counts cannot be negative")


@dataclass(frozen=True, slots=True)
class DoctorVaultFinding:
    check: str
    severity: DoctorSeverity
    file: str | None
    message: str
    repair_command_id: str | None

    def __post_init__(self) -> None:
        if not self.check.strip() or not self.message.strip():
            raise ValueError("Doctor vault findings require check and message")
        _validate_optional_text(self.file, "Doctor finding file")
        if not isinstance(self.severity, DoctorSeverity):
            raise ValueError("Doctor finding severity must be closed and typed")
        if self.repair_command_id is not None:
            validate_command_id(self.repair_command_id)


@dataclass(frozen=True, slots=True)
class DoctorVaultStatus:
    state: DoctorVaultState
    vault_root: str | None
    exit_code: int
    message: str | None
    summary: DoctorVaultSummary | None
    findings: tuple[DoctorVaultFinding, ...]
    # For a recovery-only Brain: the upgrade's dry run, which diagnoses it, then the upgrade, which fixes it.
    next_commands: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.state, DoctorVaultState) or self.exit_code < 0:
            raise ValueError("Doctor vault state and exit code must be valid")
        if self.vault_root is not None:
            _validate_absolute(self.vault_root, "Doctor vault root")
        _validate_optional_text(self.message, "Doctor vault message")
        if (self.state is DoctorVaultState.RECOVERY_ONLY) != bool(self.next_commands):
            raise ValueError("only a recovery-only Doctor vault names its recovery commands")
        if self.state is DoctorVaultState.NOT_SCOPED:
            if self.vault_root is not None or self.summary is not None or self.findings:
                raise ValueError("unscoped Doctor vault cannot carry vault results")
        elif self.state in {DoctorVaultState.UNAVAILABLE, DoctorVaultState.RECOVERY_ONLY}:
            if self.vault_root is None or self.message is None or self.summary is not None or self.findings:
                raise ValueError("an unchecked Doctor vault requires root and message, and carries no results")
            if self.exit_code < 1:
                raise ValueError("an unchecked Doctor vault is unhealthy")
        elif self.vault_root is None or self.summary is None or self.message is not None:
            raise ValueError("checked Doctor vault requires root and summary")
        if any(not isinstance(finding, DoctorVaultFinding) for finding in self.findings):
            raise ValueError("Doctor vault findings must be typed")


@dataclass(frozen=True, slots=True)
class BrainDoctorPayload:
    healthy: bool
    exit_code: int
    cli: DoctorCliStatus
    machine: DoctorMachineStatus
    vault: DoctorVaultStatus
    approvals: tuple[ApprovalTargetStatus, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.healthy, bool) or self.exit_code < 0:
            raise ValueError("brain.doctor health and exit code must be valid")
        if self.healthy != (self.exit_code == 0):
            raise ValueError("brain.doctor health must agree with exit code")
        if not isinstance(self.cli, DoctorCliStatus) or not isinstance(
            self.machine,
            DoctorMachineStatus,
        ) or not isinstance(self.vault, DoctorVaultStatus):
            raise ValueError("brain.doctor nested results must be typed")


@dataclass(frozen=True, slots=True)
class BrainDoctorRequest:
    COMMAND_ID: ClassVar[str] = "brain.doctor"
    # 4: a selected Brain below the CLI's full-support floor is recovery_only and none of its checks run; each
    #    discovered Brain reports its Core version, support and newer_than_cli, with the next_commands
    #    that restore the version invariant (or a manual_fix for an unreadable VERSION), and any violation
    #    makes the machine unhealthy. The CLI section reports its bundled Core or its metadata problem.
    COMMAND_VERSION: ClassVar[int] = 4
    RESULT_TYPE: ClassVar[type] = BrainDoctorPayload

    actionable: bool = False
    severity: DoctorSeverity | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.actionable, bool):
            raise ValueError("brain.doctor actionable must be boolean")
        if self.severity is not None and not isinstance(self.severity, DoctorSeverity):
            raise ValueError("brain.doctor severity must be closed and typed")


def _repair_finding(raw: dict) -> DoctorRepairFinding:
    """A per-Brain finding from the bundled Core: its family comes from the same table, so none is tolerated unknown."""
    from _repair_common import family_for_finding

    family = family_for_finding(raw)
    scope = family.scope if family is not None else None
    command_id = family.command_id if family is not None else None
    return DoctorRepairFinding(raw["check"], scope, raw["message"], command_id, raw.get("file"), raw.get("code"))


def _registry_status(raw: dict) -> DoctorRegistryStatus:
    state = DoctorRegistryState.STALE if raw["stale"] else DoctorRegistryState.CURRENT
    return DoctorRegistryStatus(state, raw["path"], raw["brains_count"])


def _brain_selector(alias: str | None, vault_root: str | Path) -> dict:
    """How Doctor's commands select one Brain: its registry ID when it has one, else its path."""
    return {"brain": alias} if alias else {"vault": str(vault_root)}


def _unreadable_version(vault_root: Path) -> str:
    """Why a Brain whose VERSION cannot be read cannot be judged, and its manual fix: the upgrade refuses it."""
    return (f"{vault_root / '.brain-core' / 'VERSION'} is not a readable Brain Core version, so this CLI cannot judge "
            "the Brain's support. No command recovers it: restore that file from a backup, or repair its permissions.")


def _recovery_commands(selector: dict) -> tuple[str, ...]:
    """A below-floor Brain's recovery: the upgrade's dry run diagnoses it, the upgrade fixes it."""
    from _bootstrap.recovery_commands import brain_command

    return brain_command("upgrade", "--dry-run", **selector), brain_command("upgrade", **selector)


def _brain_status(item: dict, bundled_core: str | None) -> DoctorBrainStatus:
    """One discovered Brain; with ``bundled_core`` None (the CLI's metadata is unreadable) none is judged newer."""
    from _bootstrap.recovery_commands import refresh_with_core_command
    from _local_cli.runtime import declared_core_version

    root = Path(item["path"])
    version = declared_core_version(root)
    support = core_support(version) if version is not None else None
    newer = version is not None and bundled_core is not None and version_tuple(version) > version_tuple(bundled_core)
    selector = _brain_selector(item.get("alias"), root)
    if support in {CoreSupport.RECOVERY_ONLY, CoreSupport.NO_COMMAND_INTERFACE}:
        next_commands = _recovery_commands(selector)
    elif newer:
        # The Brain's own release re-applies its Core and brings a CLI that bundles it.
        next_commands = (refresh_with_core_command(selector, {"version": version}),)
    else:
        next_commands = ()
    return DoctorBrainStatus(
        item.get("alias"),
        item["path"],
        tuple(item["sources"]),
        item["runtime"]["status"],
        item["runtime"]["message"],
        item["runtime"]["selected_runtime"],
        item["runtime"]["expected_runtime"],
        item["runtime"]["legacy_runtime_present"],
        tuple(_repair_finding(finding) for finding in item["repair_findings"]),
        version,
        support,
        newer,
        next_commands,
        _unreadable_version(root) if version is None else None,
    )


def _machine_status(raw: dict, bundled_core: str | None) -> DoctorMachineStatus:
    counts = raw["counts"]
    brains = tuple(_brain_status(item, bundled_core) for item in raw["brains"])
    return DoctorMachineStatus(
        raw["healthy"] and not any(brain.next_commands or brain.manual_fix for brain in brains),
        raw["tidy"],
        raw["live_process_scan_available"],
        raw["venvs_root"],
        _registry_status(raw["registry"]),
        DoctorMachineCounts(
            counts["brains"],
            counts["repair_findings"],
            counts["stale_registry_entries"],
            counts["unregistered_brains"],
            counts["runtimes"],
            counts["orphan_candidates"],
        ),
        tuple(
            DoctorPathEntry(item["alias"], item["path"], item.get("reason"), item.get("guidance"),
                            item.get("explanation"))
            for item in raw["stale_registry_entries"]
        ),
        tuple(raw["unregistered_brains"]),
        brains,
        tuple(
            sorted(
                item["python"]
                for item in raw["runtimes"]
                if item["orphan_candidate"]
            )
        ),
        _memory_status(raw.get("memory")),
        tuple(DoctorMcpRegistration(item["path"], item["state"], item.get("client"), item.get("scope"), item.get("message"), item["action"])
              for item in raw.get("mcp_registrations", {}).get("registrations", [])),
        raw.get("registration_coverage_complete", True),
        tuple(DoctorPathEntry(item["label"], item["path"]) for item in raw.get("unreachable_locations", ())),
        tuple(DoctorPathEntry(item["label"], item["path"], guidance=item["guidance"])
              for item in raw.get("unreadable_runtime_contracts", ())),
    )


def _memory_status(raw: dict | None) -> DoctorMemoryStatus | None:
    if raw is None:
        return None
    return DoctorMemoryStatus(
        raw["process_count"],
        raw["measured_count"],
        raw["total_bytes"],
        raw["process_warn_bytes"],
        raw["total_warn_bytes"],
        raw["total_over_threshold"],
        tuple(
            DoctorHeavyProcess(item["pid"], item["footprint_bytes"], item["command"])
            for item in raw["heavy_processes"]
        ),
    )


def _vault_finding(raw: dict) -> DoctorVaultFinding:
    # The target's own vault.check names its repair command.
    repair = raw.get("repair")
    return DoctorVaultFinding(
        raw["check"],
        DoctorSeverity(raw["severity"]),
        raw["file"],
        raw["message"],
        repair["command_id"] if repair is not None else None,
    )


def _vault_status(raw: dict) -> DoctorVaultStatus:
    if not raw["in_scope"]:
        return DoctorVaultStatus(
            DoctorVaultState.NOT_SCOPED,
            None,
            raw["exit_code"],
            raw["message"],
            None,
            (),
        )
    if not raw["available"]:
        return DoctorVaultStatus(
            DoctorVaultState.UNAVAILABLE,
            raw["vault_root"],
            raw["exit_code"],
            raw["message"],
            None,
            (),
        )
    result = raw["result"]
    summary = result["summary"]
    return DoctorVaultStatus(
        DoctorVaultState.CHECKED,
        raw["vault_root"],
        raw["exit_code"],
        None,
        DoctorVaultSummary(summary["errors"], summary["warnings"], summary["info"]),
        tuple(_vault_finding(finding) for finding in result["findings"]),
    )


def _check_envelope(vault_root: Path, result: dict, *, actionable: bool) -> dict:
    """Project a vault.check payload onto the check envelope Doctor renders."""
    from _common import join_argv
    from _repair_common import REPAIR_SCOPES, build_catalogue_command

    findings = []
    for item in result["findings"]:
        finding = {
            "check": item["check"],
            "severity": item["severity"],
            "file": item.get("file"),
            "message": item["message"],
        }
        if item.get("code") is not None:
            finding["code"] = item["code"]
        if actionable and item.get("fix"):
            finding["fix"] = item["fix"]
        repair = item.get("repair")
        if isinstance(repair, dict):
            family = REPAIR_SCOPES.get(repair["scope"])
            noun, verb = repair["command_id"].split(".", 1)
            finding["repair"] = {
                "scope": repair["scope"],
                "description": repair["description"],
                "command_id": repair["command_id"],
                "command": (
                    build_catalogue_command(vault_root, family)
                    if family is not None and family.command_id == repair["command_id"]
                    else join_argv(["brain", "--vault", str(vault_root), noun, verb])
                ),
            }
        findings.append(finding)
    return {
        "summary": {"errors": result["errors"], "warnings": result["warnings"], "info": result["info"]},
        "findings": findings,
    }


def run_vault_check(vault_root: Path, *, actionable: bool, severity: str | None):
    """Run a fully supported target Brain's own ``vault.check`` through its ``command.py``."""
    import json
    import time

    from _common._venv import ROLE_CLI, run_managed
    from _local_cli.execution import application_process_diagnostic, retained_source, validate_application_envelope
    from _local_cli.runtime import SelectedBrain, command_python
    from .doctor_results import complete_check_result

    selected = SelectedBrain(vault_root, None, "doctor")
    if selected.support is not CoreSupport.FULL:
        raise ValueError("Doctor runs vault.check only for a Brain at or above the CLI's full-support floor")
    payload = {"actionable": actionable}
    if severity is not None:
        payload["severity"] = severity
    prefix = [
        str(command_python(selected, "portable")),
        str(selected.command_script),
    ]
    deadline = time.monotonic() + 120

    def invoke(command, arguments, session_file=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("vault.check and result recovery exceeded 120 seconds")
        argv = [*prefix, *command.split("."), "--request-json", json.dumps(arguments, separators=(",", ":")),
                "--vault", str(vault_root), "--json"]
        if session_file is not None:
            argv.extend(("--result-session-file", session_file))
        try:
            completed = run_managed(argv, role=ROLE_CLI, capture_output=True, text=True,
                                    timeout=remaining, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("vault.check and result recovery exceeded 120 seconds") from exc
        try:
            frame = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("vault.check did not produce valid JSON output" +
                               application_process_diagnostic(completed.returncode, completed.stderr)) from exc
        validate_application_envelope(frame, command, completed.returncode,
                                      result_id=arguments.get("result_id"))
        if frame["status"] != "ok":
            raise RuntimeError("vault.check result unavailable; run brain vault check --json for recovery guidance")
        return frame

    envelope = invoke("vault.check", payload)

    def read(arguments):
        session_file = envelope.get("result_session_file")
        if not isinstance(session_file, str) or not session_file:
            raise ValueError("vault.check result session unavailable; run brain vault check --json again")
        return retained_source(invoke("result.read", arguments, session_file), envelope)

    result = complete_check_result(envelope, read)
    try:
        return _check_envelope(vault_root, result, actionable=actionable)
    except (KeyError, TypeError) as exc:
        raise ValueError("vault.check recovery returned unsupported finding fields") from exc


def _unsupported_vault(vault_root: Path, selector: dict) -> DoctorVaultStatus | None:
    """The vault section for a Brain whose checks Doctor must not run, or ``None`` for a fully supported one.

    The section reads only the Brain's ``.brain-core/VERSION``: below the floor
    it names the recovery, which runs from this CLI's own Core, and starts
    nothing from the Brain.
    """
    from _local_cli.runtime import declared_core_version

    version = declared_core_version(vault_root)
    if version is None:
        return DoctorVaultStatus(DoctorVaultState.UNAVAILABLE, str(vault_root), 1,
                                 f"{_unreadable_version(vault_root)} Doctor runs none of its checks.", None, ())
    if core_support(version) is CoreSupport.FULL:
        return None
    dry_run, upgrade = _recovery_commands(selector)
    message = (f"Brain Core {version} is below this CLI's full-support floor (Core {CLI_FULL_SUPPORT_CORE_VERSION}), "
               f"so the Brain is recovery-only and Doctor runs none of its checks. Diagnose its upgrade with `{dry_run}`, "
               f"then upgrade it with `{upgrade}`.")
    return DoctorVaultStatus(DoctorVaultState.RECOVERY_ONLY, str(vault_root), 1, message, None, (), (dry_run, upgrade))


def _bundled_core(context: LauncherContext) -> tuple[str | None, str | None]:
    """The Brain Core this CLI bundles, or why its version metadata cannot be read."""
    from .version import read_cli_version_facts

    try:
        facts = read_cli_version_facts(context.distribution_root or Path(__file__).resolve().parents[2])
    except ValueError as exc:
        return None, (f"{exc}; no Brain can be judged newer than this CLI until the brain CLI is reinstalled")
    return facts.distributed_with_core_version, None


def execute_doctor(context: LauncherContext, request: BrainDoctorRequest):
    import doctor
    from . import mcp as mcp_owner

    try:
        mcp_owner._verify_stable_launcher(context)
        bootstrap_available, bootstrap_message = True, None
    except (OSError, RuntimeError, ValueError) as exc:
        bootstrap_available, bootstrap_message = False, str(exc)

    launcher_python = (
        str(context.launcher_python) if context.launcher_python is not None else None
    )
    # The vault section follows the launcher's Brain selection; with none, Doctor is machine-wide.
    current_vault = (
        str(context.current_vault) if context.current_vault is not None else None
    )
    cli = doctor.collect_cli_diagnosis(
        binary_path=str(context.cli_binary),
        cli_version=context.cli_version,
        launcher_python=launcher_python,
    )
    machine = doctor.doctor_machine.collect_machine_summary(
        current_vault=current_vault,
        launcher_python=launcher_python,
        measure_memory=True,
        cli_binary=str(context.cli_binary),
    )
    vault = None
    if context.current_vault is not None:
        selected = context.current_vault.resolve()
        alias = next((item.get("alias") for item in machine["brains"] if Path(item["path"]).resolve() == selected), None)
        vault = _unsupported_vault(context.current_vault, _brain_selector(alias, context.current_vault))
    if vault is None:
        vault = _vault_status(doctor.collect_vault_diagnosis(
            current_vault=current_vault,
            actionable=request.actionable,
            severity=request.severity.value if request.severity is not None else None,
            vault_check_runner=run_vault_check,
        ))
    exit_code = doctor.overall_exit_code(cli=cli, machine=machine, vault={
        "in_scope": vault.state is not DoctorVaultState.NOT_SCOPED,
        "available": vault.state is DoctorVaultState.CHECKED,
        "exit_code": vault.exit_code,
    })
    from .approval_management import inspect_registered
    approvals = inspect_registered(context)
    if any(item.state not in {"current", "not_managed", "unreachable"} for item in approvals):
        exit_code = max(exit_code, 1)
    if not bootstrap_available and any(
        item.get("scope") == "user" and item.get("state") != "absent"
        for item in machine.get("mcp_registrations", {}).get("registrations", [])
    ):
        machine["healthy"] = False
        exit_code = max(exit_code, 1)
    bundled_core, metadata_problem = _bundled_core(context)
    machine_status = _machine_status(machine, bundled_core)
    if not machine_status.healthy or metadata_problem is not None:
        exit_code = max(exit_code, 1)
    return Ok(
        request.COMMAND_ID,
        request.COMMAND_VERSION,
        BrainDoctorPayload(
            exit_code == 0,
            exit_code,
            DoctorCliStatus(
                cli["version"],
                cli["binary"],
                cli["binary_dir"],
                cli["path_ok"],
                cli["launcher_python"],
                cli["launcher_version"],
                cli["launcher_probe_failed"],
                bootstrap_available,
                bootstrap_message,
                bundled_core,
                metadata_problem,
            ),
            machine_status,
            vault,
            approvals,
        ),
    )


def doctor_owner():
    from .owners import LauncherOwner

    return LauncherOwner(
        BrainDoctorRequest,
        BrainDoctorPayload,
        "_launcher.doctor:doctor",
        execute_doctor,
    )
