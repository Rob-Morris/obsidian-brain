"""Fixed root systemd boundary; selected Brain/application code runs only as its account."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time

from .file_lock import exclusive_file_lock
from .file_transaction import FilePlan, apply_file_changes
# This installed, stdlib-only module owns the template/data contract. Never add
# the selected vault to root's sys.path or import its implementation here.
from _command_interface.remote_managed import LinuxServiceAccount, UnitInstallationPlan, render_service_unit


_SYSTEMCTL = Path("/usr/bin/systemctl")
_ANALYZE = Path("/usr/bin/systemd-analyze")
_BUSCTL = Path("/usr/bin/busctl")
_RUNUSER = Path("/usr/sbin/runuser")
_PYTHON = Path("/usr/bin/python3")
_UNIT_DIRECTORY = Path("/etc/systemd/system")
_COORDINATION = Path("/run/brain-remote-units")
_ENVIRONMENT = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "SYSTEMD_PAGER": "cat"}
_MAX_PACKET = 65536
_BUS = "org.freedesktop.systemd1"
_UNIT_PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath", "DropInPaths", "NeedDaemonReload")
_SERVICE_PROPERTIES = ("User", "Group", "Type", "KillMode", "KillSignal", "SendSIGKILL", "TimeoutStopUSec", "Restart", "UMask", "NoNewPrivileges", "ProtectControlGroups", "Delegate", "CapabilityBoundingSet", "WorkingDirectory", "Environment", "ExecStartEx", "MainPID", "ControlGroup")


class PrivilegedUnitError(RuntimeError):
    """Safe refusal/uncertainty facts; no native stderr, plan text or key is reflected."""
    def __init__(self, code, *, completed=(), possible=(), surviving_paths=()):
        self.code, self.completed, self.possible = code, tuple(completed), tuple(possible)
        self.surviving_paths = tuple(surviving_paths)
        self.inspection_required = bool(self.completed or self.possible or self.surviving_paths)
        super().__init__({
            "authority": "Fresh non-root administrator/account preflight was refused or changed.",
            "invalid": "Managed unit request or protected native layout is invalid.",
            "conflict": "Managed unit preview changed or unowned unit configuration is present; inspect and preview again.",
            "busy": "The service still owns its generation; finish stop/drain or explicit reconciliation first.",
            "native": "A native unit transition could not be confirmed; inspect exact unit and file state before retrying.",
            "root": "This fixed system-unit operation requires explicit root execution on Linux.",
        }[code])


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _unique(pairs):
    value = {}
    for name, item in pairs:
        if name in value:
            raise PrivilegedUnitError("invalid")
        value[name] = item
    return value


def _invalid_constant(_value):
    raise ValueError()


def _json(raw):
    if not isinstance(raw, bytes) or len(raw) > _MAX_PACKET:
        raise PrivilegedUnitError("invalid")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
            parse_constant=_invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise PrivilegedUnitError("invalid") from None


def _root():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise PrivilegedUnitError("root")


def _protected(path, *, uid, directory=False, private=False):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise PrivilegedUnitError("invalid")
    # Canonical ancestors may be other users' homes, but cannot be redirected.
    for item in (path, *path.parents):
        if item.is_symlink():
            raise PrivilegedUnitError("invalid")
    info = path.stat(follow_symlinks=False)
    correct = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not correct or info.st_uid != uid or info.st_mode & (0o077 if private else 0o022)
            or not directory and info.st_nlink != 1):
        raise PrivilegedUnitError("invalid")
    return info


def _root_directory(path):
    for directory in (Path(path), *Path(path).parents):
        _protected(directory, uid=0, directory=True)


def _command(path):
    # /usr/bin/python3 may be the distribution's ordinary root-owned symlink.
    resolved = path.resolve(strict=True)
    _protected(resolved, uid=0)
    _root_directory(resolved.parent)
    if not os.access(resolved, os.X_OK):
        raise PrivilegedUnitError("invalid")
    return str(resolved)


def _bounded_process(argv, *, environment=None, packet=None, timeout=10):
    """Private process boundary, only called with the fixed operations below.

    Stdout is bounded while reading; stderr is discarded rather than reflected.
    Termination on protocol timeout affects this CLI/preflight helper, never a
    service PID/process group or the actual accepted service workers.
    """
    if packet is not None and len(packet) > 32768:
        raise PrivilegedUnitError("invalid")
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(argv, stdin=subprocess.PIPE if packet is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment or _ENVIRONMENT, close_fds=True)
    try:
        output, offset = bytearray(), 0
        try:
            with selectors.DefaultSelector() as selected:
                os.set_blocking(child.stdout.fileno(), False)
                selected.register(child.stdout, selectors.EVENT_READ)
                if packet is not None:
                    os.set_blocking(child.stdin.fileno(), False)
                    selected.register(child.stdin, selectors.EVENT_WRITE)
                while selected.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PrivilegedUnitError("native")
                    events = selected.select(remaining)
                    if not events:
                        raise PrivilegedUnitError("native")
                    for key, _mask in events:
                        if key.fileobj is child.stdin:
                            offset += os.write(child.stdin.fileno(), packet[offset:offset + 4096])
                            if offset == len(packet):
                                selected.unregister(child.stdin)
                                child.stdin.close()
                        else:
                            block = os.read(child.stdout.fileno(), 4096)
                            if not block:
                                selected.unregister(child.stdout)
                            elif len(output) + len(block) > _MAX_PACKET:
                                raise PrivilegedUnitError("native")
                            else:
                                output.extend(block)
            code = child.wait(timeout=max(0.001, deadline - time.monotonic()))
            return code, bytes(output)
        except BaseException:
            # These are bounded read-only helper/systemctl client processes.
            # No signal is sent to the service or arbitrary caller-selected PID.
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
            raise
    finally:
        # Popen.__exit__ waits without a deadline; native helper uncertainty must
        # remain bounded instead of acquiring an unbounded implicit wait here.
        for stream in (child.stdin, child.stdout):
            if stream is not None:
                stream.close()


def _account(plan):
    import pwd
    import grp
    native = pwd.getpwnam(plan.account_name)
    groups = tuple(sorted(set(os.getgrouplist(native.pw_name, native.pw_gid))))
    if (native.pw_uid == 0 or (native.pw_uid, native.pw_gid, native.pw_dir)
            != (plan.uid, plan.gid, str(plan.home)) or grp.getgrgid(native.pw_gid).gr_name != plan.group):
        raise PrivilegedUnitError("authority")
    _protected(plan.home, uid=plan.uid, directory=True)
    _protected(plan.state_directory, uid=plan.uid, directory=True, private=True)
    root = plan.vault_root.stat(follow_symlinks=False)
    if (plan.vault_root.resolve() != plan.vault_root or not stat.S_ISDIR(root.st_mode)
            or (root.st_dev, root.st_ino) != plan.root_identity):
        raise PrivilegedUnitError("authority")
    executable = plan.executable.stat(follow_symlinks=False)
    if (plan.executable.resolve() != plan.executable or not stat.S_ISREG(executable.st_mode)
            or not executable.st_mode & 0o111):
        raise PrivilegedUnitError("authority")
    stamp = (executable.st_dev, executable.st_ino, executable.st_mode, executable.st_size,
             executable.st_mtime_ns, executable.st_ctime_ns)
    account = LinuxServiceAccount(native.pw_name, native.pw_uid, native.pw_gid, plan.group,
        groups, plan.home, plan.executable, stamp)
    if account.revision != plan.account_revision:
        raise PrivilegedUnitError("authority")
    expected = render_service_unit(account, resource_id=plan.resource_id,
        state_directory=plan.state_directory, vault_root=plan.vault_root)
    if expected != plan.unit_text:
        raise PrivilegedUnitError("conflict")
    return account


def _fresh_preflight(plan, operator_key_file, *, generation=False):
    account = _account(plan)
    key = Path(operator_key_file)
    if not key.is_absolute():
        raise PrivilegedUnitError("invalid")
    packet = {"mode": "unit-generation-check" if generation else "unit-preview",
        "operator_key_file": str(key), "state_directory": str(plan.state_directory), "unit_action": plan.action}
    environment = {**_ENVIRONMENT, "HOME": str(account.home), "USERPROFILE": str(account.home),
        "USER": account.name, "LOGNAME": account.name, "XDG_CONFIG_HOME": str(account.home / ".config"),
        "XDG_STATE_HOME": str(account.home / ".local/state")}
    helper = plan.vault_root / ".brain-core/scripts/remote_admin.py"
    argv = [_command(_RUNUSER), "-u", account.name, "--", _command(_PYTHON), "-I", str(helper),
        "--vault", str(plan.vault_root), "--command", "remote.setup", "--dry-run"]
    code, raw = _bounded_process(argv, environment=environment,
        packet=json.dumps(packet, separators=(",", ":")).encode("utf-8"), timeout=30)
    value = _json(raw)
    expected_fields = {"status", "kind", "revision", "plan"} | ({"no_undrained_generations"} if generation else set())
    if (code or not isinstance(value, dict) or set(value) != expected_fields or value["status"] != "ok"
            or value["kind"] != ("unit-generation-check" if generation else "unit-plan")
            or value["revision"] != plan.revision
            or UnitInstallationPlan.from_wire(value["plan"]) != plan
            or generation and value["no_undrained_generations"] is not True):
        raise PrivilegedUnitError("authority")
    return account


def _file_observation(plan, files):
    _root_directory(_UNIT_DIRECTORY)
    files.observe_directory(_UNIT_DIRECTORY)
    path = _UNIT_DIRECTORY / plan.unit
    try:
        info = _protected(path, uid=0)
    except FileNotFoundError:
        info = None
    raw = files.read_bytes(path)
    if raw is not None and raw != plan.unit_text.encode("utf-8"):
        raise PrivilegedUnitError("conflict")
    if (raw is None) != (info is None):
        raise PrivilegedUnitError("conflict")
    return {"present": raw is not None, "digest": None if raw is None else "sha256:" + hashlib.sha256(raw).hexdigest(),
        "stamp": None if info is None else (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)}


def _bus_json(argv):
    code, raw = _bounded_process([_command(_BUSCTL), "--system", "--no-pager", "--json=short", "--timeout=5", *argv])
    if code:
        raise PrivilegedUnitError("native")
    return raw


def _properties(path, interface, names):
    lines = _bus_json(["get-property", _BUS, path, interface, *names]).splitlines()
    if len(lines) != len(names):
        raise PrivilegedUnitError("native")
    result = {}
    for name, line in zip(names, lines, strict=True):
        value = _json(line)
        if not isinstance(value, dict) or set(value) != {"type", "data"}:
            raise PrivilegedUnitError("native")
        result[name] = value["data"]
    return result


def _manager_state(plan):
    # systemctl's small basic projection identifies an unloaded absent unit.
    code, raw = _bounded_process([_command(_SYSTEMCTL), "show", "--no-pager",
        "--property=LoadState", plan.unit])
    if raw == b"LoadState=not-found\n" and code in {0, 4}:
        return {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead", "UnitFileState": ""}
    if code or raw != b"LoadState=loaded\n":
        raise PrivilegedUnitError("conflict")
    found = _json(_bus_json(["call", _BUS, "/org/freedesktop/systemd1", _BUS + ".Manager", "GetUnit", "s", plan.unit]))
    if (not isinstance(found, dict) or set(found) != {"type", "data"} or found["type"] != "o"
            or not isinstance(found["data"], list) or len(found["data"]) != 1
            or not isinstance(found["data"][0], str)
            or not re.fullmatch(r"/org/freedesktop/systemd1/unit/[A-Za-z0-9_]+", found["data"][0])):
        raise PrivilegedUnitError("native")
    path = found["data"][0]
    unit = _properties(path, _BUS + ".Unit", _UNIT_PROPERTIES)
    service = _properties(path, _BUS + ".Service", _SERVICE_PROPERTIES)
    expected = {"User": plan.account_name, "Group": plan.group, "Type": "exec", "KillMode": "mixed",
        "KillSignal": 15, "SendSIGKILL": False, "TimeoutStopUSec": 2**64 - 1, "Restart": "no", "UMask": 0o077,
        "NoNewPrivileges": True, "ProtectControlGroups": True, "Delegate": False,
        "CapabilityBoundingSet": 0, "WorkingDirectory": str(plan.vault_root)}
    if (unit["Id"] != plan.unit or unit["LoadState"] != "loaded" or unit["DropInPaths"] != []
            or unit["FragmentPath"] != str(_UNIT_DIRECTORY / plan.unit) or unit["NeedDaemonReload"] is not False
            or any(type(service[key]) is not type(value) or service[key] != value for key, value in expected.items())):
        raise PrivilegedUnitError("conflict")
    required_environment = ["HOME=" + str(plan.home), "XDG_CONFIG_HOME=" + str(plan.home / ".config"),
        "XDG_STATE_HOME=" + str(plan.home / ".local/state"), "BRAIN_MANAGED_UNIT=" + plan.unit]
    if service["Environment"] != required_environment:
        raise PrivilegedUnitError("conflict")
    commands = service["ExecStartEx"]
    argv = [str(plan.executable), "--vault", str(plan.vault_root), "remote", "serve", "--state", str(plan.state_directory)]
    if (not isinstance(commands, list) or len(commands) != 1 or not isinstance(commands[0], list)
            or len(commands[0]) != 10 or commands[0][:3] != [str(plan.executable), argv, ["no-env-expand"]]):
        raise PrivilegedUnitError("conflict")
    # Timestamps are observational, not part of the stable policy revision.
    return {**unit, **{key: value for key, value in service.items() if key != "ExecStartEx"},
        "ExecStart": commands[0][:3]}


@dataclass(frozen=True, slots=True)
class PrivilegedUnitPreview:
    """Read-only observation of the exact owned unit file and effective systemd policy,
    bound to the unprivileged plan. The preview creates no coordination state or
    manager mutation.
    """
    plan_revision: str
    file: dict
    manager: dict

    @property
    def revision(self):
        """Bind actual protected unit-file identity and observed manager state to the
        reviewed plan, so apply refuses changes after preview.
        """
        return _digest({"schema": "brain.privileged-unit-preview/1", **asdict(self)})

    def to_wire(self):
        """Return bounded review facts and their revision; no private operator key or
        arbitrary native output is included.
        """
        return {"schema": "brain.privileged-unit-preview/1", **asdict(self), "revision": self.revision}


@dataclass(frozen=True, slots=True)
class UnitTransition:
    """Confirmed native submission stages plus observed unit state. Running is a
    manager observation, not remote readiness; draining and uncertain transitions
    never certify completed service work.
    """
    action: str
    unit: str
    installed: bool
    enabled: bool
    running: bool
    draining: bool
    completed: tuple[str, ...]
    manager: dict

    def to_wire(self):
        """Expose the fixed native transition facts without converting startup
        submission or manager activity into an application health claim.
        """
        return asdict(self)


def _validated_plan(plan):
    if not isinstance(plan, UnitInstallationPlan):
        raise PrivilegedUnitError("invalid")
    try:
        if UnitInstallationPlan.from_wire(plan.to_wire()) != plan:
            raise PrivilegedUnitError("invalid")
    except (ValueError, TypeError, KeyError):
        raise PrivilegedUnitError("invalid") from None
    return plan


def preview_unit(plan: UnitInstallationPlan, *, operator_key_file) -> PrivilegedUnitPreview:
    """Require explicit Linux root execution, fresh non-root administrative preflight
    and exact protected unit policy before returning a native preview. No unit,
    manager or coordination mutation occurs.
    """
    _root()
    _validated_plan(plan)
    try:
        _fresh_preflight(plan, operator_key_file)
        files = FilePlan()
        observed = _file_observation(plan, files)
        manager = _manager_state(plan)
        if plan.action in {"enable", "start", "stop"} and (not observed["present"] or manager["LoadState"] != "loaded"):
            raise PrivilegedUnitError("conflict")
        if not observed["present"] and manager["LoadState"] != "not-found":
            raise PrivilegedUnitError("conflict")
        files.validate()
        return PrivilegedUnitPreview(plan.revision, observed, manager)
    except PrivilegedUnitError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise PrivilegedUnitError("invalid") from None
    except subprocess.SubprocessError:
        raise PrivilegedUnitError("native") from None


@contextmanager
def _apply_lock(plan):
    _root_directory(_COORDINATION.parent)
    try:
        _COORDINATION.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _protected(_COORDINATION, uid=0, directory=True, private=True)
    with exclusive_file_lock(_COORDINATION / (plan.resource_id + ".lock"), timeout=10,
            follow_symlinks=False, create_parent=False, single_link=True, expected_uid=0):
        yield


@contextmanager
def _serving_exclusion(plan, operator_key_file):
    _protected(plan.state_directory, uid=plan.uid, directory=True, private=True)
    lock_path = plan.state_directory / "service.lock"
    before = _protected(lock_path, uid=plan.uid, private=True)
    try:
        with exclusive_file_lock(lock_path, timeout=0, create=False,
                follow_symlinks=False, create_parent=False, single_link=True, expected_uid=plan.uid):
            after = _protected(lock_path, uid=plan.uid, private=True)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise PrivilegedUnitError("busy")
            _fresh_preflight(plan, operator_key_file, generation=True)
            yield
    except PrivilegedUnitError:
        raise
    except (OSError, RuntimeError):
        raise PrivilegedUnitError("busy") from None


def _native(action, unit=None):
    arguments = {"reload": ["daemon-reload"], "enable": ["enable", unit],
        "disable": ["disable", unit], "start": ["start", "--no-block", unit],
        "stop": ["stop", "--no-block", unit]}[action]
    code, _raw = _bounded_process([_command(_SYSTEMCTL), *arguments])
    if code:
        raise PrivilegedUnitError("native")


def _make_unit_readable(path):
    """Only this exact protected root-owned unit becomes public, never a key/state file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
            raise PrivilegedUnitError("conflict")
        os.fchmod(descriptor, 0o644)
    finally:
        os.close(descriptor)


def _transition(plan, operator_key_file):
    completed, possible = [], []
    files = FilePlan()
    observed = _file_observation(plan, files)
    path = _UNIT_DIRECTORY / plan.unit
    def current():
        _fresh_preflight(plan, operator_key_file)
        files.validate_dependencies()
    try:
        if plan.action == "install":
            if not observed["present"]:
                files.write_text(path, plan.unit_text)
                apply_file_changes(files.changes(), before_write=current)
                completed.append("unit-file-written")
                _make_unit_readable(path)
                completed.append("unit-file-public-mode")
            current()
            possible.append("unit-verification")
            code, _raw = _bounded_process([_command(_ANALYZE), "verify", str(path)], timeout=15)
            if code:
                raise PrivilegedUnitError("native")
            completed.append(possible.pop())
            current()
            possible.append("manager-reload")
            _native("reload")
            completed.append(possible.pop())
        elif plan.action == "enable":
            current()
            possible.append("unit-enable")
            _native("enable", plan.unit)
            completed.append(possible.pop())
        elif plan.action == "start":
            current()
            possible.append("unit-start-request")
            _native("start", plan.unit)
            completed.append(possible.pop())
        elif plan.action == "stop":
            current()
            possible.append("unit-stop-request")
            _native("stop", plan.unit)
            completed.append(possible.pop())
        else:
            if observed["present"]:
                current()
                possible.append("unit-disable")
                _native("disable", plan.unit)
                completed.append(possible.pop())
                files.delete(path)
                apply_file_changes(files.changes(), before_write=current)
                completed.append("unit-file-removed")
                current()
                possible.append("manager-reload")
                _native("reload")
                completed.append(possible.pop())
        after_files = FilePlan()
        after = _file_observation(plan, after_files)
        manager = _manager_state(plan)
        if (plan.action in {"install", "enable", "start"} and manager["LoadState"] != "loaded"
                or plan.action == "enable" and manager["UnitFileState"] != "enabled"
                or plan.action == "remove" and (after["present"] or manager["LoadState"] != "not-found")):
            raise PrivilegedUnitError("native")
        return UnitTransition(plan.action, plan.unit, after["present"],
            manager["UnitFileState"] in {"enabled", "enabled-runtime"},
            manager["ActiveState"] in {"active", "reloading"}, manager["ActiveState"] == "deactivating",
            tuple(completed), manager)
    except BaseException as error:
        # FilePlan reports surviving paths itself; manager effects do not roll back.
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            error.completed_unit_stages, error.possible_unit_stages = tuple(completed), tuple(possible)
            raise
        raise PrivilegedUnitError("native", completed=completed,
            possible=(*possible, "inspect-unit-file-and-manager"),
            surviving_paths=getattr(error, "surviving_paths", ())) from None


def apply_unit(plan: UnitInstallationPlan, *, operator_key_file, expected_revision) -> UnitTransition:
    """Revalidate the exact native preview under root-owned coordination, then perform
    only the requested owned-unit action. File changes require serving exclusion and
    completed drain evidence; start/stop submission never kills workers or implies
    remote readiness.
    """
    _root()
    _validated_plan(plan)
    if not isinstance(expected_revision, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_revision):
        raise PrivilegedUnitError("invalid")
    _fresh_preflight(plan, operator_key_file)
    attempted, result = False, None
    try:
        with _apply_lock(plan):
            preview = preview_unit(plan, operator_key_file=operator_key_file)
            if preview.revision != expected_revision:
                raise PrivilegedUnitError("conflict")
            changing_file = plan.action == "remove" or plan.action == "install" and not preview.file["present"]
            if changing_file:
                if preview.manager["ActiveState"] not in {"inactive", "failed"}:
                    raise PrivilegedUnitError("busy")
                with _serving_exclusion(plan, operator_key_file):
                    if preview_unit(plan, operator_key_file=operator_key_file).revision != expected_revision:
                        raise PrivilegedUnitError("conflict")
                    attempted = True
                    result = _transition(plan, operator_key_file)
            else:
                attempted = True
                result = _transition(plan, operator_key_file)
        return result
    except PrivilegedUnitError as error:
        if not attempted or error.inspection_required:
            raise
        raise PrivilegedUnitError("native", completed=() if result is None else result.completed,
            possible=("inspect-unit-file-manager-and-lock-cleanup",)) from None
    except (OSError, RuntimeError):
        if not attempted:
            raise PrivilegedUnitError("invalid") from None
        raise PrivilegedUnitError("native", completed=() if result is None else result.completed,
            possible=("inspect-unit-file-manager-and-lock-cleanup",)) from None
