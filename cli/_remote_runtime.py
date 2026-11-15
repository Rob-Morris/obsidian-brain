"""installed CLI's remote client runtime, with no selected local vault.

Runtime lookup never installs. Explicit setup/repair alone calls provision.
The immutable installed CLI distribution supplies packages and schema code;
profiles and remote servers cannot select requirements or executable modules.
"""

from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys

from _distribution import verify_distribution
from _common import _venv


_REQUIREMENTS = Path("src/brain-core/brain_mcp/requirements.txt")
_PROBE = "import mcp, httpx2, cryptography, truststore"
_UNAVAILABLE = ("Managed remote client runtime is unavailable or unverified; "
                "explicitly install or repair this installed CLI's client runtime.")


def client_requirements(distribution_root: Path) -> Path:
    """Use the verified installed distribution, never a profile/vault/server path."""
    root = Path(distribution_root)
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("A verified installed CLI distribution is required.")
    verify_distribution(root)
    return root / _REQUIREMENTS


def client_managed_python(distribution_root: Path, *, launcher: Path | None = None) -> Path:
    """Read-only startup selection; retain the venv entry point and readiness proof.

    Compatible-minor selection is shared with local Brains. Missing/unconformed
    runtimes fail explicitly; this path never invokes pip or falls back to the
    bare bootstrap interpreter. CLI/MCP callers still use managed_command with
    their canonical role and scrub inherited Python/bootstrap overrides first.
    """
    requirements = client_requirements(distribution_root)
    # The local runtime's test override cannot select an installed client launcher.
    os.environ.pop("BRAIN_VENV_LAUNCHER", None)
    python = _venv.find_existing_requirements_venv(requirements,
        launcher=launcher or Path(sys.executable))
    if python is None:
        raise RuntimeError(_UNAVAILABLE)
    tag = python.parent.parent.name.split("-", 1)[0]
    if not _venv.runtime_is_verified(python, requirements, tag):
        raise RuntimeError(_UNAVAILABLE)
    try:
        probe = _venv.run_managed([str(python), "-I", "-c", _PROBE],
            capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(_UNAVAILABLE) from None
    if probe.returncode:
        raise RuntimeError(_UNAVAILABLE)
    return python


def provision_client_runtime(distribution_root: Path, *, launcher: Path):
    """Explicit lifecycle work delegates exact-pin sync to the existing runtime owner."""
    requirements = client_requirements(distribution_root)
    os.environ.pop("BRAIN_VENV_LAUNCHER", None)
    return _venv.ensure_central_venv(requirements, launcher=launcher,
        install_requirements=True, full_conformance=True)


def client_environment(environ=None):
    """Scrub unrelated local ownership/selection before a pinned client handoff."""
    import os
    from _bootstrap.owner_attachment import without_owner_environment
    environment = without_owner_environment(os.environ if environ is None else environ)
    for name in tuple(environment):
        if name.startswith("PYTHON") or name in {
            "BRAIN_CLI_BUNDLE", "BRAIN_CLI_DISTRIBUTION_ROOT", "BRAIN_CLI_BINARY",
            "BRAIN_LIFECYCLE_SOURCE_ROOT", "BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR",
            "BRAIN_OPERATOR_KEY", "BRAIN_VENV_LAUNCHER", "VIRTUAL_ENV", "BRAIN_SKIP_BOOTSTRAP",
        }:
            environment.pop(name)
    return environment
