"""
_venv — Resolve and create the central Brain managed runtime.

Brain installs a single Python virtualenv per `(python_minor, runtime_contract)`
pair under `~/.brain/venvs/py<X.Y>-<sha16>/`, shared across vaults. This
replaces the per-vault `<vault>/.venv/` layout, which on iCloud-hosted vaults
caused 30s+ MCP cold-start failures from materialising thousands of
`site-packages/` files on every fresh process.

A single source of truth for the path rule lives here. `install.sh`,
`configure.py`, `upgrade.py`, and `repair.py` all resolve the
venv via this module — there is no other valid encoding of the rule in the
codebase.

This module is also runnable as a CLI for `install.sh` (which is bash and
needs to defer path resolution to Python):

    python _venv.py python --vault <vault> [--launcher <python>]
    python _venv.py runnable-python --vault <vault> --launcher <python>
    python _venv.py ensure --vault <vault> --launcher <python>

Bootstrap-layer constraint: this module is invoked by `install.sh` before
the managed runtime exists, and must therefore use stdlib only — no imports
from sibling `_common` modules, no third-party packages. The same discipline
applies to `configure.py`, `upgrade.py`, and `repair.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import ntpath
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Path rule
# ---------------------------------------------------------------------------

REQUIREMENTS_REL = Path(".brain-core/brain_mcp/requirements.txt")
LEGACY_VAULT_VENV_REL = Path(".venv")
DEPS_SENTINEL_NAME = ".brain-deps-installed"
RUNTIME_EXPORT_NAMES = ("requirements.txt", "requirements-semantic.txt")
CONTRACT_SCHEMA = "brain-runtime-dependencies/1"
VERIFICATION_SCHEMA = "brain-runtime-verification/1"
_HASH_LEN = 16
_LAUNCHER_OVERRIDE_ENV = "BRAIN_VENV_LAUNCHER"


def same_executable_path(left: str | Path, right: str | Path) -> bool:
    """Return whether two executables are the same launch path.

    Do not collapse symlinks here. On Linux a venv's ``bin/python`` commonly
    symlinks to the native interpreter; comparing realpaths would treat the
    managed venv and system Python as interchangeable and reuse the wrong
    dependency probe. On Windows, normalise casing and separators so persisted
    launcher strings do not drift from equivalent runtime-derived paths.
    """
    if sys.platform == "win32":
        left_path = ntpath.normcase(ntpath.abspath(str(left)))
        right_path = ntpath.normcase(ntpath.abspath(str(right)))
    else:
        left_path = os.path.abspath(str(left))
        right_path = os.path.abspath(str(right))
    return left_path == right_path


def central_venvs_root() -> Path:
    """Where Brain stores all managed venvs on this machine."""
    return Path.home() / ".brain" / "venvs"


def vault_requirements_path(vault_root: Path) -> Path:
    return Path(vault_root) / REQUIREMENTS_REL


def legacy_vault_venv_dir(vault_root: Path) -> Path:
    """Pre-D2 vault-local venv path. Used only for migration detection."""
    return Path(vault_root) / LEGACY_VAULT_VENV_REL


def legacy_vault_venv_python(vault_root: Path) -> Path:
    """Pre-D2 vault-local python path. Used only for migration fallback."""
    return venv_python(legacy_vault_venv_dir(vault_root))


class RuntimeContractUnavailable(OSError, ValueError):
    """A runtime dependency export cannot be read under this Core's contract.

    A Brain whose Core predates this contract or layout, or whose exports are
    damaged, raises this rather than a bare I/O error, so a caller that looks
    across Brains can tell it from a failure of its own. It is both an
    ``OSError`` and a ``ValueError`` so existing handlers of either still apply.
    """


def requirements_hash(requirements_path: Path) -> str:
    """Hash both shipped exports with stable names and a versioned domain.

    Normalise CRLF to LF for installed copies; Git attributes also protect the
    repository inputs. Contributor-only exports never affect runtime identity.
    Raises ``RuntimeContractUnavailable`` naming the export that is missing,
    unreadable or has invalid line endings.
    """
    digest = hashlib.sha256(CONTRACT_SCHEMA.encode() + b"\0")
    for name in RUNTIME_EXPORT_NAMES:
        export = Path(requirements_path).parent / name
        try:
            content = export.read_bytes().replace(b"\r\n", b"\n")
        except FileNotFoundError as exc:
            raise RuntimeContractUnavailable(f"runtime dependency export is missing: {export}") from exc
        except OSError as exc:
            raise RuntimeContractUnavailable(
                f"runtime dependency export cannot be read: {export} ({exc.strerror or exc})") from exc
        if b"\r" in content:
            raise RuntimeContractUnavailable(f"runtime dependency export has invalid line endings: {export}")
        digest.update(name.encode() + b"\0" + str(len(content)).encode() + b"\0" + content)
    return digest.hexdigest()[:_HASH_LEN]


def _read_readiness(python: Path) -> dict:
    try:
        value = json.loads((python.parent.parent / DEPS_SENTINEL_NAME).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _readiness(python: Path, requirements: Path, tag: str, semantic: bool) -> dict:
    return {"schema": VERIFICATION_SCHEMA, "contract": requirements_hash(requirements),
            "python": os.path.abspath(python), "python_tag": tag, "semantic": semantic}


def runtime_is_verified(python: Path, requirements: Path, tag: str) -> bool:
    """Check readiness without pip or an installed-distribution subprocess."""
    recorded = _read_readiness(python)
    semantic = recorded.get("semantic")
    return isinstance(semantic, bool) and recorded == _readiness(python, requirements, tag, semantic)


def verify_runtime_versions(python: str | Path, requirements: Path, *, timeout: int = 600) -> None:
    """Audit every applicable exact pin and dependency consistency in the target.

    Packaging comes from pip's bundled parser inside the target interpreter;
    the external bootstrap remains stdlib-only. Extras and markers are evaluated
    there so compatible-minor reuse verifies the interpreter actually in use.
    """
    code = '''
import importlib.metadata as metadata
import sys
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.version import Version
errors = []
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    requirement = Requirement(line)
    if requirement.url or len(requirement.specifier) != 1 or next(iter(requirement.specifier)).operator != "==":
        errors.append("not an exact registry requirement: " + line)
        continue
    if requirement.marker and not requirement.marker.evaluate():
        continue
    try:
        actual = metadata.version(requirement.name)
    except metadata.PackageNotFoundError:
        actual = None
    if actual is None or Version(actual) not in requirement.specifier:
        errors.append(f"{requirement}: installed {actual or 'missing'}")
if errors:
    raise SystemExit("Runtime dependency conformance failed:\\n" + "\\n".join(errors))
'''
    run_managed([str(python), "-c", code, str(requirements)], check=True,
                capture_output=True, text=True, timeout=timeout)
    run_managed([str(python), "-m", "pip", "check"], check=True,
                capture_output=True, text=True, timeout=timeout)


def conform_runtime(python: str | Path, requirements: Path, *, tag: str | None = None,
                    semantic: bool | None = None, install_first: bool = False,
                    timeout: int = 600) -> bool:
    """Audit and repair the selected closure, preserving a verified semantic extension.

    Any attempted audit invalidates readiness until both exact versions and
    dependency consistency pass. Returns whether packages or readiness changed.
    """
    python = Path(python)
    recorded = _read_readiness(python)
    semantic = semantic is True or recorded.get("semantic") is True
    selected = requirements.parent / RUNTIME_EXPORT_NAMES[bool(semantic)]
    # Check all contract inputs before changing the existing environment.
    requirements_hash(requirements)
    sentinel = python.parent.parent / DEPS_SENTINEL_NAME
    sentinel.unlink(missing_ok=True)
    if semantic:
        # Preserve the authorised extension across a failed repair, without
        # retaining any schema/digest that could claim verified readiness.
        sentinel.write_text(json.dumps({"semantic": True}), encoding="utf-8")
    changed = install_first
    if not install_first:
        try:
            verify_runtime_versions(python, selected, timeout=timeout)
        except subprocess.CalledProcessError:
            changed = True
    if changed:
        run_managed([str(python), "-m", "pip", "install", "--quiet", "--no-deps",
                     "--only-binary=:all:", "-r", str(selected)], check=True,
                    capture_output=True, text=True, timeout=timeout)
        verify_runtime_versions(python, selected, timeout=timeout)
    if tag is None:
        tag = python_tag(python)
    verified = _readiness(python, requirements, tag, semantic)
    sentinel.write_text(json.dumps(verified), encoding="utf-8")
    ensure_role_interpreters(python.parent.parent)
    return changed or recorded != verified


def _python_tag_for_launcher(launcher_realpath: str) -> str:
    """Read the current launcher version across executable replacement at one path."""
    out = subprocess.check_output(
        [launcher_realpath, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
        text=True,
    ).strip()
    return f"py{out}"


def _normalise_launcher_path(launcher: Path) -> Path:
    """Resolve bare launcher names through PATH before subprocess execution."""
    raw = os.fspath(launcher)
    if os.sep not in raw and (os.altsep is None or os.altsep not in raw):
        resolved = shutil.which(raw)
        if resolved:
            return Path(resolved)
    return launcher


def python_tag(launcher: Optional[Path] = None) -> str:
    """Return the `pyX.Y` tag for the given launcher, or the running interpreter.

    Different Python minor versions cannot share a venv, so the tag is
    part of the directory name. Asking the launcher rather than parsing the
    name protects against nonstandard launcher binaries. `BRAIN_VENV_LAUNCHER`
    overrides the launcher (test seam — see module docstring).
    """
    override = os.environ.get(_LAUNCHER_OVERRIDE_ENV)
    if override:
        launcher = Path(override)
    if launcher is not None:
        launcher = _normalise_launcher_path(launcher)
    if launcher is None or os.path.realpath(launcher) == os.path.realpath(sys.executable):
        info = sys.version_info
        return f"py{info.major}.{info.minor}"
    return _python_tag_for_launcher(os.path.realpath(launcher))


def venv_dir_for(requirements_path: Path, *, launcher: Optional[Path] = None) -> Path:
    """Resolve the central venv directory for a given requirements file."""
    return central_venvs_root() / f"{python_tag(launcher)}-{requirements_hash(requirements_path)}"


def venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return Path(venv_dir) / "Scripts" / "python.exe"
    return Path(venv_dir) / "bin" / "python"


def resolve_vault_venv_dir(vault_root: Path, *, launcher: Optional[Path] = None) -> Path:
    """Convenience: hash a vault's requirements and return its central venv dir."""
    return venv_dir_for(vault_requirements_path(vault_root), launcher=launcher)


def resolve_vault_venv_python(vault_root: Path, *, launcher: Optional[Path] = None) -> Path:
    return venv_python(resolve_vault_venv_dir(vault_root, launcher=launcher))


# ---------------------------------------------------------------------------
# Named role interpreters
#
# A conformed managed venv publishes two role-named links to its base
# interpreter. Launching the link with argv[0] still the canonical `bin/python`
# makes the kernel show `brain-mcp-python` / `brain-cli-python` in Activity
# Monitor and `top` while `sys.executable`, `sys.prefix` and every persisted
# path stay canonical. The name is presentation only: a missing, stale or
# unsupported role file means the launch runs `bin/python` exactly as before.
# ---------------------------------------------------------------------------

RUNTIME_ROLE_ENV = "BRAIN_RUNTIME_ROLE"
ROLE_MCP = "mcp"
ROLE_CLI = "cli"
ROLE_INTERPRETER_NAMES = {ROLE_MCP: "brain-mcp-python", ROLE_CLI: "brain-cli-python"}
# Kernel short names: macOS `p_comm` holds 16 characters, Linux `comm` 15.
_KERNEL_NAME_LIMITS = {"darwin": 16, "linux": 15}
_ROLE_PROBE_TIMEOUT = 10
_ROLE_PROBE = """
import sys
if sys.platform == "darwin":
    import ctypes, os
    buffer = ctypes.create_string_buffer(64)
    ctypes.CDLL("libproc.dylib").proc_name(os.getpid(), buffer, len(buffer))
    observed = buffer.value.decode()
else:
    observed = open("/proc/self/comm").read().strip()
raise SystemExit(0 if [sys.executable, sys.prefix, observed] == sys.argv[1:4] else 1)
"""


def is_managed_venv(venv_dir: Path) -> bool:
    """Role files exist only where the launch owner would use them."""
    venv_dir = Path(venv_dir)
    return venv_dir.parent == central_venvs_root() and (venv_dir / "pyvenv.cfg").is_file()


def role_interpreter(python: Path, role: str) -> Path:
    return Path(python).parent / ROLE_INTERPRETER_NAMES[role]


def role_interpreter_usable(role_file: Path, python: Path) -> bool:
    """One rule for both link types: the role file must still be the base interpreter.

    `samefile` follows the venv symlink, so a base interpreter replaced in place
    (asdf, pyenv, distribution patches) makes a hard link stale at once.
    """
    try:
        return os.path.samefile(role_file, python)
    except OSError:
        return False


def ensure_role_interpreters(venv_dir: Path) -> None:
    """Publish usable role files for a managed venv. Presentation only; never raises.

    Each role stages a per-process candidate, probes it once and publishes it
    with an atomic replace, so concurrent lifecycle runs cannot collide and a
    failed probe or crash leaves nothing behind for launches to pick up.
    """
    # Any failure leaves the role unpublished, which is the complete recovery:
    # launches fall back to bin/python and the lifecycle result is unaffected.
    try:
        venv_dir = Path(os.path.abspath(venv_dir))
        if sys.platform not in _KERNEL_NAME_LIMITS or not is_managed_venv(venv_dir):
            return
        python = venv_python(venv_dir)
    except Exception:
        return
    for role in ROLE_INTERPRETER_NAMES:
        try:
            role_file = role_interpreter(python, role)
            if not role_interpreter_usable(role_file, python):
                _publish_role_interpreter(python, role_file)
        except Exception:
            continue


def _publish_role_interpreter(python: Path, role_file: Path) -> None:
    _remove_dead_staging(role_file)
    # The kernel names a process after the file it executes, so the candidate
    # keeps the role name inside a directory unique to this process.
    staging = role_file.with_name(f".{role_file.name}.{os.getpid()}.{secrets.token_hex(4)}")
    staging.mkdir()
    staged = staging / role_file.name
    try:
        base = os.path.realpath(python)
        if sys.platform == "darwin":
            # macOS names a process after the file it resolves to, so only a
            # hard link carries the role name.
            os.link(base, staged)
        else:
            # Linux names a process after the execve path itself and refuses
            # hard links to ordinary users; a symlink also cannot go stale.
            os.symlink(base, staged)
        if _role_probe_passes(python, staged, role_file.name):
            os.replace(staged, role_file)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _remove_dead_staging(role_file: Path) -> None:
    for candidate in role_file.parent.glob(f".{role_file.name}.*"):
        owner = candidate.name.split(".")[2]
        if owner.isdigit() and not _process_alive(int(owner)):
            shutil.rmtree(candidate, ignore_errors=True)


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _role_probe_passes(python: Path, staged: Path, name: str) -> bool:
    """Reject identity drift (framework builds) and builds that cannot start from a link.

    `site` is what sets a venv's `sys.prefix`, so the probe runs without `-S`;
    `-I` keeps the caller's `PYTHON*` variables out of the answer.
    """
    expected = [str(python), str(python.parent.parent), name[:_KERNEL_NAME_LIMITS[sys.platform]]]
    try:
        completed = subprocess.run([str(python), "-I", "-c", _ROLE_PROBE, *expected],
                                   executable=str(staged), capture_output=True,
                                   timeout=_ROLE_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False
    return completed.returncode == 0


class ManagedCommand:
    """One launch decision: the file the kernel executes, argv and environment.

    `executable` is the role file only when `argv[0]` is the canonical
    interpreter of a managed venv and the role's file is usable; otherwise it is
    `argv[0]` and the launch is the same `subprocess` call as before, apart
    from the explicit environment.

    A plain class, not a dataclass: lifecycle callers execute a selected Core's
    copy of this module outside `sys.modules`, where dataclasses cannot resolve
    the module's string annotations.
    """

    __slots__ = ("executable", "argv", "env")

    def __init__(self, executable: str, argv: list[str], env: dict[str, str]):
        self.executable = executable
        self.argv = argv
        self.env = env

    def _named(self) -> dict[str, str]:
        return {"executable": self.executable} if self.executable != self.argv[0] else {}

    def run(self, **options) -> subprocess.CompletedProcess:
        return subprocess.run(self.argv, env=self.env, **self._named(), **options)

    def popen(self, **options) -> subprocess.Popen:
        return subprocess.Popen(self.argv, env=self.env, **self._named(), **options)

    def exec(self) -> None:
        os.execve(self.executable, self.argv, self.env)


def managed_command(argv, *, role: str | None = None, env=None) -> ManagedCommand:
    """The one owner of launching a managed interpreter, in Core and in the CLI.

    `role` defaults to the inherited `BRAIN_RUNTIME_ROLE`; an explicit role is
    set on the copied environment so children inherit it. `env` enters only here.
    """
    argv = [os.fspath(part) for part in argv]
    environment = dict(os.environ if env is None else env)
    if role is not None:
        environment[RUNTIME_ROLE_ENV] = role
    role = environment.get(RUNTIME_ROLE_ENV)
    python = Path(argv[0])
    executable = argv[0]
    if (role in ROLE_INTERPRETER_NAMES and python.is_absolute()
            and is_managed_venv(python.parent.parent) and python == venv_python(python.parent.parent)):
        role_file = role_interpreter(python, role)
        if role_interpreter_usable(role_file, python):
            executable = str(role_file)
    return ManagedCommand(executable, argv, environment)


def run_managed(argv, *, role: str | None = None, env=None, **options) -> subprocess.CompletedProcess:
    """`subprocess.run` through the launch owner, for injected runners."""
    return managed_command(argv, role=role, env=env).run(**options)


_MIN_SUPPORTED_VERSION = (3, 12)


def _parse_python_tag(tag: str) -> Optional[tuple[int, int]]:
    """Parse a ``pyX.Y`` tag into ``(X, Y)``, or ``None`` when it is not one."""
    if not tag.startswith("py"):
        return None
    parts = tag[len("py"):].split(".")
    try:
        return (int(parts[0]), int(parts[1])) if len(parts) == 2 else None
    except ValueError:
        return None


def launcher_floor_error(tag: str, launcher) -> Optional[str]:
    """Why a launcher cannot build a managed runtime (DD-048's 3.12 floor), or ``None`` when it can."""
    version = _parse_python_tag(tag)
    if version is None or version < _MIN_SUPPORTED_VERSION:
        return f"{launcher} reports {tag}; the managed runtime needs Python 3.12 or newer"
    return None


def _parse_venv_minor(dirname: str, rhash: str) -> Optional[tuple[int, int]]:
    """Parse a central-venv directory name like ``py3.12-<hash>`` into ``(major, minor)``.

    Returns ``None`` when the directory name doesn't match the central-venv
    naming scheme, or when the trailing requirements hash differs from
    ``rhash``. Defensive against junk directories under ``~/.brain/venvs/``.
    """
    suffix = f"-{rhash}"
    if not dirname.endswith(suffix):
        return None
    return _parse_python_tag(dirname[:-len(suffix)])


def find_existing_central_venv(
    vault_root: Path,
    *,
    launcher: Optional[Path] = None,
) -> Optional[Path]:
    """Preserve local-vault lookup using the shared requirements-contract owner."""
    return find_existing_requirements_venv(vault_requirements_path(vault_root), launcher=launcher)


def find_existing_requirements_venv(
    requirements_path: Path,
    *,
    launcher: Optional[Path] = None,
) -> Optional[Path]:
    """Find an existing central managed venv for the supplied requirements contract.

    Lookup order:

    1. **Exact match.** If a venv exists at the path keyed by
       ``(python_tag(launcher), requirements_hash)`` — DD-048's strict
       tuple — return it. This is the cheap path and preserves the original
       creation-vs-lookup symmetry whenever the user's selected launcher
       still matches the runtime that was provisioned.
    2. **Same hash, compatible minor.** When the exact path is missing but
       another central venv exists for the same requirements hash under a
       *compatible* Python minor (>= 3.12, per DD-048's floor), return that
       venv's python. Among multiple candidates, the highest compatible
       minor wins — deterministic, no filesystem-order surprises.

    This makes Brain robust to Python minor churn. A typical trigger:
    Homebrew bumps ``python3.12`` to ``python3.13``. The vault still has
    its ``py3.12-<hash>`` central runtime from the original install, but
    the newly-selected launcher is ``python3.13``. Without this lookup,
    ``find_runnable_python`` would miss the existing runtime and fall back
    to the bare launcher (no managed packages → MCP breaks, scripts that
    need ``mcp`` fail). With this lookup, the existing runtime is found.

    Note this *softens* lookup, not creation: ``ensure_central_venv`` still
    creates new venvs keyed strictly by ``(tag, hash)``, so a brand-new
    install always lands at the exact-match path. Cleanup of orphaned
    older-minor venvs (DD-048's "future repair.py orphan-runtimes" item)
    remains a deferred follow-up — this lookup just makes them useful in
    the meantime instead of being silently ignored.

    Returns ``None`` when no exact match and no compatible-minor fallback
    exists.
    """
    # 1. Exact-match lookup — same shape `find_runnable_python` originally had.
    try:
        exact = venv_python(venv_dir_for(requirements_path, launcher=launcher))
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        exact = None
    if exact is not None and exact.is_file():
        return exact

    # 2. Same-hash compatible-minor fallback.
    rhash = requirements_hash(requirements_path)
    root = central_venvs_root()
    if not root.is_dir():
        return None

    candidates: list[tuple[tuple[int, int], Path]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        version = _parse_venv_minor(entry.name, rhash)
        if version is None or version < _MIN_SUPPORTED_VERSION:
            continue
        py = venv_python(entry)
        if py.is_file():
            candidates.append((version, py))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def find_runnable_python(
    vault_root: Path,
    *,
    launcher: Optional[Path] = None,
) -> Optional[Path]:
    """Return the first existing python suitable for running brain-core scripts.

    Fallback chain:

    1. The vault's central managed runtime (`~/.brain/venvs/<tag>-<hash>/<python>`).
    2. The legacy vault-local venv (`<vault>/.venv/<python>`) if present.
    3. The launcher itself — any compatible Python 3.12+ on the caller's machine.

    Returns ``None`` only when no candidate exists, which the CLI surfaces as
    a clear error. Scripts that need third-party packages (e.g. `configure.py`
    and the MCP server) still re-verify availability themselves; callers that only need
    stdlib + `_common` (most scripts) get a runnable interpreter even before
    the managed runtime is provisioned.

    `launcher` may be omitted; when it is, only the central + legacy candidates
    are considered. Pass a launcher explicitly to enable the third fallback.
    """
    # 1. Existing central managed venv for this vault's requirements. Tries
    #    exact-tag match first; falls back to any compatible-minor venv for
    #    the same requirements hash (see `find_existing_central_venv` for the
    #    Python-minor-churn rationale).
    central = find_existing_central_venv(vault_root, launcher=launcher)
    if central is not None:
        return central
    # 2. Legacy vault-local venv interpreter (pre-DD-048).
    legacy = legacy_vault_venv_python(vault_root)
    if legacy.is_file():
        return legacy
    # 3. Launcher fallback. Accept an absolute path, or a bare name we can
    #    resolve on PATH — `cli/brain` resolves names to absolute paths before
    #    calling, but defending here keeps the helper usable from any caller.
    if launcher is not None:
        launcher_path = Path(launcher)
        if launcher_path.exists():
            return launcher_path
        resolved = shutil.which(str(launcher))
        if resolved:
            return Path(resolved)
    return None


# ---------------------------------------------------------------------------
# Create / ensure
# ---------------------------------------------------------------------------

_DEFAULT_VENV_TIMEOUT = 600


def ensure_central_venv(
    requirements_path: Path,
    *,
    launcher: Path,
    install_requirements: bool = True,
    full_conformance: bool = False,
    timeout: int = _DEFAULT_VENV_TIMEOUT,
) -> dict:
    """Create the central venv for these requirements if missing.

    Idempotent: if the managed venv interpreter and dependency sentinel already
    exist, returns without re-running pip unless a lifecycle caller requests
    `full_conformance`. Always uses `launcher` (an external
    Python 3.12+ interpreter) to create the venv, so the resulting `pyX.Y` tag
    always matches `launcher`.

    `install_requirements=False` skips the `pip install -r` step — used by
    repair scopes that need a usable interpreter but explicitly don't need
    third-party packages (e.g. `router`, `index`). The directory is still
    keyed by the requirements hash so siblings of the same vault converge
    on the same path even when bootstrap paths skip the install step.

    `timeout` bounds each `subprocess.run` call (venv create, pip install)
    so a stuck pip resolver cannot hang the install/upgrade flow forever.

    Returns `{"venv_dir", "python", "created", "dependencies_installed",
    "conformance_changed", "python_tag", "hash"}`. The explicit
    `conformance_changed` outcome is true when package repair or readiness
    reconciliation changed the existing runtime.
    Raises subprocess errors on failure.
    """
    requirements_path = Path(requirements_path)
    if not requirements_path.is_file():
        raise FileNotFoundError(f"requirements not found: {requirements_path}")

    override = os.environ.get(_LAUNCHER_OVERRIDE_ENV)
    if override:
        launcher = Path(override)
    launcher = _normalise_launcher_path(launcher)

    tag = python_tag(launcher)
    rhash = requirements_hash(requirements_path)
    floor_error = launcher_floor_error(tag, launcher)
    if floor_error is not None:
        raise RuntimeError(floor_error)
    venv_dir = central_venvs_root() / f"{tag}-{rhash}"
    py = venv_python(venv_dir)
    # Readiness probe: the venv interpreter alone is not a guarantee that the
    # venv is healthy. A previous `pip install` may have failed mid-stream,
    # leaving the interpreter present but packages missing. The sentinel file
    # is written only after pip completes successfully and records the
    # requirements hash of the install. If pip is requested and the sentinel
    # is absent or its hash drifts (defensive — the directory is already
    # content-addressed so the hash check is belt-and-braces), re-run pip
    # rather than handing back a half-built runtime.
    if py.is_file():
        if not install_requirements:
            return {
                "venv_dir": str(venv_dir),
                "python": str(py),
                "created": False,
                "dependencies_installed": False,
                "conformance_changed": False,
                "python_tag": tag,
                "hash": rhash,
            }
        if not full_conformance and runtime_is_verified(py, requirements_path, tag):
            return {
                "venv_dir": str(venv_dir),
                "python": str(py),
                "created": False,
                "dependencies_installed": False,
                "conformance_changed": False,
                "python_tag": tag,
                "hash": rhash,
            }
        created = False
    else:
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(launcher), "-m", "venv", str(venv_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        created = True

    if install_requirements:
        dependencies_changed = conform_runtime(
            py,
            requirements_path,
            tag=tag,
            install_first=created,
            timeout=timeout,
        )
    else:
        dependencies_changed = False
    return {
        "venv_dir": str(venv_dir),
        "python": str(py),
        "created": created,
        "dependencies_installed": dependencies_changed,
        "conformance_changed": dependencies_changed,
        "python_tag": tag,
        "hash": rhash,
    }


# ---------------------------------------------------------------------------
# Runtime orchestration
# ---------------------------------------------------------------------------

# Outcomes for resolve_or_provision_central_venv. Named so producer and
# consumer cannot drift.
RUNTIME_REUSED = "reused"
RUNTIME_SYNCED = "synced"
RUNTIME_CREATED = "created"
RUNTIME_PLANNED = "planned"
RUNTIME_ERROR = "error"


def _probe_runtime(python_path: str, *, modules: tuple[str, ...] = ()) -> dict:
    """Probe a Python interpreter for compatibility and required modules.

    Returns a dict with keys ``major``, ``minor``, ``missing``, ``compatible``,
    and ``ok``. Defensive against non-functional binaries (asdf shims, stubs)
    and non-dict probe payloads — anything that isn't an affirmative success
    becomes ``compatible=False`` / ``ok=False``.

    Duplicated narrow shape of `_bootstrap.runtime.probe_python` to keep
    `_venv.py` free of an import cycle through the runtime bootstrap seam.
    """
    code = (
        "import importlib.util, json, sys; "
        f"mods = {modules!r}; "
        "missing = [name for name in mods if importlib.util.find_spec(name) is None]; "
        "payload = {"
        "  'major': sys.version_info[0],"
        "  'minor': sys.version_info[1],"
        "  'missing': missing,"
        "}; "
        "payload['compatible'] = (payload['major'], payload['minor']) >= (3, 12); "
        "payload['ok'] = payload['compatible'] and not missing; "
        "print(json.dumps(payload))"
    )
    try:
        result = run_managed(
            [python_path, "-c", code],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "compatible": False, "missing": list(modules)}
    if result.returncode != 0:
        return {"ok": False, "compatible": False, "missing": list(modules)}
    try:
        payload = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "compatible": False, "missing": list(modules)}
    if not isinstance(payload, dict):
        return {"ok": False, "compatible": False, "missing": list(modules)}
    return payload


def _decode_subprocess_output(value: str | bytes | None) -> str:
    """Normalise captured subprocess output to text."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def format_subprocess_error(exc: subprocess.SubprocessError) -> str:
    """Render a subprocess failure with command and captured output."""
    if not isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        return str(exc)

    command = (
        subprocess.list2cmdline([str(part) for part in exc.cmd])
        if isinstance(exc.cmd, (list, tuple))
        else str(exc.cmd)
    )
    stderr = _decode_subprocess_output(getattr(exc, "stderr", None))
    stdout = _decode_subprocess_output(getattr(exc, "stdout", None))
    if isinstance(exc, subprocess.TimeoutExpired):
        details = [f"command timed out: {command} (after {exc.timeout}s)"]
    else:
        details = [f"command failed: {command} (exit {exc.returncode})"]
    if stderr.strip():
        details.append(stderr.strip())
    elif stdout.strip():
        details.append(stdout.strip())
    else:
        details.append(str(exc))
    return "\n".join(details)


def resolve_or_provision_central_venv(
    vault_root: Path,
    *,
    launcher: Path,
    launcher_probe: Optional[dict] = None,
    required_modules: tuple[str, ...] = (),
    install_requirements: Optional[bool] = None,
    full_conformance: bool = False,
    dry_run: bool = False,
    timeout: int = _DEFAULT_VENV_TIMEOUT,
) -> dict:
    """Single owner of "find a usable central managed runtime for this vault".

    All lifecycle entry points — the `brain` CLI's dispatch helper, `repair.py`,
    `configure.py`, `upgrade.py` — should delegate to this function instead of
    resolving an exact-tag path themselves. Convergence: the same vault never
    routes to different `~/.brain/venvs/<tag>-<hash>/` directories depending
    on which entry point triggered the lookup.

    Order of operations:

    1. **Find existing.** `find_existing_central_venv` tries the exact-tag
       path first (DD-048 strict tuple), then any other compatible-minor
       venv (>= 3.12) sharing the same requirements hash.
    2. **Probe.** If an existing runtime is found, probe it for compatibility
       and the caller's required modules.
    3. **Sync in place when possible.** If the existing runtime is compatible
       but modules are missing, run `pip install -r requirements.txt` against
       *that* runtime. No new directory created. The `DEPS_SENTINEL_NAME`
       sentinel is refreshed.
    4. **Fail closed on an unusable selected runtime.** A present but
       incompatible runtime is not deleted or replaced without a live-use
       proof.
    5. **Create exact-tag only when no runtime exists.** Falls
       through to `ensure_central_venv(launcher=launcher)`, which lands the
       new venv at the exact `(python_tag(launcher), requirements_hash)`
       path. Creation stays strict so brand-new installs are deterministic.
    6. **Dry-run.** When `dry_run=True`, no mutation happens. The result
       describes what would be done.

    Returns a result dict with these keys:

      - ``outcome``: ``RUNTIME_REUSED`` | ``RUNTIME_SYNCED`` |
        ``RUNTIME_CREATED`` | ``RUNTIME_PLANNED`` | ``RUNTIME_ERROR``.
      - ``python``: absolute path to the chosen interpreter, or ``None`` on
        error.
      - ``venv_dir``: absolute path to the venv directory, or ``None`` on
        error.
      - ``python_tag``: tag of the chosen runtime (e.g. ``py3.13``) — *not*
        necessarily the same as the launcher's tag when a compatible-minor
        runtime was reused.
      - ``hash``: requirements hash.
      - ``missing_modules``: tuple of modules that were missing on probe
        (always present when ``required_modules`` is non-empty; empty tuple
        when the runtime had everything).
      - ``synced_modules``: tuple (only when ``outcome == RUNTIME_SYNCED``).
      - ``planned_action``: ``"create"`` | ``"sync"`` (only when ``outcome
        == RUNTIME_PLANNED``).
      - ``message``: human-readable note for ``RUNTIME_ERROR`` and
        ``RUNTIME_PLANNED``.
      - ``effect_outcome``: ``"none"`` | ``"committed"`` | ``"partial"`` |
        ``"unknown"`` for receipt-safe launcher composition.
    """
    requirements = vault_requirements_path(vault_root)
    if not requirements.is_file():
        return {
            "outcome": RUNTIME_ERROR,
            "python": None,
            "venv_dir": None,
            "effect_outcome": "none",
            "message": f"requirements not found: {requirements}",
        }

    try:
        rhash = requirements_hash(requirements)
    except (OSError, ValueError) as exc:
        return {
            "outcome": RUNTIME_ERROR,
            "python": None,
            "venv_dir": None,
            "effect_outcome": "none",
            "message": f"requirements could not be read: {exc}",
        }
    should_install_requirements = (
        install_requirements if install_requirements is not None else bool(required_modules)
    )

    # Step 1: find existing compatible runtime.
    existing = find_existing_central_venv(vault_root, launcher=launcher)
    if existing is not None:
        venv_dir = existing.parent.parent
        tag = venv_dir.name.rsplit("-", 1)[0]
        sentinel = venv_dir / DEPS_SENTINEL_NAME

        # Step 2: probe.
        if launcher_probe is not None and same_executable_path(existing, launcher):
            probe = launcher_probe
        else:
            probe = _probe_runtime(str(existing), modules=required_modules)
        if not probe.get("compatible"):
            return {
                "outcome": RUNTIME_ERROR,
                "python": str(existing),
                "venv_dir": str(venv_dir),
                "python_tag": tag,
                "hash": rhash,
                "missing_modules": tuple(required_modules),
                "effect_outcome": "none",
                "message": (
                    "existing managed runtime is incompatible or unusable; "
                    "refusing to replace a possibly live runtime automatically"
                ),
            }
        else:
            missing = tuple(probe.get("missing", []))
            try:
                sentinel_matches = runtime_is_verified(existing, requirements, tag)
            except OSError as exc:
                return {
                    "outcome": RUNTIME_ERROR,
                    "python": str(existing),
                    "venv_dir": str(venv_dir),
                    "python_tag": tag,
                    "hash": rhash,
                    "missing_modules": missing,
                    "effect_outcome": "none",
                    "message": f"runtime dependency sentinel could not be read: {exc}",
                }
            force_sync_existing = should_install_requirements and (full_conformance or not sentinel_matches)
            if not missing and not force_sync_existing:
                return {
                    "outcome": RUNTIME_REUSED,
                    "python": str(existing),
                    "venv_dir": str(venv_dir),
                    "python_tag": tag,
                    "hash": rhash,
                    "missing_modules": (),
                    "effect_outcome": "none",
                }
            # Step 3: sync in place.
            if dry_run:
                if missing:
                    message = f"Would sync missing modules into {venv_dir}: {', '.join(missing)}"
                else:
                    message = (
                        f"Would sync requirements into existing runtime at {venv_dir} "
                        f"because {DEPS_SENTINEL_NAME} is missing or stale"
                    )
                return {
                    "outcome": RUNTIME_PLANNED,
                    "python": str(existing),
                    "venv_dir": str(venv_dir),
                    "python_tag": tag,
                    "hash": rhash,
                    "missing_modules": missing,
                    "planned_action": "sync",
                    "effect_outcome": "none",
                    "message": message,
                }
            try:
                changed = conform_runtime(existing, requirements, tag=tag, timeout=timeout)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return {
                    "outcome": RUNTIME_ERROR,
                    "python": str(existing),
                    "venv_dir": str(venv_dir),
                    "python_tag": tag,
                    "hash": rhash,
                    "missing_modules": missing,
                    "effect_outcome": "unknown",
                    "message": "pip install failed against existing runtime: "
                    + format_subprocess_error(exc),
                }
            verify = _probe_runtime(str(existing), modules=required_modules)
            still_missing = tuple(verify.get("missing", []))
            if still_missing:
                sentinel.unlink(missing_ok=True)
                return {
                    "outcome": RUNTIME_ERROR,
                    "python": str(existing),
                    "venv_dir": str(venv_dir),
                    "python_tag": tag,
                    "hash": rhash,
                    "missing_modules": still_missing,
                    "effect_outcome": "partial",
                    "message": f"sync completed but modules still missing: {', '.join(still_missing)}",
                }
            return {
                "outcome": RUNTIME_SYNCED if changed else RUNTIME_REUSED,
                "python": str(existing),
                "venv_dir": str(venv_dir),
                "python_tag": tag,
                "hash": rhash,
                "missing_modules": (),
                "synced_modules": missing,
                "effect_outcome": "committed" if changed else "none",
            }

    # Step 5: no runtime exists — create the exact-tag venv, never below the 3.12 floor. The floor is
    # checked before the dry-run return, so a preview and the real run agree.
    new_tag = python_tag(launcher)
    floor_error = launcher_floor_error(new_tag, launcher)
    if floor_error is not None:
        return {"outcome": RUNTIME_ERROR, "python": None, "venv_dir": None, "effect_outcome": "none",
                "message": floor_error}
    new_dir = central_venvs_root() / f"{new_tag}-{rhash}"
    new_py = venv_python(new_dir)
    if dry_run:
        return {
            "outcome": RUNTIME_PLANNED,
            "python": str(new_py),
            "venv_dir": str(new_dir),
            "python_tag": new_tag,
            "hash": rhash,
            "missing_modules": tuple(required_modules),
            "planned_action": "create",
            "effect_outcome": "none",
            "message": f"Would create a new central managed runtime at {new_dir}",
        }
    try:
        created = ensure_central_venv(
            requirements,
            launcher=launcher,
            install_requirements=should_install_requirements,
            timeout=timeout,
        )
    except subprocess.SubprocessError as exc:
        return {
            "outcome": RUNTIME_ERROR,
            "python": None,
            "venv_dir": str(new_dir),
            "effect_outcome": "unknown",
            "message": "ensure_central_venv failed: " + format_subprocess_error(exc),
        }
    except OSError as exc:
        return {
            "outcome": RUNTIME_ERROR,
            "python": None,
            "venv_dir": str(new_dir),
            "effect_outcome": "unknown",
            "message": f"ensure_central_venv failed: {exc}",
        }
    if created["created"]:
        final_outcome = RUNTIME_CREATED
    elif created.get("conformance_changed", created.get("dependencies_installed")):
        final_outcome = RUNTIME_SYNCED
    else:
        final_outcome = RUNTIME_REUSED
    return {
        "outcome": final_outcome,
        "python": created["python"],
        "venv_dir": created["venv_dir"],
        "python_tag": created["python_tag"],
        "hash": created["hash"],
        "missing_modules": (),
        "effect_outcome": (
            "committed" if final_outcome != RUNTIME_REUSED else "none"
        ),
    }


# ---------------------------------------------------------------------------
# CLI (used by install.sh)
# ---------------------------------------------------------------------------

def _main(argv: Optional[list[str]] = None) -> int:
    """CLI surface for `install.sh`, `cli/brain`, and shell composition.

    Three subcommands:

    - `python --vault X [--launcher Y]` — print the central venv's python
      path (strict). Used in shell pipelines after `ensure`, e.g.
      `"$(_venv.py python --vault .)" .brain-core/scripts/configure.py mcp ...`.
      The returned path may not exist if the central venv has not been
      provisioned yet; callers wanting a usable interpreter regardless
      should use `runnable-python` instead.
    - `runnable-python --vault X --launcher Y` — print the first existing
      runnable python in the fallback chain: central venv → legacy
      `<vault>/.venv` → launcher. Used by `cli/brain` so dispatched
      subcommands remain usable in supported no-runtime states (e.g. an
      install whose runtime step failed offline). Exits non-zero if no
      candidate exists.
    - `ensure --vault X --launcher Y` — create the central venv if missing
      and (re-)run pip when the readiness sentinel is absent. Prints the
      venv directory.
    """
    parser = argparse.ArgumentParser(prog="_venv.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    py_cmd = sub.add_parser("python", help="Print the central venv's python path.")
    py_cmd.add_argument("--vault", required=True)
    py_cmd.add_argument("--launcher", default=None)

    runnable = sub.add_parser(
        "runnable-python",
        help="Print the first existing python: central venv → legacy → launcher.",
    )
    runnable.add_argument("--vault", required=True)
    runnable.add_argument("--launcher", required=True)

    ensure = sub.add_parser("ensure", help="Create the central venv if missing.")
    ensure.add_argument("--vault", required=True)
    ensure.add_argument("--launcher", required=True)

    verify = sub.add_parser("verify", help="Audit exact installed versions and dependency consistency.")
    verify.add_argument("--requirements", type=Path, required=True)
    verify.add_argument("--launcher", default=sys.executable)

    args = parser.parse_args(argv)
    if args.cmd == "verify":
        verify_runtime_versions(args.launcher, args.requirements)
        return 0
    vault_root = Path(args.vault)
    launcher = Path(args.launcher) if args.launcher else None

    if args.cmd == "python":
        print(resolve_vault_venv_python(vault_root, launcher=launcher))
        return 0
    if args.cmd == "runnable-python":
        runnable_python = find_runnable_python(vault_root, launcher=launcher)
        if runnable_python is None:
            print(
                f"no runnable python found for vault {vault_root} "
                f"(checked central venv, legacy .venv, launcher {launcher})",
                file=sys.stderr,
            )
            return 1
        print(runnable_python)
        return 0
    if args.cmd == "ensure":
        result = ensure_central_venv(
            vault_requirements_path(vault_root),
            launcher=launcher,
        )
        print(result["venv_dir"])
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(_main())
