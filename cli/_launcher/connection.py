"""Typed machine-local connection lifecycle; secrets stay in private source files.

The bare launcher validates only values and chooses its installed runtime. Full
profile/credential admission and any TLS exchange happen in the managed entry.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import ClassVar, Literal
import uuid

from .context import LauncherContext
from .contracts import (CommittedEffect, CommandError, Error, ErrorCode, Ok,
                        OutcomeReference, OutcomeUnknownDetails, Partial, no_effect_error)
from .projection import canonical_wire_value, resolve_request

_MAX_PACKET = 64 * 1024
_BOOTSTRAP = ("import sys;sys.path[:0]=[sys.argv[1],sys.argv[2]];"
              "from _connection_lifecycle import main;raise SystemExit(main())")


def _identity(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("connection_id must be a canonical UUID")


def _fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("expected_fingerprint must be the complete profile fingerprint")


def _path(value):
    if value is not None and (not isinstance(value, Path) or not value.is_absolute()):
        raise ValueError("connection source files must be absolute Paths")


@dataclass(frozen=True, slots=True)
class ConnectionImportPayload:
    connection_id: str
    brain_id: str
    profile_fingerprint: str
    profile_created: bool
    registry_changed: bool
    credential_surfaces_created: tuple[str, ...]
    credential_surfaces_present: tuple[str, ...]
    planned: bool = False


@dataclass(frozen=True, slots=True)
class ConnectionCheckPayload:
    connection_id: str
    tls_resource_verified: bool
    authenticated_surface: str | None
    read_verified: bool
    no_grant_denial_verified: bool
    close_state: Literal["not_open", "closed", "draining", "cleanup_required", "unconfirmed"]
    planned: bool = False


@dataclass(frozen=True, slots=True)
class ConnectionRemovePayload:
    connection_id: str
    removed_brain_ids: tuple[str, ...]
    default_cleared: bool
    profile_removed: bool
    credential_surfaces_removed: tuple[str, ...]
    remote_owner_closure_verified: bool
    recorded_remote_owners_closed: int
    recovery_preserved: bool
    unknown_files_preserved: bool
    remote_credential_revoked: Literal[False] = False
    live_client_processes_terminated: Literal[False] = False
    planned: bool = False


@dataclass(frozen=True, slots=True)
class ConnectionImportRequest:
    COMMAND_ID: ClassVar[str] = "connection.import"
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = ConnectionImportPayload
    connection_id: str = field(metadata={"example": "00000000-0000-4000-8000-000000000001"})
    brain_id: str
    profile_file: Path
    expected_fingerprint: str = field(metadata={"example": "sha256:" + "1" * 64})
    cli_credential_file: Path | None = None
    mcp_credential_file: Path | None = None
    provision_runtime: bool = False

    def __post_init__(self):
        _identity(self.connection_id)
        _fingerprint(self.expected_fingerprint)
        if not isinstance(self.brain_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.brain_id):
            raise ValueError("brain_id must be a canonical alias")
        for value in (self.profile_file, self.cli_credential_file, self.mcp_credential_file):
            _path(value)
        if self.profile_file is None or type(self.provision_runtime) is not bool:
            raise ValueError("profile_file and a boolean provisioning choice are required")


@dataclass(frozen=True, slots=True)
class ConnectionCheckRequest:
    COMMAND_ID: ClassVar[str] = "connection.check"
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = ConnectionCheckPayload
    connection_id: str = field(metadata={"example": "00000000-0000-4000-8000-000000000001"})
    authenticated_surface: Literal["cli", "mcp"] | None = None
    verify_no_grant_denial: bool = False

    def __post_init__(self):
        _identity(self.connection_id)
        if self.authenticated_surface not in {None, "cli", "mcp"}:
            raise ValueError("authenticated_surface must be cli or mcp")
        if type(self.verify_no_grant_denial) is not bool or (self.verify_no_grant_denial and self.authenticated_surface is None):
            raise ValueError("a no-grant denial check requires an explicit authenticated surface")


@dataclass(frozen=True, slots=True)
class ConnectionRemoveRequest:
    COMMAND_ID: ClassVar[str] = "connection.remove"
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = ConnectionRemovePayload
    connection_id: str = field(metadata={"example": "00000000-0000-4000-8000-000000000001"})

    def __post_init__(self):
        _identity(self.connection_id)


from .remote_owner import RemoteOwnerListRequest, RemoteOwnerRevokeRequest


_REQUESTS = {value.COMMAND_ID: value for value in (
    ConnectionImportRequest, ConnectionCheckRequest, ConnectionRemoveRequest,
    RemoteOwnerListRequest, RemoteOwnerRevokeRequest)}


def _unknown(context, request):
    reference = OutcomeReference(context.invocation_id)
    return Error(request.COMMAND_ID, request.COMMAND_VERSION,
        CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN,
            "Connection lifecycle completion could not be confirmed; inspect this exact connection before retrying.",
            OutcomeUnknownDetails(reference)), effects="unknown", outcome_reference=reference)


def _managed_result(request, data):
    """Accept only the fixed local helper vocabulary; never forward backend diagnostics."""
    if (not isinstance(data, dict) or set(data) != {"schema", "command", "status", "result", "effects", "failure"}
            or data["schema"] != "brain.connection-lifecycle/1" or data["command"] != request.COMMAND_ID
            or data["status"] not in {"ok", "error", "partial", "unknown"}
            or not isinstance(data["effects"], list)):
        raise ValueError("Invalid lifecycle packet")
    effects = tuple(CommittedEffect(request.COMMAND_ID, value) for value in data["effects"]
                    if isinstance(value, str) and value in _EFFECTS)
    if len(effects) != len(data["effects"]) or len(set(data["effects"])) != len(effects):
        raise ValueError("Invalid lifecycle effects")
    if data["status"] == "unknown":
        if data["failure"] not in _FAILURES or data["result"] is not None:
            raise ValueError("Invalid uncertain lifecycle result")
        return None
    if data["status"] == "ok":
        if data["failure"] is not None or not isinstance(data["result"], dict):
            raise ValueError("Invalid lifecycle success")
        return Ok(request.COMMAND_ID, request.COMMAND_VERSION,
                  resolve_request(request.RESULT_TYPE, data["result"]), effects)
    if data["failure"] not in _FAILURES or data["result"] is not None:
        raise ValueError("Invalid lifecycle failure")
    error = CommandError(ErrorCode.CONFLICT, _FAILURES[data["failure"]])
    if data["status"] == "partial" and effects:
        return Partial(request.COMMAND_ID, request.COMMAND_VERSION, error, effects)
    if data["status"] != "error" or effects:
        raise ValueError("Invalid lifecycle partial result")
    return Error(request.COMMAND_ID, request.COMMAND_VERSION, error)


_EFFECTS = frozenset({"connection-configuration-directories", "connection-private-directories",
    "connection-profile", "connection-registry", "machine-default", "connection-cli-credential",
    "connection-mcp-credential", "connection-recovery", "remote-check-owner", "remote-check-authorisation-reduced",
    "remote-connection-owners", "remote-owner-reclamation", "client-runtime"})
_FAILURES = {
    "invalid_input": "Connection input is invalid, mismatched, or unavailable; no connection data was replaced.",
    "conflict": "Selected connection or alias conflicts with existing data; import a fresh reference or resolve the conflict explicitly.",
    "managed_approvals": "Connection registry changes with managed client approval state are not supported by this foundation; preserve that state and finish approval-aware routing before changing this connection.",
    "publication_unconfirmed": "Connection publication could not be confirmed; inspect the exact selected profile, credential slots and registry before retrying.",
    "removal_incomplete": "Connection removal stopped after the listed confirmed effects; recovery and unknown files were preserved. Inspect the exact selected connection before continuing.",
    "unavailable": "Selected installed connection or private layout is unavailable; explicitly repair it before connecting.",
    "tls": "TLS verification failed; check configured trust, certificate name and validity. This check could not distinguish the underlying TLS cause.",
    "tls_trust": "TLS certificate is not trusted by the selected connection; verify its configured CA or system trust.",
    "tls_hostname": "TLS certificate does not match the configured endpoint name; check its confirmed DNS/IP names.",
    "tls_expired": "TLS certificate has expired; ask the operator to renew it.",
    "tls_not_yet_valid": "TLS certificate is not yet valid; check the certificate and system clock.",
    "resource_mismatch": "The verified endpoint serves a different Brain resource.",
    "authentication": "The selected remote credential was rejected; no grant was requested.",
    "permission": "Current remote permissions deny the authenticated check; no grant was requested.",
    "transport": "The endpoint could not be checked completely; no readiness or command outcome is inferred.",
    "protocol": "The endpoint response did not satisfy the installed contract; no readiness is inferred.",
    "readiness_timeout": "The readiness admission deadline expired; accepted remote work and recovery remain owned. Inspect the explicit connection before retrying setup.",
    "read_denied": "The authenticated read was not successful under current permissions; no grant was requested.",
    "denial_unverified": "The intentional no-grant denial was not verified; no readiness is inferred.",
    "owner_scope_unverified": "Selected connection owner closure could not be proved: an unmatched own-principal owner or pending OPEN remains. No unrelated owner was reclaimed; selected files and recovery were preserved.",
    "owners_not_closed": "Selected recorded owner is still draining or needs cleanup; files and recovery were preserved. Retry explicit cleanup after actual work finishes.",
    "owner_cleanup_unavailable": "Selected owner closure could not be checked with current CLI authority; installed connection files and recovery were preserved.",
    "close_unconfirmed": "The check completed but its owner was not confirmed closed; inspect the selected recovery evidence.",
}


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate lifecycle field")
        value[key] = item
    return value


def _invalid_constant(_value):
    raise ValueError("Non-JSON lifecycle constant")


def execute(context: LauncherContext, request):
    """Launch only the trusted installed distribution, with the packet on private stdin."""
    from _common._venv import ROLE_CLI, managed_command
    from _remote_runtime import client_environment, client_managed_python, provision_client_runtime
    if context.distribution_root is None:
        return no_effect_error(type(request), ErrorCode.CAPABILITY_UNAVAILABLE,
                               "A verified installed CLI distribution is required.")
    root = context.distribution_root
    provisioned = False
    provisioning_attempted = False
    try:
        if isinstance(request, ConnectionImportRequest) and request.provision_runtime and not context.dry_run:
            provisioning_attempted = True
            provision_client_runtime(root, launcher=context.launcher_python or Path(sys.executable))
            provisioned = True
        python = client_managed_python(root, launcher=context.launcher_python)
    except (OSError, ValueError, RuntimeError):
        if provisioning_attempted and not provisioned:
            return _unknown(context, request)
        if provisioned:
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION,
                CommandError(ErrorCode.CAPABILITY_UNAVAILABLE, "Runtime provisioning finished but verified lookup failed; repair explicitly."),
                (CommittedEffect(request.COMMAND_ID, "client-runtime"),))
        return no_effect_error(type(request), ErrorCode.CAPABILITY_UNAVAILABLE,
                              "Managed connection runtime is unavailable; explicitly provision or repair it.")
    packet = {"schema": "brain.connection-lifecycle/1", "command": request.COMMAND_ID,
              "request": canonical_wire_value(request), "dry_run": context.dry_run}
    raw = json.dumps(packet, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _MAX_PACKET:
        return no_effect_error(type(request), ErrorCode.INVALID_REQUEST, "Connection request exceeds its limit.")
    try:
        command = managed_command([str(python), "-I", "-B", "-c", _BOOTSTRAP,
            str(root / "cli"), str(root / "src/brain-core/scripts")], role=ROLE_CLI,
            env=client_environment())
        completed = command.run(input=raw, capture_output=True, timeout=210)
        if completed.returncode or not completed.stdout or len(completed.stdout) > _MAX_PACKET:
            return _unknown(context, request)
        # This helper is installed local code. Duplicate fields still refuse;
        # arbitrary child output never becomes a user-facing diagnostic.
        data = json.loads(completed.stdout.decode("utf-8"), object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant)
        result = _managed_result(request, data)
        if result is None:
            return _unknown(context, request)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        return _unknown(context, request)
    if provisioned:
        from dataclasses import replace
        effect = CommittedEffect(request.COMMAND_ID, "client-runtime")
        if isinstance(result, Ok):
            result = replace(result, committed_effects=(*result.committed_effects, effect))
        elif isinstance(result, Partial):
            result = replace(result, committed_effects=(*result.committed_effects, effect))
        else:
            result = Partial(result.command_id, result.command_version, result.error, (effect,))
    return result


def import_owner():
    from .owners import LauncherOwner
    return LauncherOwner(ConnectionImportRequest, ConnectionImportPayload, "_launcher.connection:import", execute)


def check_owner():
    from .owners import LauncherOwner
    return LauncherOwner(ConnectionCheckRequest, ConnectionCheckPayload, "_launcher.connection:check", execute)


def remove_owner():
    from .owners import LauncherOwner
    return LauncherOwner(ConnectionRemoveRequest, ConnectionRemovePayload, "_launcher.connection:remove", execute)
