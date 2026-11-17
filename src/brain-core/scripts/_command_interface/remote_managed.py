"""Linux account/unit identity and stopped managed-generation evidence.

Only local trusted setup/serve/repair call these APIs. No user creation, privilege
switch, signal, firewall mutation or generic process-control framework exists.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from uuid import UUID

from _application.preparation import canonical_json, content_digest
from _bootstrap.paths import config_home, state_home


class ManagedHostError(ValueError):
    """A refusal when native account, unit or process evidence cannot establish the
    required managed-host fact.
    """


def _linux():
    if sys.platform != "linux":
        raise ManagedHostError("Managed service setup and reconciliation require Linux.")


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ManagedHostError("Managed service identity is invalid.")
    return value


def unit_name(resource_id):
    """Derive the single owned system-unit name from a canonical resource UUID;
    arbitrary unit names are never accepted as managed targets.
    """
    return "brain-remote-" + _uuid(resource_id) + ".service"


def _absolute(path):
    path = Path(path)
    if not path.is_absolute() or any(part == ".." for part in path.parts):
        raise ManagedHostError("An explicit absolute normalized path is required.")
    if any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise ManagedHostError("Managed paths contain unsupported control characters.")
    return path


@dataclass(frozen=True, slots=True)
class LinuxServiceAccount:
    """Observed existing non-root account and executable facts used to author one unit.
    This value neither creates an account nor grants access to a Brain.
    """
    name: str
    uid: int
    gid: int
    group: str
    groups: tuple[int, ...]
    home: Path
    executable: Path
    executable_stamp: tuple

    @property
    def revision(self):
        """Bind account IDs, supplementary groups, home and executable identity so a
        preview notices native account or launcher replacement.
        """
        return content_digest(canonical_json({"name": self.name, "uid": self.uid, "gid": self.gid,
            "group": self.group, "groups": self.groups, "home": str(self.home),
            "executable": str(self.executable), "executable_stamp": self.executable_stamp}))


def _unit_account_name(value):
    """User/Group are literal unit directives, not quoted path tokens."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", value):
        raise ManagedHostError("Choose existing service user/group accounts with simple local names.")
    return value


def inspect_service_account(name, *, vault_root, executable) -> LinuxServiceAccount:
    """Prove the chosen existing account by running setup AS that account."""
    _linux()
    import pwd
    import grp
    _unit_account_name(name)
    account = pwd.getpwnam(name)
    groups = tuple(sorted(set(os.getgrouplist(name, account.pw_gid))))
    if account.pw_uid == 0 or os.geteuid() != account.pw_uid or os.getegid() != account.pw_gid:
        raise ManagedHostError("Run setup as the chosen existing non-root service account; no automatic user/chown operation is performed.")
    if set(os.getgroups()) | {os.getegid()} != set(groups) | {account.pw_gid}:
        raise ManagedHostError("Current supplementary groups differ from the configured service account.")
    home = _absolute(account.pw_dir)
    information = home.stat(follow_symlinks=False)
    if not stat.S_ISDIR(information.st_mode) or information.st_uid != account.pw_uid or home.resolve() != home:
        raise ManagedHostError("The service account needs its existing owned canonical home.")
    if (Path(os.environ.get("HOME", "")) != home or config_home() != home / ".config"
            or state_home() != home / ".local/state"):
        raise ManagedHostError("Set HOME and XDG paths to the service account environment before setup.")
    root = _absolute(vault_root)
    for path, access in ((root, os.R_OK | os.W_OK | os.X_OK),
                         (root / ".brain", os.R_OK | os.W_OK | os.X_OK),
                         (root / ".brain-core", os.R_OK | os.X_OK)):
        if not os.access(path, access, effective_ids=True):
            raise ManagedHostError("The service account lacks actual access to the selected Brain.")
    executable = _absolute(executable)
    info = executable.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or executable.resolve() != executable
            or not os.access(executable, os.R_OK | os.X_OK, effective_ids=True)):
        raise ManagedHostError("An existing absolute executable Brain CLI is required.")
    stamp = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return LinuxServiceAccount(name, account.pw_uid, account.pw_gid, grp.getgrgid(account.pw_gid).gr_name,
        groups, home, executable, stamp)


def _unit_token(value):
    value = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ManagedHostError("Managed unit values contain unsupported control characters.")
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def render_service_unit(account: LinuxServiceAccount, *, resource_id, state_directory, vault_root):
    """Prepare a reviewable system unit; installing or starting it is separate apply."""
    name = unit_name(resource_id)
    user, group = _unit_account_name(account.name), _unit_account_name(account.group)
    state, root = _absolute(state_directory), _absolute(vault_root)
    # systemd's executor serialization strips a final space even if the unit
    # parser preserves it. Refuse that path before preparing any state.
    if str(root).endswith(' '):
        raise ManagedHostError("Managed service working directories cannot end in a space.")
    if any(character in str(account.executable) for character in "'\"\\"):
        raise ManagedHostError("Managed service executable paths cannot contain quotes or backslashes.")
    # WorkingDirectory is literal, unlike ExecStart/Environment tokens. A final
    # slash protects terminal backslashes from unit-file continuation.
    directory = str(root).replace('%', '%%').rstrip('/') + '/'
    # ':' disables ExecStart environment substitution; no shell is involved.
    return ("[Unit]\nDescription=Brain remote service\n"
        "Wants=network-online.target\nAfter=network.target network-online.target\n\n[Service]\n"
        "Type=exec\nUser=" + user + "\nGroup=" + group + "\n"
        "WorkingDirectory=" + directory + "\n"
        "Environment=" + _unit_token("HOME=" + str(account.home)) + "\n"
        "Environment=" + _unit_token("XDG_CONFIG_HOME=" + str(account.home / ".config")) + "\n"
        "Environment=" + _unit_token("XDG_STATE_HOME=" + str(account.home / ".local/state")) + "\n"
        "Environment=" + _unit_token("BRAIN_MANAGED_UNIT=" + name) + "\n"
        "ExecStart=:" + _unit_token(account.executable) + " --vault " + _unit_token(root) + " remote serve --state " + _unit_token(state) + "\n"
        "UMask=0077\nNoNewPrivileges=yes\nProtectControlGroups=yes\nDelegate=no\nCapabilityBoundingSet=\n"
        "KillMode=mixed\nKillSignal=SIGTERM\nSendSIGKILL=no\nTimeoutStopSec=infinity\nRestart=no\n"
        "\n[Install]\nWantedBy=multi-user.target\n")


@dataclass(frozen=True, slots=True)
class UnitInstallationPlan:
    """A non-root administrator's exact unit intent, carried as untrusted metadata to
    the fixed privileged entry. Root independently reconstructs the account/template
    and obtains fresh non-root preflight before mutating the unit.
    """
    action: str
    state_directory: Path
    vault_root: Path
    root_identity: tuple[int, int]
    resource_id: str
    configuration_revision: str
    administrator_id: str
    host_revision: str
    account_name: str
    account_revision: str
    uid: int
    gid: int
    group: str
    home: Path
    executable: Path
    unit: str
    unit_text: str
    installation_revision: str

    def to_wire(self):
        """Carry paths as data in the fixed private unit packet; no field is executable
        shell input or a substitute for root preflight.
        """
        return {name: str(value) if isinstance(value, Path) else value for name, value in asdict(self).items()}

    @property
    def revision(self):
        """Bind the complete requested unit action, native account and selected
        Brain/host facts to one reviewable preview.
        """
        return content_digest(canonical_json({"schema": "brain.remote-unit-plan/1", **self.to_wire()}))

    @classmethod
    def from_wire(cls, value):
        """Decode the closed private packet shape and canonical managed target. Parsing
        establishes a data contract only; root must still prove current account,
        administrator and owned-unit state.
        """
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ManagedHostError("Unit plan fields are invalid.")
        fields = dict(value)
        for name in ("state_directory", "vault_root", "home", "executable"):
            fields[name] = _absolute(fields[name])
        if not isinstance(fields["root_identity"], (list, tuple)):
            raise ManagedHostError("Unit plan root binding is invalid.")
        fields["root_identity"] = tuple(fields["root_identity"])
        if (fields["action"] not in {"install", "enable", "start", "stop", "remove"}
                or fields["unit"] != unit_name(fields["resource_id"])
                or type(fields["uid"]) is not int or fields["uid"] <= 0
                or type(fields["gid"]) is not int or fields["gid"] < 0
                or not isinstance(fields["unit_text"], str) or len(fields["unit_text"].encode("utf-8")) > 32768):
            raise ManagedHostError("Unit plan account/action or content is invalid.")
        return cls(**fields)


def _boot_id():
    return _uuid(Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def _process_start(pid):
    if type(pid) is not int or not 1 <= pid <= 2**31 - 1:
        raise ManagedHostError("Recorded process identity is invalid.")
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return None
    end = text.rfind(")")
    fields = text[end + 2:].split() if end >= 0 else []
    if len(fields) < 20 or not fields[19].isdigit():
        raise ManagedHostError("Kernel process identity could not be verified.")
    return int(fields[19])


def _require_cgroup_v2_mount():
    root = Path("/sys/fs/cgroup")
    if root.is_symlink() or root.resolve() != root or not (root / "cgroup.controllers").is_file():
        raise ManagedHostError("The host cgroup-v2 hierarchy is unavailable.")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    matched = []
    for line in mounts:
        before, separator, after = line.partition(" - ")
        fields = before.split()
        if separator and len(fields) > 4 and fields[4] == str(root):
            matched.append(after.split()[0])
    if matched != ["cgroup2"]:
        raise ManagedHostError("Recursive cgroup evidence is not the mounted cgroup-v2 hierarchy.")


def _unit_fragment(name, observed):
    path = Path(observed)
    if path != Path("/etc/systemd/system") / name:
        raise ManagedHostError("Managed unit fragment differs from its explicit installation target.")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ManagedHostError("Managed unit fragment is not a protected root-owned file.")
        raw = os.read(descriptor, 65537)
        if len(raw) > 65536:
            raise ManagedHostError("Managed unit fragment exceeds its size limit.")
        after = os.fstat(descriptor)
        named = path.stat(follow_symlinks=False)
        stamp = lambda value: (value.st_dev, value.st_ino, value.st_mode, value.st_uid,
            value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if stamp(info) != stamp(after) or stamp(after) != stamp(named):
            raise ManagedHostError("Managed unit fragment changed during verification.")
        return content_digest(raw)
    finally:
        os.close(descriptor)


def _unit_properties(name):
    if not re.fullmatch(r"brain-remote-[0-9a-f-]{36}\.service", name):
        raise ManagedHostError("Managed unit identity is invalid.")
    command = Path("/usr/bin/systemctl")
    info = command.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022):
        raise ManagedHostError("The trusted systemctl executable is unavailable.")
    names = ("LoadState", "ActiveState", "SubState", "MainPID", "User", "ControlGroup", "FragmentPath",
             "InvocationID", "KillMode", "SendSIGKILL", "ProtectControlGroups", "Delegate", "NoNewPrivileges")
    result = subprocess.run([str(command), "show", "--no-pager", "--property=" + ",".join(names), name],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C", "SYSTEMD_PAGER": "cat"})
    if result.returncode or len(result.stdout) > 16384:
        raise ManagedHostError("Managed unit state could not be verified.")
    pairs = [line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines()]
    if any(len(pair) != 2 for pair in pairs) or len({pair[0] for pair in pairs}) != len(pairs):
        raise ManagedHostError("Managed unit properties are ambiguous.")
    values = dict(pairs)
    if set(values) != set(names) or values["LoadState"] != "loaded":
        raise ManagedHostError("The exact managed system unit is not loaded.")
    if any(values[key] != expected for key, expected in {
        "KillMode": "mixed", "SendSIGKILL": "no", "ProtectControlGroups": "yes",
        "Delegate": "no", "NoNewPrivileges": "yes"}.items()):
        raise ManagedHostError("Managed unit lifecycle or cgroup protection differs from the owned policy.")
    return values


def capture_managed_process(*, resource_id):
    """Called before listener admission; bind this process to its dedicated system unit."""
    _linux()
    import pwd
    name = unit_name(resource_id)
    if os.environ.get("BRAIN_MANAGED_UNIT") != name or os.geteuid() == 0:
        raise ManagedHostError("The managed process lacks its exact non-root unit binding.")
    values = _unit_properties(name)
    _require_cgroup_v2_mount()
    group = "/system.slice/" + name
    cgroups = Path("/proc/self/cgroup").read_text().splitlines()
    if (values["User"] != pwd.getpwuid(os.geteuid()).pw_name or values["MainPID"] != str(os.getpid())
            or values["ControlGroup"] != group or cgroups != ["0::" + group]):
        raise ManagedHostError("The running process is not the main process in its dedicated cgroup-v2 unit.")
    unit_revision = _unit_fragment(name, values["FragmentPath"])
    return {"schema": "brain.managed-process/1", "resource_id": resource_id, "unit": name,
        "uid": os.geteuid(), "boot_id": _boot_id(), "pid": os.getpid(),
        "start_ticks": _process_start(os.getpid()), "control_group": group,
        "unit_revision": unit_revision}


def validate_managed_process_record(record, *, resource_id):
    """Validate stored binding shape without asserting that any process stopped."""
    name = unit_name(resource_id)
    required = {"schema", "resource_id", "unit", "uid", "boot_id", "pid", "start_ticks", "control_group", "unit_revision"}
    if (not isinstance(record, dict) or set(record) != required or record["schema"] != "brain.managed-process/1"
            or record["resource_id"] != resource_id or record["unit"] != name
            or type(record["uid"]) is not int or record["uid"] != os.geteuid() or record["uid"] == 0
            or record["control_group"] != "/system.slice/" + name
            or type(record["pid"]) is not int or not 1 <= record["pid"] <= 2**31 - 1
            or type(record["start_ticks"]) is not int or record["start_ticks"] < 1
            or not isinstance(record["unit_revision"], str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", record["unit_revision"])):
        raise ManagedHostError("Recorded managed process binding is invalid or belongs to another service.")
    _uuid(record["boot_id"])
    return record


def require_stopped_managed_process(record, *, resource_id):
    """Prove no old process or recursive cgroup member can continue the old work."""
    _linux()
    validate_managed_process_record(record, resource_id=resource_id)
    name = unit_name(resource_id)
    if record["boot_id"] == _boot_id() and _process_start(record["pid"]) == record["start_ticks"]:
        raise ManagedHostError("The original service process is still alive; force reconciliation is refused.")
    values = _unit_properties(name)
    if (values["ActiveState"] not in {"inactive", "failed"} or values["SubState"] not in {"dead", "failed"}
            or values["MainPID"] != "0" or values["ControlGroup"] not in {"", record["control_group"]}):
        raise ManagedHostError("The original managed unit has not stopped.")
    if _unit_fragment(name, values["FragmentPath"]) != record["unit_revision"]:
        raise ManagedHostError("Managed unit ownership/configuration changed; automatic reconciliation is refused.")
    _require_cgroup_v2_mount()
    group = Path("/sys/fs/cgroup") / record["control_group"].lstrip("/")
    try:
        events = (group / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        if group.exists():
            raise ManagedHostError("Recursive cgroup liveness evidence is unavailable.")
    else:
        values = dict(line.split() for line in events)
        if values.get("populated") != "0":
            raise ManagedHostError("The old unit retains processes, including nested cgroups.")
    return content_digest(canonical_json({"record": record, "current_boot": _boot_id(),
        "unit_stopped": True, "recursive_cgroup_empty": True}))


def _process_cgroups(pid):
    return Path(f"/proc/{pid}/cgroup").read_text().splitlines()


def require_running_managed_process(record, *, resource_id):
    """Prove the recorded host is the current dedicated unit's actual main process."""
    _linux()
    import pwd
    validate_managed_process_record(record, resource_id=resource_id)
    if record["boot_id"] != _boot_id() or _process_start(record["pid"]) != record["start_ticks"]:
        raise ManagedHostError("The recorded managed host is no longer the same live process.")
    values = _unit_properties(record["unit"])
    if (values["ActiveState"] not in {"active", "reloading"}
            or values["MainPID"] != str(record["pid"])
            or values["User"] != pwd.getpwuid(record["uid"]).pw_name
            or values["ControlGroup"] != record["control_group"]):
        raise ManagedHostError("The configured unit is not running its recorded host process.")
    _require_cgroup_v2_mount()
    if _process_cgroups(record["pid"]) != ["0::" + record["control_group"]]:
        raise ManagedHostError("The actual host process left its recorded dedicated cgroup.")
    if _unit_fragment(record["unit"], values["FragmentPath"]) != record["unit_revision"]:
        raise ManagedHostError("The current unit fragment differs from the recorded managed host.")
    if _process_start(record["pid"]) != record["start_ticks"]:
        raise ManagedHostError("The managed process identity changed during verification.")
    return content_digest(canonical_json({"schema": "brain.running-managed-process-proof/1", "record": record}))
