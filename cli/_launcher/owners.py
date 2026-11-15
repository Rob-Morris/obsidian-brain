"""Static bindings from launcher requests to their internal executors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import permission, agent_skill, approvals, connection, doctor, lifecycle, machine, machine_maintenance, managed_runtime, mcp, operator, registry, remote, remote_owner, runtime, version, workspace
from .context import LauncherContext
from .contracts import CommandResult, validate_command_id


Executor = Callable[[LauncherContext, object], CommandResult]


@dataclass(frozen=True, slots=True)
class LauncherOwner:
    request_type: type
    result_type: type
    owner_ref: str
    executor: Executor

    @property
    def command_id(self) -> str:
        return self.request_type.COMMAND_ID

    @property
    def command_version(self) -> int:
        return self.request_type.COMMAND_VERSION

    def __post_init__(self) -> None:
        validate_command_id(self.command_id)
        if self.command_version < 1 or not self.owner_ref.strip():
            raise ValueError("launcher owners require version and owner_ref")
        if self.request_type.RESULT_TYPE is not self.result_type:
            raise ValueError("launcher request/result ownership must agree")


@dataclass(frozen=True, slots=True)
class LauncherOwners:
    entries: tuple[LauncherOwner, ...]

    def __post_init__(self) -> None:
        ids = [entry.command_id for entry in self.entries]
        request_types = [entry.request_type for entry in self.entries]
        if ids != sorted(ids):
            raise ValueError("launcher owners must be sorted by command ID")
        if len(ids) != len(set(ids)) or len(request_types) != len(set(request_types)):
            raise ValueError("launcher owners cannot repeat command or request identity")

    def resolve(self, request: object) -> LauncherOwner:
        owner = next(
            (entry for entry in self.entries if entry.request_type is type(request)),
            None,
        )
        if owner is None:
            raise KeyError(f"unregistered launcher request: {type(request).__name__}")
        return owner


LAUNCHER_OWNERS = LauncherOwners(
    tuple(
        sorted(
            (
                permission.set_profile_owner(),
                approvals.configure_owner(),
                approvals.inspect_owner(),
                connection.import_owner(),
                connection.check_owner(),
                connection.remove_owner(),
                remote.setup_owner(),
                remote.check_owner(),
                remote.remove_owner(),
                remote.serve_owner(),
                remote.credential_issue_owner(),
                remote.credential_revoke_owner(),
                remote_owner.list_owner(),
                remote_owner.revoke_owner(),
                agent_skill.configure_owner(),
                agent_skill.expose_owner(),
                agent_skill.unexpose_owner(),
                doctor.doctor_owner(),
                lifecycle.install_owner(),
                lifecycle.uninstall_owner(),
                lifecycle.upgrade_owner(),
                machine.migrate_legacy_installations_owner(),
                machine.remove_orphans_owner(),
                machine_maintenance.claim_owner(),
                machine_maintenance.dismiss_owner(),
                machine_maintenance.list_owner(),
                machine_maintenance.release_owner(),
                machine_maintenance.run_owner(),
                mcp.configure_owner(),
                mcp.repair_owner(),
                mcp.migrate_owner(),
                registry.clear_default_owner(),
                registry.get_default_owner(),
                registry.list_owner(),
                registry.remove_stale_owner(),
                registry.register_owner(),
                registry.resolve_owner(),
                registry.set_default_owner(),
                registry.unregister_owner(),
                version.version_owner(),
                managed_runtime.inspect_owner(),
                operator.generate_key_owner(),
                runtime.repair_owner(),
                workspace.upgrade_owner(),
                workspace.discover_owner(),
            ),
            key=lambda owner: owner.command_id,
        )
    )
)
