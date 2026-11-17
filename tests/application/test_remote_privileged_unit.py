"""Fixed manager boundary checks; kernel root/NSS facts are isolated explicitly.

These tests do not certify native Ubuntu, systemd or privilege delegation.
"""

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from _bootstrap import remote_unit as unit
from _bootstrap.file_lock import exclusive_file_lock, MutationLockError
from _command_interface.remote_managed import LinuxServiceAccount, UnitInstallationPlan, unit_name, render_service_unit


FRESH_PREFLIGHT = unit._fresh_preflight


pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux root boundary with POSIX fd fixtures")


class Manager:
    def __init__(self, plan):
        self.plan, self.loaded, self.enabled = plan, False, False
        self.active, self.calls, self.fail, self.dropins, self.flags = "inactive", [], None, [], ["no-env-expand"]
        self.start_state = "activating"
        self.collected = False

    def run(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[0] == str(unit._ANALYZE):
            assert argv == [str(unit._ANALYZE), "verify", str(unit._UNIT_DIRECTORY / self.plan.unit)]
            return 0, b""
        if argv[0] == str(unit._SYSTEMCTL):
            operation = argv[1]
            if operation == "show":
                return (0 if self.loaded else 4), b"LoadState=loaded\n" if self.loaded else b"LoadState=not-found\n"
            if operation == self.fail:
                return 1, b"untrusted backend error must not be reflected"
            if operation == "daemon-reload":
                self.loaded = (unit._UNIT_DIRECTORY / self.plan.unit).exists()
            elif operation == "enable":
                assert argv == [str(unit._SYSTEMCTL), "enable", self.plan.unit]
                self.enabled = True
            elif operation == "disable":
                assert argv == [str(unit._SYSTEMCTL), "disable", self.plan.unit]
                self.enabled = False
            elif operation == "start":
                assert argv == [str(unit._SYSTEMCTL), "start", "--no-block", self.plan.unit]
                self.active = self.start_state
            elif operation == "stop":
                assert argv == [str(unit._SYSTEMCTL), "stop", "--no-block", self.plan.unit]
                self.active = "deactivating"
            else:
                pytest.fail("arbitrary systemctl action")
            return 0, b""
        assert argv[:6] == [str(unit._BUSCTL), "--system", "--no-pager", "--json=short", "--timeout=5", argv[5]]
        if argv[5] == "call":
            assert argv[-3:] == ["GetUnit", "s", self.plan.unit]
            if self.collected:
                return 1, b""
            return 0, json.dumps({"type": "o", "data": ["/org/freedesktop/systemd1/unit/exact"]}).encode()
        assert argv[5] == "get-property"
        if self.collected:
            expected = "/org/freedesktop/systemd1/unit/brain_2dremote_2d" + self.plan.resource_id.replace("-", "_2d") + "_2eservice"
            assert argv[7] == expected
        values = self.properties()
        return 0, b"\n".join(json.dumps({"type": "fixture", "data": values[name]}).encode() for name in argv[9:]) + b"\n"

    def properties(self):
        plan = self.plan
        return {"Id": plan.unit, "LoadState": "loaded", "ActiveState": self.active,
            "SubState": {"inactive": "dead", "failed": "failed", "activating": "start", "active": "running", "reloading": "reload", "deactivating": "stop-sigterm"}[self.active], "UnitFileState": "enabled" if self.enabled else "disabled",
            "FragmentPath": str(unit._UNIT_DIRECTORY / plan.unit), "DropInPaths": self.dropins, "NeedDaemonReload": False,
            "User": plan.account_name, "Group": plan.group, "Type": "exec", "KillMode": "mixed", "KillSignal": 15,
            "SendSIGKILL": False, "TimeoutStopUSec": 2**64 - 1, "Restart": "no", "UMask": 0o077,
            "NoNewPrivileges": True, "ProtectControlGroups": True, "Delegate": False, "CapabilityBoundingSet": 0,
            "WorkingDirectory": str(plan.vault_root), "Environment": ["HOME=" + str(plan.home),
                "XDG_CONFIG_HOME=" + str(plan.home / ".config"), "XDG_STATE_HOME=" + str(plan.home / ".local/state"), "BRAIN_MANAGED_UNIT=" + plan.unit],
            "ExecStartEx": [[str(plan.executable), [str(plan.executable), "--vault", str(plan.vault_root), "remote", "serve", "--state", str(plan.state_directory)],
                self.flags, 0, 0, 0, 0, 0, 0, 0]], "MainPID": 123 if self.active in {"active", "reloading", "deactivating"} else 0, "ControlGroup": ""}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    if os.getuid() == 0:
        pytest.skip("manager simulation requires a non-root file owner; native root certification is separate")
    home, state, vault = (tmp_path / name for name in ("home", "state", "vault"))
    for path in (home, state, vault):
        path.mkdir(mode=0o700)
    service_lock = state / "service.lock"
    service_lock.touch(mode=0o600)
    executable = home / "brain"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    observed = executable.stat()
    stamp = (observed.st_dev, observed.st_ino, observed.st_mode, observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns)
    account = LinuxServiceAccount("brainfixture", os.getuid(), os.getgid(), "fixturegroup", (os.getgid(),), home, executable, stamp)
    resource = str(uuid4())
    plan = UnitInstallationPlan("install", state, vault, (vault.stat().st_dev, vault.stat().st_ino), resource,
        "sha256:" + "1" * 64, "administrator", "sha256:" + "2" * 64, account.name, account.revision,
        account.uid, account.gid, account.group, account.home, account.executable, unit_name(resource),
        render_service_unit(account, resource_id=resource, state_directory=state, vault_root=vault), "sha256:" + "3" * 64)
    units = tmp_path / "system"
    units.mkdir()
    monkeypatch.setattr(unit, "_UNIT_DIRECTORY", units)
    monkeypatch.setattr(unit, "_COORDINATION", tmp_path / "coordination")
    monkeypatch.setattr(unit, "_root", lambda: None)
    protected = unit._protected
    monkeypatch.setattr(unit, "_protected", lambda path, *, uid, **flags:
        protected(path, uid=os.getuid() if uid == 0 else uid, **flags))
    monkeypatch.setattr(unit, "_root_directory", lambda path: protected(path, uid=os.getuid(), directory=True))
    monkeypatch.setattr(unit, "_command", str)
    monkeypatch.setattr(unit, "_make_unit_readable", lambda path: path.chmod(0o644))
    def lock(path, **kwargs):
        if kwargs.get("expected_uid") == 0:
            kwargs["expected_uid"] = os.getuid()
        return exclusive_file_lock(path, **kwargs)
    monkeypatch.setattr(unit, "exclusive_file_lock", lock)
    probes = []
    def probe(selected, key, *, generation=False):
        assert selected.resource_id == resource and str(key) == "/private/operator-key"
        probes.append(generation)
        return account
    monkeypatch.setattr(unit, "_fresh_preflight", probe)
    manager = Manager(plan)
    monkeypatch.setattr(unit, "_bounded_process", manager.run)
    return SimpleNamespace(plan=plan, account=account, manager=manager, probes=probes, path=units / plan.unit, key=Path("/private/operator-key"))


def apply(machine, action):
    plan = replace(machine.plan, action=action)
    preview = unit.preview_unit(plan, operator_key_file=machine.key)
    return unit.apply_unit(plan, operator_key_file=machine.key, expected_revision=preview.revision)


def test_install_enable_stop_and_remove_are_distinct_and_never_start_or_kill(machine):
    before = set(machine.path.parent.iterdir())
    preview = unit.preview_unit(machine.plan, operator_key_file=machine.key)
    assert set(machine.path.parent.iterdir()) == before and not unit._COORDINATION.exists()
    installed = apply(machine, "install")
    assert installed.installed and not installed.enabled and not installed.running
    assert machine.path.read_text() == machine.plan.unit_text and stat.S_IMODE(machine.path.stat().st_mode) == 0o644
    enabled = apply(machine, "enable")
    assert enabled.enabled and not enabled.running
    stopped = apply(machine, "stop")
    assert not stopped.running and stopped.draining
    with pytest.raises(unit.PrivilegedUnitError) as still_owned:
        apply(machine, "remove")
    assert still_owned.value.code == "busy" and machine.path.exists()
    machine.manager.active = "inactive"
    removed = apply(machine, "remove")
    assert not removed.installed and not removed.running and not machine.path.exists()
    assert any(machine.probes)
    operations = [argv[1:] for argv, _kwargs in machine.manager.calls if argv[0] == str(unit._SYSTEMCTL)]
    assert not any("start" in values or "restart" in values or "kill" in values for values in operations)


def test_stale_root_preview_is_refused_before_any_manager_mutation(machine):
    preview = unit.preview_unit(machine.plan, operator_key_file=machine.key)
    machine.path.write_text("foreign unit\n")
    before = list(machine.manager.calls)
    with pytest.raises(unit.PrivilegedUnitError):
        unit.apply_unit(machine.plan, operator_key_file=machine.key, expected_revision=preview.revision)
    assert machine.path.read_text() == "foreign unit\n" and machine.manager.calls == before


def test_inactive_unit_inspection_survives_collection_between_native_queries(machine):
    machine.manager.collected = True
    installed = apply(machine, "install")
    assert installed.installed and not installed.running
    preview = unit.preview_unit(machine.plan, operator_key_file=machine.key)
    assert preview.manager["ActiveState"] == "inactive"
    bus_calls = [argv for argv, _kwargs in machine.manager.calls if argv[0] == str(unit._BUSCTL)]
    assert bus_calls and all(argv[5] == "get-property" for argv in bus_calls)


@pytest.mark.parametrize("change", ["drop-in", "privileged", "env-expansion"])
def test_effective_manager_policy_refuses_override_or_privileged_exec_before_enable(machine, change):
    apply(machine, "install")
    if change == "drop-in":
        machine.manager.dropins = ["/etc/systemd/system/override.conf"]
    else:
        machine.manager.flags = ["privileged"] if change == "privileged" else []
    with pytest.raises(unit.PrivilegedUnitError) as refused:
        apply(machine, "enable")
    assert refused.value.code == "conflict" and not machine.manager.enabled


def test_reload_failure_reports_surviving_file_and_possible_manager_effect_without_rollback(machine):
    machine.manager.fail = "daemon-reload"
    with pytest.raises(unit.PrivilegedUnitError) as failed:
        apply(machine, "install")
    assert machine.path.read_text() == machine.plan.unit_text
    assert "unit-file-written" in failed.value.completed and "manager-reload" in failed.value.possible
    assert failed.value.inspection_required and "untrusted backend" not in str(failed.value)


def test_live_serving_lock_refuses_remove_and_preserves_all_unit_bytes(machine):
    apply(machine, "install")
    original = machine.path.read_bytes()
    with exclusive_file_lock(machine.plan.state_directory / "service.lock", timeout=0, create=False):
        with pytest.raises(unit.PrivilegedUnitError) as blocked:
            apply(machine, "remove")
    assert blocked.value.code == "busy" and machine.path.read_bytes() == original


def test_missing_service_lock_is_not_recreated_by_root_admission(machine):
    (machine.plan.state_directory / "service.lock").unlink()
    with pytest.raises((unit.PrivilegedUnitError, OSError)):
        apply(machine, "install")
    assert not (machine.plan.state_directory / "service.lock").exists() and not machine.path.exists()


def test_invalid_resource_or_root_account_refuses_before_coordination_or_native_effect(machine):
    for invalid in (replace(machine.plan, resource_id="../foreign"), replace(machine.plan, uid=0)):
        with pytest.raises(unit.PrivilegedUnitError):
            unit.apply_unit(invalid, operator_key_file=machine.key, expected_revision="stale")
    assert not unit._COORDINATION.exists() and not machine.path.exists()


def test_canonical_expected_uid_guard_precedes_chmod_and_missing_endpoint_creation(tmp_path):
    path = tmp_path / "lock"
    path.write_bytes(b"")
    path.chmod(0o640)
    with pytest.raises(MutationLockError):
        with exclusive_file_lock(path, create=False, expected_uid=os.getuid()):
            pytest.fail("nonprivate lock admitted")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    path.chmod(0o600)
    with pytest.raises(MutationLockError):
        with exclusive_file_lock(path, create=False, expected_uid=os.getuid() + 1):
            pytest.fail("foreign lock admitted")
    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        with exclusive_file_lock(missing, create=False):
            pytest.fail("missing lock admitted")
    assert not missing.exists()


def test_nonroot_process_cannot_enter_native_manager_boundary(monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("actual non-root entry refusal")
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(unit.PrivilegedUnitError) as refused:
        unit._root()
    assert refused.value.code == "root"


def test_fresh_preflight_runs_only_fixed_helper_as_nonroot_account_and_keeps_key_off_argv(machine, monkeypatch):
    monkeypatch.setattr(unit, "_account", lambda _plan: machine.account)
    captured = []
    def process(argv, **kwargs):
        captured.append((argv, kwargs))
        return 0, json.dumps({"status": "ok", "kind": "unit-plan", "revision": machine.plan.revision,
            "plan": machine.plan.to_wire()}).encode()
    monkeypatch.setattr(unit, "_bounded_process", process)
    assert FRESH_PREFLIGHT(machine.plan, machine.key) == machine.account
    (argv, options), = captured
    assert argv[:6] == [str(unit._RUNUSER), "-u", machine.account.name, "--", str(unit._PYTHON), "-I"]
    assert argv[6:] == [str(machine.plan.vault_root / ".brain-core/scripts/remote_admin.py"),
        "--vault", str(machine.plan.vault_root), "--command", "remote.setup", "--dry-run"]
    assert str(machine.key) not in argv
    assert json.loads(options["packet"]) == {"mode": "unit-preview", "operator_key_file": str(machine.key),
        "state_directory": str(machine.plan.state_directory), "unit_action": "install"}
    assert options["environment"]["HOME"] == str(machine.account.home)
    assert not any(name.startswith("PYTHON") or name == "BRAIN_OPERATOR_KEY" for name in options["environment"])


def test_actual_bounded_process_preserves_complete_packet_and_refuses_excess_stdout():
    argv = [sys.executable, "-I", "-S", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
    code, response = unit._bounded_process(argv, packet=b'{"finite":true}', timeout=3)
    assert code == 0 and response == b'{"finite":true}'
    excessive = [sys.executable, "-I", "-S", "-c", "import sys; sys.stdout.buffer.write(b'x'*70000)"]
    with pytest.raises(unit.PrivilegedUnitError):
        unit._bounded_process(excessive, timeout=3)


def test_privileged_entry_refuses_nonroot_without_reflecting_private_input(tmp_path):
    import subprocess
    if os.geteuid() == 0:
        pytest.skip("actual non-root explicit root prerequisite refusal")
    entry = Path(__file__).resolve().parents[2] / "cli/_remote_unit.py"
    secret = "THIS-PRIVATE-INPUT-MUST-NOT-BE-REFLECTED"
    result = subprocess.run([sys.executable, "-I", "-S", "-B", str(entry)], input=secret,
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 4 and secret not in result.stdout + result.stderr
    frame = json.loads(result.stdout)
    assert frame["status"] == "error" and "root-owned system CLI" in frame["message"]


def test_privileged_contract_and_canonical_file_writer_are_stdlib_only(tmp_path):
    import subprocess
    repository = Path(__file__).resolve().parents[2]
    target = tmp_path / "atomic-probe"
    script = (
        "import sys\n"
        "class RejectOptional:\n"
        " def find_spec(self, fullname, path=None, target=None):\n"
        "  if fullname.split('.')[0] in {'mcp','httpx2','cryptography','truststore','yaml','ruamel'}:\n"
        "   raise RuntimeError('optional dependency in privileged closure')\n"
        "sys.meta_path.insert(0, RejectOptional())\n"
        f"sys.path.insert(0, {str(repository/'src/brain-core/scripts')!r})\n"
        "from _bootstrap import remote_unit\n"
        "from _bootstrap.file_transaction import FilePlan, apply_file_changes\n"
        "from pathlib import Path\n"
        f"target=Path({str(target)!r})\n"
        "plan=FilePlan(); plan.write_text(target, 'finite\\n'); apply_file_changes(plan.changes())\n"
        "assert target.read_text()=='finite\\n'\n"
    )
    completed = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script],
        capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0 and completed.stdout == "", completed.stderr


def test_public_command_proof_refuses_mutable_user_distribution_without_writes(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("actual mutable non-root distribution prerequisite refusal")
    import importlib.util
    entry = Path(__file__).resolve().parents[2] / "cli/_remote_unit.py"
    spec = importlib.util.spec_from_file_location("remote_unit_entry_probe", entry)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    distribution = tmp_path / "user-distribution"
    (distribution / "cli").mkdir(parents=True)
    (distribution / "cli/_remote_unit.py").write_bytes(entry.read_bytes())
    before = {str(path.relative_to(distribution)): path.read_bytes() for path in distribution.rglob("*") if path.is_file()}
    with pytest.raises((ValueError, OSError)):
        module.privileged_unit_command(distribution)
    after = {str(path.relative_to(distribution)): path.read_bytes() for path in distribution.rglob("*") if path.is_file()}
    assert after == before


def test_coordination_cleanup_failure_keeps_completed_native_effects_uncertain(machine, monkeypatch):
    original_lock = unit._apply_lock
    @contextmanager
    def failed_cleanup(plan):
        with original_lock(plan):
            yield
        raise OSError("private cleanup backend text must not escape")
    monkeypatch.setattr(unit, "_apply_lock", failed_cleanup)
    with pytest.raises(unit.PrivilegedUnitError) as failed:
        apply(machine, "install")
    assert machine.path.read_text() == machine.plan.unit_text
    assert "unit-file-written" in failed.value.completed
    assert failed.value.inspection_required and failed.value.possible
    assert "private cleanup backend" not in str(failed.value)


@pytest.mark.parametrize("observed", ["activating", "active", "failed", "deactivating"])
def test_explicit_start_reports_observed_state_without_claiming_remote_health(machine, observed):
    apply(machine, "install")
    machine.manager.start_state = observed
    transition = apply(machine, "start")
    assert transition.installed and not transition.enabled
    assert transition.completed == ("unit-start-request",)
    assert transition.manager["ActiveState"] == observed
    assert transition.running is (observed == "active")
    assert transition.draining is (observed == "deactivating")
    assert "ready" not in transition.to_wire()
    commands = [argv[1:] for argv, _kwargs in machine.manager.calls if argv[0] == str(unit._SYSTEMCTL)]
    assert ["start", "--no-block", machine.plan.unit] in commands
    assert not any("restart" in args or "kill" in args for args in commands)


def test_start_requires_existing_owned_loaded_unit_before_any_start_request(machine):
    with pytest.raises(unit.PrivilegedUnitError) as refused:
        apply(machine, "start")
    assert refused.value.code == "conflict"
    assert not any(argv[1] == "start" for argv, _kwargs in machine.manager.calls)


def test_start_does_not_hold_or_wait_for_serving_exclusion(machine):
    apply(machine, "install")
    with exclusive_file_lock(machine.plan.state_directory / "service.lock", timeout=0, create=False):
        transition = apply(machine, "start")
    assert transition.manager["ActiveState"] == "activating" and not transition.running
    assert transition.completed == ("unit-start-request",)


def test_ambiguous_start_client_failure_retains_possible_submission_and_never_kills(machine):
    apply(machine, "install")
    machine.manager.fail = "start"
    with pytest.raises(unit.PrivilegedUnitError) as failed:
        apply(machine, "start")
    assert failed.value.inspection_required and "unit-start-request" in failed.value.possible
    assert machine.path.exists()
    assert not any(argv[1] in {"stop", "kill", "restart"} for argv, _kwargs in machine.manager.calls)
