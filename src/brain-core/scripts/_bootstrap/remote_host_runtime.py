"""bootstrap-safe, non-provisioning runtime selection for local remote-host tools."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from .owner_attachment import without_owner_environment
from .runtime import current_process_in_managed_runtime
from _common import _venv, is_brain_vault


def _root(value):
    root = Path(value)
    if not root.is_absolute() or root.is_symlink() or not is_brain_vault(root):
        raise ValueError("Remote administration needs one explicit installed local Brain.")
    return root.resolve(strict=True)


def host_managed_python(vault_root, *, launcher=None):
    """Select only existing verified requirements; never provision or bare-Python fallback."""
    root = _root(vault_root)
    requirements = _venv.vault_requirements_path(root)
    python = _venv.find_existing_requirements_venv(requirements,
        launcher=launcher or Path(sys.executable))
    if python is None:
        raise RuntimeError("Selected Brain managed runtime is unavailable; run explicit runtime repair first.")
    tag = python.parent.parent.name.split("-", 1)[0]
    if not _venv.runtime_is_verified(python, requirements, tag):
        raise RuntimeError("Selected Brain managed runtime is unverified; run explicit runtime repair first.")
    return python


def in_host_managed_runtime(vault_root):
    """Require both the current selected-Brain interpreter identity and canonical
    dependency readiness; merely finding an existing Python or virtual environment
    is insufficient.
    """
    root = _root(vault_root)
    return current_process_in_managed_runtime(root) and _venv.runtime_is_verified(
        Path(sys.executable), _venv.vault_requirements_path(root), _venv.python_tag())


def host_environment(environ=None):
    """Discard caller owner/target/secret overrides before independent service startup."""
    result = without_owner_environment(os.environ if environ is None else environ)
    allowed = {"BRAIN_MANAGED_UNIT", "BRAIN_CLI_BINARY", "BRAIN_CLI_DISTRIBUTION_ROOT",
               "BRAIN_REMOTE_SERVE_ROOT"}
    for name in tuple(result):
        if name.startswith("BRAIN_") and name not in allowed or name in {"PYTHONPATH", "PYTHONHOME"}:
            result.pop(name, None)
    return result


def handoff_host_helper(vault_root, script, argv):
    """PID-preserving optional-package handoff BEFORE consuming a private stdin packet."""
    root = _root(vault_root)
    if in_host_managed_runtime(root):
        return
    python = host_managed_python(root)
    _venv.managed_command([str(python), "-I", "-B", str(script), *argv],
        role=_venv.ROLE_CLI, env=host_environment()).exec()
