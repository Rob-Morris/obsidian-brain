"""Checked installation of the versioned machine-global CLI distribution."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import TYPE_CHECKING
import uuid

from _version_contract import (
    COMMAND_INTERFACE_CORE_VERSION, ENFORCED_FLOOR_REPORT_VERSION, SEMVER_PATTERN, SEMVER_RE, SourceVersions,
    parse_source_versions, parse_version_contract, version_tuple,
)

if TYPE_CHECKING:
    from _launcher.cutover import CutoverPreflight


MANIFEST_NAME = ".brain-cli-distribution.json"
SOURCE_ENTRIES = (
    "cli",
    "src/brain-core",
    "template-vault",
    "install.sh",
    "install.ps1",
)


class DistributionInstallError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        rollback_verified: bool,
        recovery_paths: tuple[Path, ...] = (),
    ) -> None:
        super().__init__(message)
        self.rollback_verified = rollback_verified
        self.recovery_paths = recovery_paths


@dataclass(frozen=True, slots=True)
class InstalledDistribution:
    cli_binary: Path
    distribution_root: Path
    cli_version: str
    brain_core_version: str
    manifest_fingerprint: str
    cleanup_recovery_paths: tuple[Path, ...] = ()


def distribution_cutover_commit(installed: InstalledDistribution | None) -> dict[str, object]:
    """Project one applied refresh into the shared cutover contract; None is a kept CLI."""

    if installed is None:
        return {"status": "preserved", "message": "The shared Brain CLI was preserved."}
    return {
        "status": "committed",
        "cli_binary": str(installed.cli_binary),
        "distribution_root": str(installed.distribution_root),
        "manifest_fingerprint": installed.manifest_fingerprint,
        "cleanup_recovery_paths": [
            str(path) for path in installed.cleanup_recovery_paths
        ],
    }


def source_versions(source_root: Path) -> SourceVersions:
    """Read the canonical CLI/Core pair from one complete source tree."""

    source = source_root.resolve()
    bootloaders = (source / "cli" / "brain", source / "cli" / "brain.cmd")
    try:
        declarations = [path.read_text(encoding="utf-8") for path in bootloaders]
        brain_core_version = (source / "src" / "brain-core" / "VERSION").read_text(
            encoding="utf-8"
        )
    except OSError as exc:
        raise ValueError(f"CLI source version declarations are unreadable: {exc}") from exc
    return parse_source_versions(
        core=brain_core_version,
        unix_cli=declarations[0],
        windows_cli=declarations[1],
    )


def install_from_source(source_root: Path, cli_binary: Path, *, bootstrap_python: Path | None = None) -> InstalledDistribution:
    source = source_root.resolve()
    try:
        versions = source_versions(source)
    except ValueError as exc:
        raise DistributionInstallError(str(exc), rollback_verified=True) from exc
    return install_distribution(
        source,
        cli_binary,
        cli_version=versions.cli_version,
        expected_brain_core_version=versions.brain_core_version,
        bootstrap_python=bootstrap_python,
    )


def install_distribution(
    source_root: Path,
    cli_binary: Path,
    *,
    cli_version: str,
    expected_brain_core_version: str,
    bootstrap_python: Path | None = None,
    failpoint=None,
) -> InstalledDistribution:
    """Serialise CLI capability replacement with native MCP registration mutations."""
    from _bootstrap.mcp_registration import registration_lock
    from _launcher.approval_lifecycle import distribution_cutover

    with registration_lock(Path.home()):
        return distribution_cutover(source_root, cli_binary, lambda: _install_distribution(
            source_root, cli_binary, cli_version=cli_version,
            expected_brain_core_version=expected_brain_core_version,
            bootstrap_python=bootstrap_python, failpoint=failpoint,
        ))


def _install_distribution(
    source_root: Path,
    cli_binary: Path,
    *,
    cli_version: str,
    expected_brain_core_version: str,
    bootstrap_python: Path | None,
    failpoint,
) -> InstalledDistribution:
    """Stage, validate and atomically replace one CLI binary/distribution pair."""

    source = source_root.resolve()
    binary = Path(os.path.abspath(cli_binary.expanduser()))
    _validate_source(source, cli_version, expected_brain_core_version)
    from _bootstrap.mcp_registration import require_launcher_capability

    try:
        require_launcher_capability(binary, supports_stdio=(source / "cli/_mcp_stdio.py").is_file())
        base_python = validate_bootstrap_python(bootstrap_python)
    except (OSError, ValueError, RuntimeError) as exc:
        # Refused before anything was staged: a known no-effect outcome.
        raise DistributionInstallError(
            f"CLI distribution install refused before any change: {exc}", rollback_verified=True
        ) from exc
    if binary.is_symlink():
        raise DistributionInstallError(
            "CLI binary cannot be a symlink", rollback_verified=True
        )
    identity, source_fingerprint = _source_identity(source, cli_version, expected_brain_core_version)
    distribution = _distribution_path(binary, identity)
    parent = distribution.parent
    parent.mkdir(parents=True, exist_ok=True)
    binary.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    stage = parent / f".{cli_version}.{token}.stage"
    backup = parent / f".{cli_version}.{token}.backup"
    binary_stage = binary.parent / f".{binary.name}.{token}.stage"
    binary_backup = binary.parent / f".{binary.name}.{token}.backup"
    old_distribution_fingerprint = _installed_fingerprint(distribution)
    old_binary = _file_fingerprint(binary)
    distribution_cutover_started = False
    binary_cutover_started = False
    new_distribution_fingerprint = None
    new_binary_fingerprint = None
    try:
        _copy_distribution(source, stage)
        receipt = source / ".brain-source-receipt.json"
        if receipt.is_file():
            from _acquisition import verify_acquired
            if (source / ".git").exists():
                verify_acquired(source)
            else:
                verify_distribution(source)
            shutil.copy2(receipt, stage / receipt.name)
        (stage / ".bootstrap-python").write_text(str(base_python) + "\n", encoding="utf-8")
        manifest = _write_manifest(
            stage,
            cli_version=cli_version,
            brain_core_version=expected_brain_core_version,
            source_identity=identity,
            source_fingerprint=source_fingerprint,
        )
        _fire(failpoint, "after_stage")
        _validate_staged(stage, manifest)
        new_distribution_fingerprint = str(manifest["fingerprint"])
        source_binary = _source_bootloader(source, binary)
        binary_stage.write_bytes(_render_bootloader(source_binary, identity))
        os.chmod(binary_stage, 0o755)
        new_binary_fingerprint = _file_fingerprint(binary_stage)
        _fire(failpoint, "after_cli_stage")
        distribution_cutover_started = True
        if distribution.exists():
            os.replace(distribution, backup)
        os.replace(stage, distribution)
        _fire(failpoint, "after_distribution_replace")
        binary_cutover_started = True
        if binary.exists():
            os.replace(binary, binary_backup)
        os.replace(binary_stage, binary)
        _fire(failpoint, "after_cli_replace")
        _verify_pair(
            distribution,
            binary,
            manifest,
            source_binary,
            identity,
        )
        _fire(failpoint, "after_verify")
    except BaseException as exc:
        rollback_verified, recovery_paths = _rollback(
            distribution=distribution,
            distribution_backup=backup,
            distribution_cutover_started=distribution_cutover_started,
            expected_distribution_fingerprint=old_distribution_fingerprint,
            replacement_distribution_fingerprint=new_distribution_fingerprint,
            binary=binary,
            binary_backup=binary_backup,
            binary_cutover_started=binary_cutover_started,
            expected_binary_fingerprint=old_binary,
            replacement_binary_fingerprint=new_binary_fingerprint,
            failpoint=failpoint,
        )
        cleanup_failures = []
        if rollback_verified:
            for name, path, cleanup in (
                ("cleanup_staged_distribution", stage, _remove_tree),
                ("cleanup_staged_cli", binary_stage, _remove_file),
            ):
                try:
                    cleanup(path)
                except BaseException as cleanup_exc:
                    cleanup_failures.append(f"{name}: {cleanup_exc}")
                    if path.exists() or path.is_symlink():
                        recovery_paths = (*recovery_paths, path)
        else:
            recovery_paths = tuple(
                path
                for path in (*recovery_paths, stage, binary_stage)
                if path.exists() or path.is_symlink()
            )
        recovery_paths = tuple(dict.fromkeys(recovery_paths))
        error = DistributionInstallError(
            f"CLI distribution install failed: {exc}",
            rollback_verified=rollback_verified,
            recovery_paths=recovery_paths,
        )
        for failure in cleanup_failures:
            error.add_note(failure)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            exc.rollback_verified = rollback_verified
            exc.recovery_paths = recovery_paths
            exc.add_note(str(error))
            for failure in cleanup_failures:
                exc.add_note(failure)
            raise
        raise error from exc
    cleanup_recovery_paths = []
    for name, path, cleanup in (
        ("cleanup_old_distribution", backup, _remove_tree),
        ("cleanup_old_cli", binary_backup, _remove_file),
    ):
        try:
            _fire(failpoint, name)
            cleanup(path)
        except BaseException:
            if path.exists() or path.is_symlink():
                cleanup_recovery_paths.append(path)
    return InstalledDistribution(
        binary,
        distribution,
        cli_version,
        expected_brain_core_version,
        manifest["fingerprint"],
        tuple(cleanup_recovery_paths),
    )



def _source_identity(source: Path, cli_version: str, core_version: str) -> tuple[str, str]:
    # This excludes machine-local bootstrap state and the installed manifest.
    entries = {}
    for entry in SOURCE_ENTRIES:
        root = source / entry
        paths = [root, *root.rglob("*")] if root.is_dir() else [root]
        for path in paths:
            relative = path.relative_to(source)
            if any(part == "__pycache__" or part.endswith((".pyc", ".pyo", ".DS_Store")) for part in relative.parts):
                continue
            if path.is_symlink():
                entries[relative.as_posix()] = "symlink:" + os.readlink(path)
            elif path.is_file():
                entries[relative.as_posix()] = "sha256:" + _sha256(path)
    receipt = source / ".brain-source-receipt.json"
    if receipt.is_file():
        entries[receipt.name] = "sha256:" + _sha256(receipt)
    fingerprint = _manifest_fingerprint(entries)
    return f"{cli_version}-{core_version}-{fingerprint.removeprefix('sha256:')}", fingerprint


def _render_bootloader(path: Path, identity: str) -> bytes:
    content = path.read_bytes()
    marker = b'BRAIN_DISTRIBUTION_ID=source' if path.suffix == ".cmd" else b'BRAIN_DISTRIBUTION_ID="source"'
    replacement = f'BRAIN_DISTRIBUTION_ID={identity}'.encode() if path.suffix == ".cmd" else f'BRAIN_DISTRIBUTION_ID="{identity}"'.encode()
    if content.count(marker) != 1:
        raise ValueError("CLI bootloader must declare one distribution identity marker")
    return content.replace(marker, replacement)


class CliState(Enum):
    ABSENT = "absent"
    DAMAGED = "damaged"
    UNREADABLE = "unreadable"
    HEALTHY = "healthy"


@dataclass(frozen=True, slots=True)
class InstalledCli:
    """What the installed CLI reports about itself.

    A healthy CLI's ``distributed_with_core_version`` is None when it predates
    version reports (CLI 1.x); it counts as older than any source.
    ``full_support_core_version`` is the floor it enforces, None when it reports
    none or an advisory one. ``reason`` says why an unreadable CLI could not be read.
    """

    state: CliState
    cli_version: str | None = None
    distributed_with_core_version: str | None = None
    full_support_core_version: str | None = None
    reason: str | None = None


class CliPolicy(Enum):
    PRESERVE = "preserve"  # refresh only when needed
    REPLACE = "replace"    # refresh even at the same version
    SKIP = "skip"          # never change the CLI; report what it leaves

    @classmethod
    def from_flags(cls, *, skip: bool, replace: bool) -> CliPolicy:
        """The policy a route's skip and replace requests name; they conflict."""
        if skip and replace:
            raise ValueError("skip_cli cannot be combined with replace_cli")
        return cls.SKIP if skip else cls.REPLACE if replace else cls.PRESERVE


class RefreshDecision(Enum):
    INSTALL = "install"
    REPAIR = "repair"
    REFRESH = "refresh"
    REPLACE = "replace"
    CURRENT = "current"
    SKIPPED = "skipped"
    NOT_INSTALLED = "not_installed"  # no CLI is installed and this route installs none unasked


_CHANGES_CLI = frozenset({
    RefreshDecision.INSTALL, RefreshDecision.REPAIR, RefreshDecision.REFRESH, RefreshDecision.REPLACE,
})
# The standalone installer's exit status when a refresh is refused before any change.
EXIT_REFRESH_REFUSED = 3


class CliRefreshRefused(ValueError):
    """A refresh that would break an invariant, refused before any change."""


@dataclass(frozen=True, slots=True)
class SourceInterfaceContract:
    brain_core_version: str
    cli_version: str
    interface_epoch: int
    proxy_protocol: int
    full_support_core_version: str


@dataclass(frozen=True, slots=True)
class CliRefreshPlan:
    """A checked decision about the shared CLI, made before any change.

    ``preflight`` is the whole-registry preflight when the plan changes the CLI,
    the selected-Brain preflight when it keeps the CLI for a selected Brain
    without a skip request, the inventory of every registered Brain when it
    keeps the CLI for a multi-Brain run, and None otherwise, including a plan
    that was only decided.
    """

    source_root: Path
    cli_binary: Path
    decision: RefreshDecision
    installed: InstalledCli
    preflight: CutoverPreflight | None
    warnings: tuple[str, ...]
    bootstrap_python: Path | None = None

    @property
    def changes_cli(self) -> bool:
        return self.decision in _CHANGES_CLI

    def report(self) -> CutoverPreflight:
        """The preflight, or for a plan that ran none, a report that classifies no registered Brain."""
        if self.preflight is not None:
            return self.preflight
        return unchecked_report(self.source_root, self.installed)


@dataclass(frozen=True, slots=True)
class CliRefreshRequest:
    """What a route asks of the shared CLI. Deciding and preparing it change nothing.

    An absent CLI is installed only when ``install_missing``: an upgrade
    refreshes the CLI it finds and installs one only on an explicit replace.
    ``select_below_source`` is a multi-Brain run's selection, every registered
    Brain below the source, in place of ``selected_vault``.
    """

    source_root: Path
    cli_binary: Path
    policy: CliPolicy
    selected_vault: Path | None = None
    acknowledge_global_cli_cutover: bool = False
    excluded_stale_brain_ids: tuple[str, ...] = ()
    bootstrap_python: Path | None = None
    install_missing: bool = True
    select_below_source: bool = False

    def decide(self) -> CliRefreshPlan:
        """Probe the installed CLI and decide, without a preflight: for a run that installs nothing.

        ``CliRefreshRefused`` for an unreadable CLI or a backward replacement,
        ``ValueError`` for an unreadable source contract.
        """
        source = self.source_root.resolve()
        binary = self.cli_binary.expanduser().absolute()
        core_version = source_interface_contract(source).brain_core_version
        installed = _observe(binary)
        decision = _decide(installed, core_version, self.policy, install_missing=self.install_missing)
        warnings = _installed_warnings(installed, decision, core_version, binary)
        return CliRefreshPlan(source, binary, decision, installed, None, warnings, self.bootstrap_python)

    def prepare(self) -> CliRefreshPlan:
        """Decide, then preflight: the plan a run that may install the refresh carries.

        A refresh runs the whole-registry preflight. A kept CLI runs the
        selected Brain's preflight, unless the CLI was skipped: a skipped CLI
        is only probed, for the warning about what it leaves. A multi-Brain
        run always classifies the whole registry, to find its Brains; when it
        keeps the CLI that inventory refuses nothing for the CLI's sake.
        Refusals raise before any change: ``CutoverPreflightError`` from the
        preflight, ``CliRefreshRefused`` from the decision, ``ValueError``
        otherwise.
        """
        from _launcher.cutover import PreflightScope, preflight

        decided = self.decide()
        changes = decided.changes_cli
        if changes and decided.cli_binary.is_symlink():
            # The install replaces the binary in place and refuses a symlink, so refuse before any change.
            raise CliRefreshRefused(
                f"the shared Brain CLI at {decided.cli_binary} is a symlink to "
                f"{os.path.realpath(decided.cli_binary)}; refresh the CLI at its real path, or leave it "
                "unchanged with skip_cli (--skip-cli)")
        # A skipped or missing CLI is only probed: nothing changes, so nothing needs a preflight.
        if not changes and not self.select_below_source and (
                self.selected_vault is None or self.policy is CliPolicy.SKIP
                or decided.decision is RefreshDecision.NOT_INSTALLED):
            return decided
        contract = source_interface_contract(decided.source_root)
        installed = decided.installed
        scope = (PreflightScope.REGISTRY if changes
                 else PreflightScope.INVENTORY if self.select_below_source else PreflightScope.SELECTED)
        # A kept CLI keeps its own floor for the Brains a multi-Brain run leaves alone.
        floor = installed_floor(installed) if scope is PreflightScope.INVENTORY else contract.full_support_core_version
        report = preflight(
            scope=scope,
            selected_vault=self.selected_vault,
            source_brain_core_version=contract.brain_core_version,
            old_cli_version=installed_cli_identity(installed),
            new_cli_version=contract.cli_version if changes else installed_cli_identity(installed),
            interface_epoch=contract.interface_epoch,
            proxy_protocol=contract.proxy_protocol,
            acknowledge_global_cli_cutover=self.acknowledge_global_cli_cutover,
            excluded_stale_brain_ids=self.excluded_stale_brain_ids,
            previous_full_support_core_version=installed_floor(installed),
            full_support_core_version=floor,
            select_below_source=self.select_below_source,
        )
        return replace(decided, preflight=report, warnings=decided.warnings + report.registry_warnings)


def run_brain_preflight(plan: CliRefreshPlan, vault: Path) -> CutoverPreflight:
    """One Brain's preflight in a multi-Brain run that applied ``plan`` before upgrading any Brain.

    The Brain is checked as if it were upgraded alone beside the CLI ``plan``
    leaves, which no longer changes: a refreshed or current CLI preflights
    only that Brain, and a skipped or missing one checks nothing, as a
    single-Brain upgrade does. A dry run reports the same, from the plan.
    """
    from _launcher.cutover import PreflightScope, preflight

    if plan.decision in {RefreshDecision.SKIPPED, RefreshDecision.NOT_INSTALLED}:
        return unchecked_report(plan.source_root, plan.installed)
    contract = source_interface_contract(plan.source_root)
    identity = contract.cli_version if plan.changes_cli else installed_cli_identity(plan.installed)
    return preflight(
        scope=PreflightScope.SELECTED,
        selected_vault=vault,
        source_brain_core_version=contract.brain_core_version,
        old_cli_version=identity,
        new_cli_version=identity,
        interface_epoch=contract.interface_epoch,
        proxy_protocol=contract.proxy_protocol,
        acknowledge_global_cli_cutover=False,
        excluded_stale_brain_ids=(),
        previous_full_support_core_version=(
            contract.full_support_core_version if plan.changes_cli else installed_floor(plan.installed)),
        full_support_core_version=contract.full_support_core_version,
    )


def enforced_floor(plan: CliRefreshPlan) -> str:
    """The full-support floor the shared CLI enforces once ``plan`` is applied."""
    if plan.changes_cli:
        return source_interface_contract(plan.source_root).full_support_core_version
    return installed_floor(plan.installed)


def kept_cli(request: CliRefreshRequest) -> tuple[CliRefreshPlan | None, str | None]:
    """For a run that installs nothing because its Core is already current: the refresh it leaves, unpreflighted.

    A skipped CLI is judged as if refreshed when needed, so a CLI left behind
    is reported once, with the one run that refreshes it. Returns the plan, or
    None and why the CLI could not be checked.
    """
    judged = replace(request, policy=CliPolicy.PRESERVE) if request.policy is CliPolicy.SKIP else request
    try:
        return judged.decide(), None
    except ValueError as exc:
        return None, str(exc)


def refuse_ambiguous_refresh(plan: CliRefreshPlan) -> None:
    """Refuse a refresh of one installed CLI while another is installed: it would stay behind, stale."""
    if not plan.changes_cli:
        return
    from _bootstrap.machine_cli import other_cli_installations

    others = other_cli_installations(plan.cli_binary)
    if others:
        raise CliRefreshRefused(
            f"multiple global Brain CLI installations exist ({plan.cli_binary}, "
            + ", ".join(str(path) for path in others)
            + "); retain exactly one before refreshing it, or leave it unchanged with skip_cli (--skip-cli)")


def unchecked_report(source_root: Path, installed: InstalledCli) -> CutoverPreflight:
    """The report for a run that changes no CLI and checks no registry, from the source's contract."""
    from _launcher.cutover import unchecked

    contract = source_interface_contract(source_root)
    return unchecked(
        source_brain_core_version=contract.brain_core_version,
        cli_version=installed_cli_identity(installed),
        interface_epoch=contract.interface_epoch,
        proxy_protocol=contract.proxy_protocol,
        previous_full_support_core_version=installed_floor(installed),
        full_support_core_version=contract.full_support_core_version,
    )


def source_interface_contract(source_root: Path) -> SourceInterfaceContract:
    """Read the contract a source tree's CLI distribution would install."""

    source = source_root.resolve()
    versions = source_versions(source)
    core = source / "src" / "brain-core"
    catalogue = json.loads((core / "command-catalogue.json").read_text(encoding="utf-8"))
    epoch = catalogue.get("interface_epoch")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1:
        raise ValueError("source command catalogue has an invalid interface epoch")
    protocol = re.search(
        r"^PROXY_PROTOCOL = ([0-9]+)$",
        (core / "brain_mcp" / "_interface_protocol.py").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if protocol is None:
        raise ValueError("source proxy protocol declaration is invalid")
    floor = parse_version_contract(
        core=versions.brain_core_version,
        version_contract=(source / "cli" / "_version_contract.py").read_text(encoding="utf-8"),
    ).full_support_core_version
    if floor is None:
        raise ValueError("source CLI full-support floor declaration is invalid")
    return SourceInterfaceContract(
        versions.brain_core_version, versions.cli_version, epoch, int(protocol.group(1)), floor
    )


def probe_cli(cli_binary: Path) -> InstalledCli:
    """Ask the installed CLI what it is, without changing it.

    Absence and structural launcher damage are honest states. Anything else
    that is not a readable version report (permission errors, timeouts,
    operation errors) raises ``ValueError`` naming why.
    """
    binary = cli_binary.expanduser().absolute()
    if not (binary.exists() or binary.is_symlink()):
        return InstalledCli(CliState.ABSENT)
    try:
        result = subprocess.run([str(binary), "version", "--json"], cwd=binary.parent,
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"the installed CLI at {binary} could not be run: {exc}") from exc
    if result.returncode == 4 and "is missing or incomplete" in result.stderr:
        return InstalledCli(CliState.DAMAGED)
    if result.returncode != 0:
        raise ValueError(f"the installed CLI at {binary} could not be read: version --json exited "
                         f"{result.returncode}; {result.stderr.strip()}")
    try:
        return _version_report(result.stdout)
    except ValueError as exc:
        raise ValueError(f"the installed CLI at {binary} could not be read: {exc}") from exc


_LEGACY_VERSION_LINE = re.compile(rf"^brain ({SEMVER_PATTERN})$")


def _version_report(stdout: str) -> InstalledCli:
    legacy = _LEGACY_VERSION_LINE.fullmatch(stdout.strip())
    if legacy is not None:
        # CLI 1.x answers every version request with one line and reports no bundled Core.
        return InstalledCli(CliState.HEALTHY, legacy.group(1))
    try:
        envelope = json.loads(stdout)
    except ValueError as exc:
        raise ValueError("its version report is not JSON") from exc
    if not isinstance(envelope, dict) or envelope.get("command") != "brain.version" or envelope.get("status") != "ok":
        raise ValueError("its version report is not a successful brain.version result")
    report = envelope.get("result")
    command_version = envelope.get("command_version")
    if not isinstance(report, dict) or not isinstance(command_version, int):
        raise ValueError("its version report has no result or command version")
    cli_version = report.get("cli_version")
    core_version = report.get("distributed_with_core_version")
    if not all(isinstance(value, str) and SEMVER_RE.fullmatch(value) for value in (cli_version, core_version)):
        raise ValueError("its version report does not name its CLI and bundled Core versions")
    floor = report.get("full_support_core_version")
    enforced = (
        command_version >= ENFORCED_FLOOR_REPORT_VERSION and isinstance(floor, str) and SEMVER_RE.fullmatch(floor)
    )
    return InstalledCli(CliState.HEALTHY, cli_version, core_version, floor if enforced else None)


def _observe(binary: Path) -> InstalledCli:
    try:
        return probe_cli(binary)
    except ValueError as exc:
        return InstalledCli(CliState.UNREADABLE, reason=str(exc))


def installed_cli_identity(installed: InstalledCli) -> str:
    """The installed CLI's version for the preflight, or the sentinel for none or an unreadable one."""
    from _launcher.cutover import UNINSTALLED_CLI, UNKNOWN_CLI

    if installed.state is CliState.ABSENT:
        return UNINSTALLED_CLI
    return installed.cli_version or UNKNOWN_CLI


def installed_floor(installed: InstalledCli) -> str:
    """The floor the installed CLI enforced; an advisory, unknown or absent one is the command-interface boundary."""
    return installed.full_support_core_version or COMMAND_INTERFACE_CORE_VERSION


def prepare_cli_refresh(
    source_root: Path,
    cli_binary: Path,
    *,
    policy: CliPolicy,
    selected_vault: Path | None = None,
    acknowledge_global_cli_cutover: bool = False,
    excluded_stale_brain_ids: tuple[str, ...] = (),
    bootstrap_python: Path | None = None,
    install_missing: bool = True,
) -> CliRefreshPlan:
    """Probe the installed CLI, decide whether to refresh it, and preflight the result.

    This is the one refresh decision every install and upgrade route makes; it
    changes nothing. A refresh moves only forward: the CLI is refreshed when its
    bundled Core is older than the source's, on request, when it is
    structurally damaged, or when it is absent and ``install_missing``. See
    ``CliRefreshRequest.prepare`` for the preflight and the refusals.
    """
    return CliRefreshRequest(
        source_root, cli_binary, policy, selected_vault, acknowledge_global_cli_cutover,
        excluded_stale_brain_ids, bootstrap_python, install_missing,
    ).prepare()


def apply_cli_refresh(plan: CliRefreshPlan) -> InstalledDistribution | None:
    """Install the planned distribution; a plan that keeps the CLI changes nothing."""
    if not plan.changes_cli:
        return None
    return install_from_source(plan.source_root, plan.cli_binary, bootstrap_python=plan.bootstrap_python)


def _decide(installed: InstalledCli, core_version: str, policy: CliPolicy, *,
            install_missing: bool = True) -> RefreshDecision:
    if policy is CliPolicy.SKIP:
        return RefreshDecision.SKIPPED
    if policy is CliPolicy.REPLACE:
        if installed.state is CliState.HEALTHY and _newer(installed, core_version):
            raise CliRefreshRefused(
                f"the installed CLI bundles Brain Core {installed.distributed_with_core_version}, newer than this "
                f"source's {core_version}; a refresh only moves forward, so use a source at or above "
                f"{installed.distributed_with_core_version}"
            )
        return RefreshDecision.REPLACE
    if installed.state is CliState.ABSENT:
        return RefreshDecision.INSTALL if install_missing else RefreshDecision.NOT_INSTALLED
    if installed.state is CliState.DAMAGED:
        return RefreshDecision.REPAIR
    if installed.state is CliState.UNREADABLE:
        # An unreadable CLI never authorises replacement; only an explicit request does.
        raise CliRefreshRefused(
            "Existing CLI was preserved; inspect or explicitly replace it (replace_cli, --replace-cli), "
            f"or leave it unchanged (skip_cli, --skip-cli): {installed.reason}")
    return RefreshDecision.REFRESH if _behind(installed, core_version) else RefreshDecision.CURRENT


def _behind(installed: InstalledCli, core_version: str) -> bool:
    bundled = installed.distributed_with_core_version
    return bundled is None or version_tuple(bundled) < version_tuple(core_version)


def _newer(installed: InstalledCli, core_version: str) -> bool:
    bundled = installed.distributed_with_core_version
    return bundled is not None and version_tuple(bundled) > version_tuple(core_version)


def _installed_warnings(installed: InstalledCli, decision: RefreshDecision, core_version: str,
                        binary: Path) -> tuple[str, ...]:
    """What a plan must report about the CLI it acts on or leaves, so nothing drifts silently."""
    if decision is RefreshDecision.REPLACE and installed.state is CliState.UNREADABLE:
        return (f"replacing a CLI that could not be read: {installed.reason}",)
    if decision is not RefreshDecision.SKIPPED:
        return ()
    left = f"The shared Brain CLI at {binary} was not refreshed"
    remedy = "Rerun without skip_cli (--skip-cli) to refresh it."
    if installed.state is CliState.UNREADABLE:
        return (f"{left} and could not be checked: {installed.reason}",)
    if installed.state is CliState.DAMAGED:
        return (f"{left} and is damaged: its distribution is missing or incomplete. {remedy}",)
    if installed.state is CliState.HEALTHY and _behind(installed, core_version):
        bundled = installed.distributed_with_core_version or "an unreported Core"
        return (f"{left}; it bundles Brain Core {bundled}, older than {core_version}, and applies older "
                f"Brain rules until it is refreshed. {remedy}",)
    return ()


def validate_bootstrap_python(python: Path | None = None) -> Path:
    """Admit an absolute base interpreter independently of rotating Brain environments."""
    candidate = python or Path(getattr(sys, "_base_executable", sys.executable))
    if not candidate.is_absolute():
        raise ValueError("Bootstrap Python must be an absolute path")
    candidate = candidate.resolve(strict=True)
    from _common._venv import run_managed
    result = run_managed(
        [str(candidate), "-I", "-c", "import sys; print(sys.prefix == sys.base_prefix); raise SystemExit(sys.version_info < (3, 12))"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if result.returncode or result.stdout.strip() != "True" or "venvs" in candidate.parts and ".brain" in candidate.parts:
        raise ValueError("Bootstrap Python must be Python 3.12+ outside managed dependency environments")
    return candidate


def verify_installed_distribution(binary: Path) -> tuple[Path, dict[str, object]]:
    """Resolve the actual installed bootloader's bundle and verify their pair."""
    if binary.is_symlink():
        raise ValueError("Installed CLI bootloader cannot be a symlink; reinstall the CLI explicitly")
    text = binary.read_text(encoding="utf-8")
    matches = re.findall(r'^(?:set ")?BRAIN_DISTRIBUTION_ID="?([a-zA-Z0-9._-]+)"?$', text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Installed CLI bundle identity is missing or ambiguous; reinstall the CLI explicitly")
    root = _distribution_path(binary, matches[0])
    manifest = verify_distribution(root)
    source = _source_bootloader(root, binary)
    _verify_pair(root, binary, manifest, source, matches[0])
    return root, manifest


def verify_distribution(root: Path) -> dict[str, object]:
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"CLI distribution manifest is unreadable: {exc}") from exc
    _validate_staged(root, manifest)
    return manifest


def _distribution_path(binary: Path, cli_version: str) -> Path:
    if binary.parent.name != "bin":
        raise DistributionInstallError(
            "CLI binary must be installed below a bin directory",
            rollback_verified=True,
        )
    return binary.parent.parent / "lib" / "brain-cli" / cli_version


def _validate_source(source: Path, cli_version: str, brain_core_version: str) -> None:
    for entry in SOURCE_ENTRIES:
        if not (source / entry).exists():
            raise DistributionInstallError(
                f"CLI distribution source is missing {entry}",
                rollback_verified=True,
            )
    try:
        versions = source_versions(source)
    except ValueError as exc:
        raise DistributionInstallError(str(exc), rollback_verified=True) from exc
    if versions.cli_version != cli_version:
        raise DistributionInstallError(
            "CLI bootloader version does not match the requested distribution",
            rollback_verified=True,
        )
    if versions.brain_core_version != brain_core_version:
        raise DistributionInstallError(
            "Brain Core source version does not match the requested distribution",
            rollback_verified=True,
        )


def _source_bootloader(source: Path, binary: Path) -> Path:
    return source / "cli" / ("brain.cmd" if binary.suffix.casefold() == ".cmd" else "brain")


def _copy_distribution(source: Path, stage: Path) -> None:
    stage.mkdir(mode=0o755)
    for entry in SOURCE_ENTRIES:
        origin = source / entry
        destination = stage / entry
        destination.parent.mkdir(parents=True, exist_ok=True)
        if origin.is_dir() and not origin.is_symlink():
            shutil.copytree(
                origin,
                destination,
                symlinks=True,
                ignore=_ignored_distribution_entries,
            )
        elif origin.is_symlink():
            destination.symlink_to(os.readlink(origin))
        else:
            shutil.copy2(origin, destination)


def _write_manifest(
    root: Path,
    *,
    cli_version: str,
    brain_core_version: str,
    source_identity: str,
    source_fingerprint: str,
) -> dict[str, object]:
    entries = _tree_entries(root)
    fingerprint = _manifest_fingerprint(entries)
    manifest = {
        "schema": "brain.cli-distribution/1",
        "cli_version": cli_version,
        "brain_core_version": brain_core_version,
        "source_identity": source_identity,
        "source_fingerprint": source_fingerprint,
        "entries": entries,
        "fingerprint": fingerprint,
    }
    (root / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    return manifest


def _ignored_distribution_entries(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name == "__pycache__" or name.endswith((".pyc", ".pyo", ".DS_Store"))
    }


def _validate_staged(root: Path, manifest: dict[str, object]) -> None:
    if manifest.get("schema") != "brain.cli-distribution/1":
        raise ValueError("CLI distribution manifest schema is unsupported")
    entries = manifest.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("CLI distribution manifest entries are invalid")
    actual = _tree_entries(root)
    if actual != entries:
        raise ValueError("CLI distribution files do not match their manifest")
    if manifest.get("fingerprint") != _manifest_fingerprint(actual):
        raise ValueError("CLI distribution manifest fingerprint is invalid")
    identity, fingerprint = _source_identity(root, str(manifest.get("cli_version")), str(manifest.get("brain_core_version")))
    if manifest.get("source_identity") != identity or manifest.get("source_fingerprint") != fingerprint:
        raise ValueError("CLI distribution source identity is invalid")


def _verify_pair(
    distribution: Path,
    binary: Path,
    manifest: dict[str, object],
    source_binary: Path,
    identity: str,
) -> None:
    _validate_staged(distribution, manifest)
    if binary.read_bytes() != _render_bootloader(source_binary, identity):
        raise ValueError("installed CLI binary does not match the distribution")
    if sys.platform == "win32":
        if binary.suffix.casefold() != ".cmd":
            raise ValueError("installed Windows CLI binary must use the .cmd bootloader")
    elif stat.S_IMODE(binary.stat().st_mode) != 0o755:
        raise ValueError("installed CLI binary is not executable")


def _tree_entries(root: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative == MANIFEST_NAME:
            continue
        if path.is_symlink():
            entries[relative] = "symlink:" + os.readlink(path)
        elif path.is_file():
            entries[relative] = "sha256:" + _sha256(path)
        elif path.is_dir():
            entries[relative + "/"] = "directory"
        else:
            raise ValueError(f"unsupported CLI distribution entry: {relative}")
    return entries


def _manifest_fingerprint(entries: dict[str, str]) -> str:
    encoded = json.dumps(entries, separators=(",", ":"), sort_keys=True).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _installed_fingerprint(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        return str(verify_distribution(path)["fingerprint"])
    except ValueError:
        return "raw-sha256:" + _raw_tree_fingerprint(path)


def _raw_tree_fingerprint(root: Path) -> str:
    entries = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            entries[relative] = "symlink:" + os.readlink(path)
        elif path.is_file():
            entries[relative] = "sha256:" + _sha256(path)
        elif path.is_dir():
            entries[relative + "/"] = "directory"
    return hashlib.sha256(
        json.dumps(entries, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _file_fingerprint(path: Path) -> str | None:
    return "sha256:" + _sha256(path) if path.is_file() else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rollback(
    *,
    distribution: Path,
    distribution_backup: Path,
    distribution_cutover_started: bool,
    expected_distribution_fingerprint: str | None,
    replacement_distribution_fingerprint: str | None,
    binary: Path,
    binary_backup: Path,
    binary_cutover_started: bool,
    expected_binary_fingerprint: str | None,
    replacement_binary_fingerprint: str | None,
    failpoint=None,
) -> tuple[bool, tuple[Path, ...]]:
    errors = []
    recovery_paths: list[Path] = []

    def restore_target(
        *,
        name: str,
        target: Path,
        backup_path: Path,
        started: bool,
        expected_fingerprint: str | None,
        replacement_fingerprint: str | None,
        fingerprint,
        remove,
        remove_name: str,
        restore_name: str,
    ) -> None:
        if not started and not backup_path.exists():
            return
        try:
            current = fingerprint(target)
            if current == expected_fingerprint:
                if backup_path.exists():
                    _fire(failpoint, remove_name)
                    remove(backup_path)
                return
            if backup_path.exists():
                if fingerprint(backup_path) != expected_fingerprint:
                    raise OSError("backup does not match the recorded original state")
                _fire(failpoint, remove_name)
                remove(target)
                _fire(failpoint, restore_name)
                os.replace(backup_path, target)
                return
            if expected_fingerprint is None and current == replacement_fingerprint:
                _fire(failpoint, remove_name)
                remove(target)
                return
            raise OSError(
                "target differs from the recorded original and no verified backup can restore it"
            )
        except BaseException as exc:
            try:
                restored = fingerprint(target) == expected_fingerprint
                backup_survives = backup_path.exists() or backup_path.is_symlink()
            except BaseException:
                restored = False
                backup_survives = True
            if restored and not backup_survives:
                return
            errors.append(f"{name}: {exc}")
            for path in (target, backup_path):
                if path.exists() or path.is_symlink():
                    recovery_paths.append(path)

    restore_target(
        name="rollback_cli",
        target=binary,
        backup_path=binary_backup,
        started=binary_cutover_started,
        expected_fingerprint=expected_binary_fingerprint,
        replacement_fingerprint=replacement_binary_fingerprint,
        fingerprint=_file_fingerprint,
        remove=_remove_file,
        remove_name="rollback_remove_new_cli",
        restore_name="rollback_restore_old_cli",
    )
    restore_target(
        name="rollback_distribution",
        target=distribution,
        backup_path=distribution_backup,
        started=distribution_cutover_started,
        expected_fingerprint=expected_distribution_fingerprint,
        replacement_fingerprint=replacement_distribution_fingerprint,
        fingerprint=_installed_fingerprint,
        remove=_remove_tree,
        remove_name="rollback_remove_new_distribution",
        restore_name="rollback_restore_old_distribution",
    )
    def verify_target(name: str, path: Path, fingerprint, expected) -> bool:
        try:
            return fingerprint(path) == expected
        except BaseException as exc:
            errors.append(f"{name}: {exc}")
            if path.exists() or path.is_symlink():
                recovery_paths.append(path)
            return False

    distribution_verified = verify_target(
        "verify_restored_distribution",
        distribution,
        _installed_fingerprint,
        expected_distribution_fingerprint,
    )
    binary_verified = verify_target(
        "verify_restored_cli",
        binary,
        _file_fingerprint,
        expected_binary_fingerprint,
    )
    verified = not errors and distribution_verified and binary_verified
    recovery_paths.extend(
        path
        for path in (distribution_backup, binary_backup)
        if path.exists() or path.is_symlink()
    )
    return verified, tuple(dict.fromkeys(recovery_paths))


def _remove_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"refusing to recursively remove unsafe path: {path}")
    shutil.rmtree(path)


def _remove_file(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _fire(failpoint, name: str) -> None:
    if failpoint is not None:
        failpoint(name)


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src/brain-core/scripts"))
    parser = argparse.ArgumentParser()
    parser.add_argument("source_root", type=Path)
    parser.add_argument("cli_binary", type=Path)
    parser.add_argument("--bootstrap-python", type=Path, help="Absolute Python 3.12+ base interpreter for non-interactive MCP startup")
    parser.add_argument("--when-needed", action="store_true",
                        help="Refresh the installed CLI only when it is absent, damaged or bundles an older Brain Core")
    parser.add_argument("--acknowledge-global-cli-cutover", action="store_true",
                        help="Acknowledge every registered Brain a floor-raising refresh leaves recovery-only.")
    parser.add_argument("--exclude-stale-brain", action="append", default=[], metavar="BRAIN_ID",
                        help="Explicitly exclude one stale or unreadable registry entry from a floor-raising refresh.")
    args = parser.parse_args(argv)
    from _launcher.cutover import CutoverPreflightError

    try:
        plan = prepare_cli_refresh(
            args.source_root, args.cli_binary,
            policy=CliPolicy.PRESERVE if args.when_needed else CliPolicy.REPLACE,
            acknowledge_global_cli_cutover=args.acknowledge_global_cli_cutover,
            excluded_stale_brain_ids=tuple(sorted(set(args.exclude_stale_brain))),
            bootstrap_python=args.bootstrap_python,
        )
        for warning in plan.warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        result = apply_cli_refresh(plan)
    except (CutoverPreflightError, CliRefreshRefused) as exc:
        print(f"CLI refresh refused before any change: {exc}", file=sys.stderr)
        return EXIT_REFRESH_REFUSED
    except (DistributionInstallError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if result is None:
        print(json.dumps({"status": "preserved", "decision": plan.decision.value,
                          "cli_binary": str(args.cli_binary), "warnings": list(plan.warnings)}))
        return 0
    print(
        json.dumps(
            {
                "decision": plan.decision.value,
                "cli_binary": str(result.cli_binary),
                "distribution_root": str(result.distribution_root),
                "cli_version": result.cli_version,
                "brain_core_version": result.brain_core_version,
                "manifest_fingerprint": result.manifest_fingerprint,
                "cleanup_recovery_paths": [
                    str(path) for path in result.cleanup_recovery_paths
                ],
                "warnings": list(plan.warnings),
            },
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
