"""Direct-script admission to the canonical host-local command owners."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

from _bootstrap.file_transaction import FilePlan
from _bootstrap.mcp_registration import APPROVAL_LEDGER_SCHEMA, user_ledger_path
from _common._venv import ROLE_CLI, run_managed
from _bootstrap.owner_attachment import PROCESS_CONTEXT_ENV
from _bootstrap.process_text import machine_process_options


LIFECYCLE_SOURCE_ENV = "BRAIN_LIFECYCLE_SOURCE_ROOT"


def run_source_cli(source_root: Path, binary: Path, argv: list[str], *,
                   owner_attachment=None, selection_environment: dict[str, str] | None = None, **options):
    """Run a complete selected snapshot while retaining the existing private job owner."""
    source_root = source_root.resolve()
    if not (source_root / "cli/_launcher/approval_lifecycle.py").is_file():
        raise ValueError("This source cannot reconcile managed approvals; use a complete compatible distribution.")
    environment = dict(os.environ)
    for key in ("BRAIN_CLI_BUNDLE", "PYTHONPATH", "PYTHONHOME", "BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR"):
        environment.pop(key, None)
    if selection_environment is not None:
        for key in ("BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR"):
            if key in selection_environment:
                environment[key] = selection_environment[key]
    environment["BRAIN_CLI_BINARY"] = str(binary)
    environment["BRAIN_CLI_DISTRIBUTION_ROOT"] = str(source_root)
    environment[LIFECYCLE_SOURCE_ENV] = str(source_root)
    environment["PYTHONPATH"] = os.pathsep.join((str(source_root / "cli"), str(source_root / "src/brain-core/scripts")))
    if owner_attachment is not None:
        process_context = environment.get(PROCESS_CONTEXT_ENV)
        inherited = owner_attachment.forwarded_process(environment)
        environment = inherited.pop("env")
        if process_context is not None:
            environment[PROCESS_CONTEXT_ENV] = process_context
        options.update(inherited)
    return run_managed([sys.executable, "-P", "-B", "-m", "_local_cli.main", *argv],
                       role=ROLE_CLI, **machine_process_options({**options, "env": environment}))


def approvals_present(home: Path | None = None) -> bool:
    """Corrupt or interrupted state still requires the managed writer."""
    base = user_ledger_path(home or Path.home()).parent
    return any(FilePlan().read_bytes(base / name) is not None for name in (
        "client-approvals.json", "client-approvals.pending.json", "client-approvals.transitions.json"))


def _approval_ledger(home: Path | None):
    """The managed approval ledger's records, or ``None`` when it cannot be used as the writer would.

    ``{}`` when the ledger is absent. A ledger that cannot be read or parsed, or
    whose schema is not the one the managed writer accepts, gives ``None``: the
    writer refuses it too.
    """
    path = user_ledger_path(home or Path.home()).with_name("client-approvals.json")
    try:
        content = FilePlan().read_text(path)
        if content is None:
            return {}
        value = json.loads(content)
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema") != APPROVAL_LEDGER_SCHEMA:
        return None
    records = value.get("records")
    return records if isinstance(records, dict) else None


def approval_records_present(home: Path | None = None) -> bool:
    """Whether the managed approval ledger holds records, or cannot be used.

    The managed writer reads the strict Brain inventory around a registry
    change only when it holds records, so this is the fact that decides whether
    that inventory can refuse. A ledger it could not use counts as holding
    records: the writer refuses it too.
    """
    records = _approval_ledger(home)
    return records is None or bool(records)


def approval_state_blocks_changes(home: Path | None = None) -> bool:
    """Whether the managed writer refuses every registry change until approvals are recovered.

    That is an unusable ledger or a pending approval transaction journal.
    """
    if _approval_ledger(home) is None:
        return True
    journal = user_ledger_path(home or Path.home()).with_name("client-approvals.pending.json")
    try:
        return FilePlan().read_bytes(journal) is not None
    except (OSError, ValueError):
        return True


# Where a system-wide install puts the CLI on POSIX (``install.sh --system``).
SYSTEM_CLI_LOCATION = Path("/usr/local/bin/brain")


def default_cli_location() -> Path:
    """Where the installers put the machine CLI for this user, installed or not."""
    install_root = Path.home() / ".local"
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        install_root = Path(os.environ["LOCALAPPDATA"]) / "Programs/Brain"
    return install_root / "bin" / ("brain.cmd" if sys.platform == "win32" else "brain")


def _cli_on_path() -> Path | None:
    found = shutil.which("brain")
    return Path(found) if found is not None else None


def _install_locations() -> list[Path]:
    locations = [default_cli_location()]
    if sys.platform != "win32":
        locations.append(SYSTEM_CLI_LOCATION)
    return locations


def cli_installations() -> tuple[Path, ...]:
    """Every installed machine CLI, the one this machine runs first: on PATH, then the install locations.

    A PATH entry that links to an install location is named by that location,
    the file a refresh replaces; any other link keeps its own spelling.
    """
    locations = _install_locations()
    canonical = {os.path.realpath(location): location for location in locations if location.is_file()}
    found: dict[str, Path] = {}
    for candidate in (_cli_on_path(), *locations):
        if candidate is not None and candidate.is_file():
            real = os.path.realpath(candidate)
            found.setdefault(real, canonical.get(real, candidate))
    return tuple(found.values())


def other_cli_installations(binary: Path) -> tuple[Path, ...]:
    """The other installed machine CLIs when ``binary`` is one of them: a refresh of it would leave them stale."""
    installed = {os.path.realpath(path): path for path in cli_installations()}
    real = os.path.realpath(binary)
    if real not in installed:
        return ()
    return tuple(path for key, path in installed.items() if key != real)


def installed_cli_binary() -> Path | None:
    """The machine CLI this machine runs, or None when none is installed."""
    installed = cli_installations()
    return installed[0] if installed else None


def invoke(command: str, request: dict, *, source_root: Path | None = None,
           vault: Path | None = None, target: Path | None = None, dry_run: bool = False) -> dict:
    """Select explicit source code when supplied; otherwise require a compatible CLI."""
    # A selected source can run before any CLI exists; it installs at the default location.
    selected = installed_cli_binary() or (default_cli_location() if source_root is not None else None)
    if selected is None:
        raise ValueError("Install the managed-approvals-capable Brain CLI before this machine change.")
    binary = str(selected)
    environment = dict(os.environ)
    for key in ("BRAIN_CLI_BUNDLE", "BRAIN_CLI_DISTRIBUTION_ROOT", "PYTHONPATH", "PYTHONHOME", "BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR"):
        environment.pop(key, None)
    def run_cli(argv, **options):
        if source_root is not None:
            return run_source_cli(source_root, Path(binary), argv, **options)
        return run_managed([binary, *argv], env=environment, **options)

    if source_root is not None:
        source_root = source_root.resolve()
        if command in {"brain.install", "brain.upgrade"}:
            if request.get("version") is not None:
                raise ValueError("Select an explicit source or release version, not both")
            request = {**request, "source_root": str(source_root)}
        if not dry_run and command not in {"brain.install", "brain.upgrade"} and not Path(binary).is_file():
            raise ValueError("Install the Brain CLI explicitly before this machine change; bootstrap is owned by installation")
    probe = run_cli(["command", "describe", "approvals.configure", "--json"],
                    capture_output=True, text=True, timeout=30)
    if probe.returncode:
        raise ValueError("The selected Brain CLI cannot perform managed approval operations. It has been preserved; explicitly reinstall a compatible CLI, then retry.")
    words = command.split(".")
    if words[0] == "brain":
        words = words[1:]
    argv = [*words, "--request-json", json.dumps(request), "--json"]
    if vault is not None:
        argv += ["--vault", str(vault)]
    if dry_run:
        argv.append("--dry-run")
    process = run_cli(argv, cwd=target, capture_output=True, text=True, timeout=1800)
    try:
        result = json.loads(process.stdout)
    except ValueError as exc:
        raise RuntimeError(f"Machine command returned no receipt; inspect before retrying: {process.stderr}") from exc
    if not isinstance(result, dict) or result.get("schema") != "brain.command-result/1":
        raise RuntimeError("Machine command returned an invalid receipt; inspect before retrying")
    return result
