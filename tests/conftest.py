"""Shared test fixtures and helpers for brain-core tests."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest


@pytest.fixture
def enable_unfinished_ingestion(monkeypatch):
    """Exercise the dormant implementation without enabling it in a Core build."""
    import _ingestion_policy

    monkeypatch.setattr(_ingestion_policy, "INGESTION_ENABLED", True)

pytest_plugins = ('pytest_failure_log', 'pytest_test_resources')


# conftest.py files carry no doctests. Excluding them from --doctest-modules
# collection avoids the dual-conftest "import file mismatch" that prepend
# import mode raises once test subdirectories have their own conftest.py.
collect_ignore_glob = ["conftest.py", "*/conftest.py"]


# ---------------------------------------------------------------------------
# Deterministic timezone
#
# Brain renders timestamp-derived artefact dates in *local* time, so many
# create/edit/reconcile/migrate tests
# assert ISO values and date folders that are only correct under the author's
# zone. Pin the suite's timezone here — before any test imports datetime helpers
# or spawns a subprocess via os.environ.copy() — so the suite is reproducible on
# UTC CI runners and the web container, not just an Australian workstation.
#
# POSIX only: guarded on time.tzset (absent on Windows). Setting an IANA TZ on
# Windows would not take effect — the CRT cannot parse it — and would leak a
# misleading value into every os.environ.copy() subprocess, including the
# Windows smoke's MCP server.
# Calendar-date regressions use calendar_timezone below to cover both sides of UTC.
# ---------------------------------------------------------------------------

if hasattr(time, "tzset"):
    os.environ["TZ"] = "Australia/Sydney"
    time.tzset()


@pytest.fixture(params=["America/New_York", "UTC", "Australia/Sydney"])
def calendar_timezone(request):
    """Exercise date boundaries without leaking process timezone to other tests."""
    if not hasattr(time, "tzset"):
        pytest.skip("Process timezone switching requires time.tzset")
    previous = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    try:
        yield request.param
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


# ---------------------------------------------------------------------------
# Import path setup
#
# Tests import brain-core scripts by bare module name (e.g. `import check`,
# `import edit`, `import config`). pytest loads conftest.py before collecting
# tests, so adding the scripts dirs to sys.path here lets individual test
# files skip their own boilerplate sys.path manipulation.
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "src", "brain-core", "scripts")
)
PACKAGE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "brain-core"))
MIGRATIONS_DIR = os.path.join(SCRIPTS_DIR, "migrations")

for _path in (PACKAGE_ROOT, SCRIPTS_DIR, MIGRATIONS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# Plain helper functions live in brain_test_support (importable from any
# subdirectory); conftest holds only fixtures, which cascade automatically.


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_config_home(tmp_path, monkeypatch):
    """Isolate the machine config home for every test.

    ``config_home()`` (``_common/_paths.py``) honours ``XDG_CONFIG_HOME`` before
    ``HOME``/``Path.home()``, so pointing it at a per-test tmp dir guarantees no
    test reads or writes the real ``~/.config/brain`` registry (vaults list +
    default Brain pointer). The value lives in ``os.environ``, so any subprocess
    spawned with ``os.environ.copy()`` inherits the isolation too; subprocess
    tests that build a *clean* env (e.g. ``env={"PATH": ...}``) must not touch
    the registry, or must propagate ``XDG_CONFIG_HOME`` themselves.

    Using ``tmp_path/.config`` keeps in-process resolution consistent with any
    subprocess that instead isolates via ``HOME=tmp_path`` (both resolve to
    ``tmp_path/.config/brain``).
    """
    cfg = tmp_path / ".config"
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    # The upgrade rollback journal lives in the machine state home
    # (``$XDG_STATE_HOME`` or ``~/.local/state``); keep it off the developer's.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local" / "state"))
    return cfg


@pytest.fixture(autouse=True)
def _isolate_launcher_binary(monkeypatch):
    """Repair guidance must not depend on whether this machine has ``brain`` on PATH.

    Without a launcher the guidance names the vault's own ``command.py`` or
    ``repair.py`` forms; tests of the launcher form patch
    ``_repair_common.find_launcher_binary`` explicitly.
    """
    import _repair_common

    monkeypatch.setattr(_repair_common, "find_launcher_binary", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_runtime_role(monkeypatch):
    """Launch-owner decisions must not inherit a role from whatever started pytest."""
    monkeypatch.delenv("BRAIN_RUNTIME_ROLE", raising=False)


@pytest.fixture(autouse=True)
def _isolate_resolution_runtime(tmp_path, monkeypatch):
    """Keep machine-level resolver runtime writes out of the real home dir."""
    runtime = tmp_path / ".brain" / "resolution-runtime"
    monkeypatch.setenv("BRAIN_RESOLUTION_RUNTIME_DIR", str(runtime))
    return runtime


@pytest.fixture
def vault(tmp_path):
    """Create a minimal vault fixture in a temp directory."""
    bc = tmp_path / ".brain-core"
    bc.mkdir()
    (bc / "VERSION").write_text("1.2.3\n")
    (bc / "session-core.md").write_text("# Session Core\n")

    config = tmp_path / "_Config"
    config.mkdir()

    # Living types
    (tmp_path / "Wiki").mkdir()
    (tmp_path / "Designs").mkdir()
    (tmp_path / "Daily Notes").mkdir()

    # System dirs (should be excluded)
    (tmp_path / ".obsidian").mkdir()
    (tmp_path / "_Plugins").mkdir()

    # Temporal types
    temporal = tmp_path / "_Temporal"
    temporal.mkdir()
    (temporal / "Logs").mkdir()
    (temporal / "Plans").mkdir()
    (temporal / "Research").mkdir()
    (temporal / ".hidden").mkdir()  # should be excluded

    return tmp_path


@pytest.fixture
def bootstrap_vault(tmp_path):
    """Create a lightweight Brain vault root for launcher-safe bootstrap tests."""
    bc = tmp_path / ".brain-core"
    bc.mkdir()
    (bc / "VERSION").write_text("0.10.0\n", encoding="utf-8")
    (bc / "brain_mcp").mkdir()
    (bc / "brain_mcp" / "proxy.py").write_text("# stub\n", encoding="utf-8")
    (bc / "brain_mcp" / "server.py").write_text("# stub\n", encoding="utf-8")
    scripts_dir = bc / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "session.py").write_text("# stub\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(scope="session")
def command_vault_baseline(tmp_path_factory):
    """Assemble one installed command-test baseline and guard its immutability."""
    from command_vault import (
        assemble_command_vault_baseline,
        command_vault_source_hash,
        tree_hash,
        write_command_vault_clone_evidence,
    )

    source_hash = command_vault_source_hash(REPO_ROOT)
    cache_key = f"command-vault-{source_hash[:20]}"
    cache_root = tmp_path_factory.getbasetemp() / "command-vault-baselines" / cache_key
    cache_root.mkdir(parents=True, exist_ok=False)
    baseline = assemble_command_vault_baseline(
        cache_root / "vault",
        machine_state_root=cache_root / "machine-state",
        source_root=REPO_ROOT,
    )
    yield baseline
    write_command_vault_clone_evidence(
        baseline.evidence_path.with_name("clone-evidence.json")
    )
    assert tree_hash(baseline.vault_root) == baseline.immutable_hash, (
        "a command-vault test mutated the shared immutable baseline; request a "
        "command_vault_clone for filesystem or effect-boundary coverage"
    )


@pytest.fixture
def command_vault_clone(command_vault_baseline, tmp_path):
    """Return a fresh writable clone with isolated machine/effect state."""
    from command_vault import clone_command_vault

    return clone_command_vault(command_vault_baseline, tmp_path / "vault")


@pytest.fixture
def project(tmp_path):
    """Create a small external project/workspace directory."""
    project_dir = tmp_path / "my-project"
    project_dir.mkdir()
    return project_dir


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Redirect the user home to ``tmp_path`` so tests can write fake user configs.

    Sets both ``HOME`` (what most brain-core path logic reads, e.g.
    ``config_home()`` and the ``~/.brain`` managed runtime) and ``Path.home()``
    (for the few callers that use it directly). Patching only ``Path.home()`` —
    as this fixture once did — was ineffective for ``HOME``-based resolution.
    Registry isolation is already guaranteed by the autouse ``_isolate_config_home``;
    this fixture additionally redirects ``HOME`` for non-config home paths.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def wrapper_cli():
    """Run a top-level wrapper script as a subprocess against *vault*."""

    def run(vault, script_name, *args, env=None):
        merged_env = os.environ.copy()
        existing = merged_env.get("PYTHONPATH")
        merged_env["PYTHONPATH"] = (
            SCRIPTS_DIR if not existing else f"{SCRIPTS_DIR}{os.pathsep}{existing}"
        )
        # CLI wrapper tests exercise wrapper behaviour without provisioning a
        # real central runtime for every minimal fixture.  The skip-bootstrap
        # seam still verifies that the current interpreter satisfies the
        # wrapper's requested modules.
        merged_env.setdefault("BRAIN_SKIP_BOOTSTRAP", "1")
        if env:
            merged_env.update(env)
        script_path = REPO_ROOT / "src" / "brain-core" / "scripts" / script_name
        return subprocess.run(
            [sys.executable, str(script_path), *map(str, args)],
            cwd=vault,
            capture_output=True,
            text=True,
            env=merged_env,
            timeout=30,
        )

    return run


@pytest.fixture
def non_tmp_vault():
    """Vault directory outside the system temp dir.

    Uses a unique per-run directory under the repo's build artefacts by
    default. Temp-rooted worktrees can override the base path with
    ``BRAIN_TEST_NON_TMP_ROOT`` so the fixture remains meaningfully "non-temp"
    for path validation tests.
    """
    import shutil
    import uuid
    from pathlib import Path

    override = os.environ.get("BRAIN_TEST_NON_TMP_ROOT")
    base = Path(override).expanduser() if override else (Path(__file__).resolve().parents[1] / ".pytest-vaults")
    vault_dir = os.path.join(os.path.realpath(base), f"vault-{uuid.uuid4().hex[:8]}")
    os.makedirs(os.path.join(vault_dir, "Wiki"), exist_ok=True)
    os.makedirs(os.path.join(vault_dir, ".brain-core"), exist_ok=True)
    with open(os.path.join(vault_dir, ".brain-core", "VERSION"), "w") as f:
        f.write("1.0.0\n")
    with open(os.path.join(vault_dir, ".brain-core", "session-core.md"), "w") as f:
        f.write("# Session Core\n")
    yield vault_dir
    shutil.rmtree(vault_dir, ignore_errors=True)
