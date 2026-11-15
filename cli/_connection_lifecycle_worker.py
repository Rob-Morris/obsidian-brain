"""Managed connection installation, live checks and exact local removal.

No grants, remote configuration writes, credential revocation or recursive
cleanup live here. Public profile admission precedes every private-file read.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import asdict
import errno
import os
from pathlib import Path
import stat
import vault_registry

from _bootstrap import private_files
from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.connection_lifetime import connection_lifecycle_lock
from _bootstrap.connection_installation import (ConnectionInstallationError,
    install_staged_profile, load_installed_profile)
from _bootstrap.owned_paths import owned_directory, owned_file
from _bootstrap.mcp_registration import registration_lock
from _bootstrap.machine_cli import approvals_present
from _bootstrap.file_lock import MutationLockError
from brain_connection import EntrySurface, RemoteClient, read_credential, stage_profile, write_credential
from brain_connection._client import ClientFailure
from brain_connection._profile import MAX_PROFILE_BYTES
from brain_connection._protocol import (ConnectionOperation, ResultResponse,
    OwnersListResponse, OwnerScope, ListOwnersRequest, ReclaimOwnersRequest, OwnersReclaimResponse,
    MAX_LIVE_OWNERS, decode_response, encode_object)
from brain_connection._recovery_records import RecoveryRecords, RecoveryRecordError
from brain_connection._transport import ConnectionFailure, EndpointConnection


class LifecycleFailure(RuntimeError):
    """Closed local category, with no supplied values or dependency diagnostics."""
    def __init__(self, code, *, unknown=False):
        self.code, self.unknown = code, unknown
        super().__init__(code)


def _connection_failure_code(failure):
    from _command_interface.remote_readiness import connection_failure_code
    return connection_failure_code(failure)


def _profile_bytes(path):
    """A public import is an explicit file capability, never a remote URL/path hint."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LifecycleFailure("invalid_input")
        value = bytearray()
        while len(value) <= MAX_PROFILE_BYTES:
            block = os.read(descriptor, MAX_PROFILE_BYTES + 1 - len(value))
            if not block:
                break
            value.extend(block)
        if len(value) > MAX_PROFILE_BYTES:
            raise LifecycleFailure("invalid_input")
        return bytes(value)
    finally:
        os.close(descriptor)


def _source_credentials(request, profile):
    """Admit every supplied credential's resource/surface before creating anything."""
    selected = []
    for surface in EntrySurface:
        path = getattr(request, surface.value + "_credential_file")
        if path is not None:
            selected.append(read_credential(path, resource_id=profile.resource_id, surface=surface))
    return tuple(selected)


def _existing_credential(reference, credential):
    try:
        existing = read_credential(reference.credential_path(credential.surface),
            resource_id=credential.resource_id, surface=credential.surface)
    except private_files.PrivateFileError as error:
        if error.errno == errno.ENOENT:
            return None
        raise
    if existing != credential:
        raise LifecycleFailure("conflict")
    return existing


def _ensure_root(root, effects):
    """Explicit setup creates missing selected XDG ancestors; existing ones are never repaired."""
    missing = []
    current = root
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            raise LifecycleFailure("unavailable")
        current = current.parent
    # Selected host aliases above XDG roots follow the established XDG owner.
    # Pin the existing anchor before creating its missing descendants.
    current = current.resolve(strict=True)
    if not current.is_dir():
        raise LifecycleFailure("unavailable")
    for destination in reversed(missing):
        private_files.create_dir(destination)
        if "connection-configuration-directories" not in effects:
            effects.append("connection-configuration-directories")
    if not root.is_dir() or root.is_symlink():
        raise LifecycleFailure("unavailable")


def _ensure_private(path, effects):
    try:
        private_files.create_dir(path)
        if "connection-private-directories" not in effects:
            effects.append("connection-private-directories")
    except private_files.PrivateFileError as error:
        if error.errno != errno.EEXIST:
            raise
        private_files.validate_existing_dir(path)


def _ensure_layout(reference, effects):
    for root in (reference.configuration_root, reference.private_state_root):
        _ensure_root(root, effects)
    # These fixed ancestors may already be ordinary public XDG directories;
    # only the selected UUID and recovery children must be private.
    for root in (reference.configuration_root, reference.private_state_root):
        path = root / "brain/connections"
        absent = not path.exists()
        owned_directory(root, Path("brain/connections"), create=True)
        if absent and "connection-configuration-directories" not in effects:
            effects.append("connection-configuration-directories")
    _ensure_private(reference.private_directory, effects)
    _ensure_private(reference.recovery_directory, effects)


def _require_registry_transition_supported():
    # The current approval inventory is deliberately local-root-only. Do not
    # bypass it by introducing an unrecognised remote target behind its back.
    if approvals_present():
        raise LifecycleFailure("managed_approvals")


def import_connection(reference, request, *, dry_run, effects):
    """Create once after full fingerprint confirmation; no credential or trust replacement."""
    import vault_registry
    try:
        staged = stage_profile(_profile_bytes(request.profile_file),
                               expected_fingerprint=request.expected_fingerprint)
        credentials = _source_credentials(request, staged.profile)
        # Preview aliases and all existing credential slots before any writes.
        vault_registry._preview_connection_registration(reference, request.brain_id)
        if reference.profile_path.exists() or reference.profile_path.is_symlink():
            if load_installed_profile(reference) != staged.profile:
                raise LifecycleFailure("conflict")
        for credential in credentials:
            _existing_credential(reference, credential)
    except LifecycleFailure:
        raise
    except (OSError, ValueError, ConnectionInstallationError):
        raise LifecycleFailure("invalid_input") from None
    _require_registry_transition_supported()
    if dry_run:
        return {"connection_id": reference.connection_id, "brain_id": request.brain_id,
            "profile_fingerprint": staged.profile.fingerprint, "profile_created": False,
            "registry_changed": False, "credential_surfaces_created": [],
            "credential_surfaces_present": [value.surface.value for value in credentials], "planned": True}
    try:
        _ensure_layout(reference, effects)
    except OSError:
        raise LifecycleFailure("publication_unconfirmed", unknown=True) from None
    with connection_lifecycle_lock(reference), registration_lock(Path.home()):
        _require_registry_transition_supported()
        # Recheck under the same registration lock used by approvals writers.
        for credential in credentials:
            _existing_credential(reference, credential)
        try:
            installed = install_staged_profile(reference, staged, brain_id=request.brain_id)
        except ConnectionInstallationError:
            raise LifecycleFailure("publication_unconfirmed", unknown=True) from None
        if installed.profile_created:
            effects.append("connection-profile")
        if installed.registry_changed:
            effects.append("connection-registry")
        created = []
        for credential in credentials:
            if _existing_credential(reference, credential) is None:
                try:
                    write_credential(reference.credential_path(credential.surface), credential)
                except private_files.PrivateFileError as error:
                    if error.errno != errno.EEXIST:
                        raise LifecycleFailure("publication_unconfirmed", unknown=True) from None
                    _existing_credential(reference, credential)
                else:
                    created.append(credential.surface.value)
                    effects.append("connection-" + credential.surface.value + "-credential")
    return {"connection_id": reference.connection_id, "brain_id": installed.brain_id,
        "profile_fingerprint": installed.profile_fingerprint, "profile_created": installed.profile_created,
        "registry_changed": installed.registry_changed, "credential_surfaces_created": created,
        "credential_surfaces_present": [value.surface.value for value in credentials], "planned": False}


def _approved_slot(reference, path, *, profile=False):
    """Admit only a fixed owned regular private file; never follow/delete redirects."""
    if profile:
        owned_file(reference.configuration_root,
                   Path("brain/connections") / (reference.connection_id + ".json"), missing_ok=True)
    else:
        owned_directory(reference.private_state_root, Path("brain/connections"))
        private_files.validate_existing_dir(reference.private_directory)
    try:
        descriptor = private_files.open_private_file(path)
    except private_files.PrivateFileError as error:
        if error.errno == errno.ENOENT:
            return None
        raise
    os.close(descriptor)
    return path


async def _close_recorded_owners(reference, profile, effects):
    """Never reclaim an unmatched principal-wide owner or resurrect a live proof."""
    credential = read_credential(reference.credential_path(EntrySurface.CLI),
                                resource_id=profile.resource_id, surface=EntrySurface.CLI)
    records = RecoveryRecords(reference.recovery_directory)
    owners = records.owners_for_profile(profile)
    ids = {record.owner_id for record in owners}
    async with EndpointConnection(profile, credential) as connection:
        async def inventory():
            response = decode_response(ConnectionOperation.LIST_OWNERS,
                encode_object(await connection.request(ConnectionOperation.LIST_OWNERS,
                    ListOwnersRequest().to_wire())))
            if not isinstance(response, OwnersListResponse) or response.scope is not OwnerScope.OWN:
                raise LifecycleFailure("protocol")
            return response
        observed = await inventory()
        if observed.opening_count or any(owner.owner_id not in ids for owner in observed.owners):
            # This may be an unpublished lost OPEN or another machine's owner.
            # Neither can be adopted/closed from this selected local reference.
            raise LifecycleFailure("owner_scope_unverified")
        initially_live = {owner.owner_id for owner in observed.owners}
        ordered = tuple(sorted(ids))
        for start in range(0, len(ordered), MAX_LIVE_OWNERS):
            selected = ordered[start:start + MAX_LIVE_OWNERS]
            try:
                response = decode_response(ConnectionOperation.RECLAIM_OWNER,
                    encode_object(await connection.request(ConnectionOperation.RECLAIM_OWNER,
                        ReclaimOwnersRequest(selected).to_wire())))
            except ConnectionFailure:
                # A refusal/lost batch acknowledgement may follow earlier
                # successful selectors. Preserve every local slot and record;
                # neither status code nor retry can prove that nothing closed.
                raise LifecycleFailure("owner_cleanup_unavailable", unknown=True) from None
            except ValueError:
                raise LifecycleFailure("protocol", unknown=True) from None
            if (not isinstance(response, OwnersReclaimResponse) or response.scope is not OwnerScope.OWN
                    or tuple(owner.owner_id for owner in response.owners) != selected):
                raise LifecycleFailure("protocol", unknown=True)
            if any(owner.owner_id in initially_live for owner in response.owners):
                if "remote-connection-owners" not in effects:
                    effects.append("remote-connection-owners")
            if any(owner.state != "closed" for owner in response.owners):
                raise LifecycleFailure("owners_not_closed")
        final = await inventory()
        if final.opening_count or final.owners:
            raise LifecycleFailure("owner_scope_unverified")
    return len(ids)


def remove_connection(reference, *, dry_run, effects):
    """Delete exact selected local slots and matching aliases; preserve all other evidence."""
    import vault_registry
    _require_registry_transition_supported()
    # Observe already absent local slots without claiming fresh remote
    # closure. Recovery is retained; no remote or local mutation is attempted.
    entries = vault_registry.load_registry_entries()
    registered = any(value.kind == "remote" and value.value == reference.registry_value
                     for value in entries.values())
    installed = reference.profile_path.exists() or reference.profile_path.is_symlink()
    credential_slots = tuple(reference.credential_path(surface) for surface in EntrySurface)
    if not registered and not installed and not any(path.exists() or path.is_symlink() for path in credential_slots):
        return {"connection_id": reference.connection_id, "removed_brain_ids": [],
            "default_cleared": False, "profile_removed": False, "credential_surfaces_removed": [],
            "remote_owner_closure_verified": False, "recorded_remote_owners_closed": 0, "recovery_preserved": True, "unknown_files_preserved": True,
            "remote_credential_revoked": False, "live_client_processes_terminated": False, "planned": dry_run}
    # Readiness/closure cannot be inferred from local file parse or missing
    # credentials. A malformed profile remains available for explicit repair.
    profile = load_installed_profile(reference)
    slots = []
    # A previously removed slot or directory is an idempotent no-op. An
    # existing invalid layout is a refusal, never an invitation to repair it.
    for surface in EntrySurface:
        if reference.private_directory.exists() or reference.private_directory.is_symlink():
            selected = _approved_slot(reference, reference.credential_path(surface))
            if selected is not None:
                slots.append((selected, surface.value))
    if reference.profile_path.parent.exists() or reference.profile_path.parent.is_symlink():
        selected = _approved_slot(reference, reference.profile_path, profile=True)
        if selected is not None:
            slots.append((selected, "profile"))
    closed_count = 0
    with connection_lifecycle_lock(reference):
        profile = load_installed_profile(reference)
        if not dry_run:
            try:
                closed_count = asyncio.run(_close_recorded_owners(reference, profile, effects))
            except LifecycleFailure:
                raise
            except (OSError, ValueError, ClientFailure, ConnectionFailure):
                raise LifecycleFailure("owner_cleanup_unavailable") from None
        with registration_lock(Path.home()), vault_registry._locked():
            _require_registry_transition_supported()
            entries = vault_registry.load_registry_entries()
            ids = tuple(sorted(key for key, value in entries.items()
                if value.kind == "remote" and value.value == reference.registry_value))
            default = vault_registry.get_default()
            clear_default = default in ids
            if not dry_run:
                if ids:
                    for key in ids:
                        del entries[key]
                    vault_registry._save_registry_entries(entries)
                    effects.append("connection-registry")
                if clear_default:
                    vault_registry._clear_default_unlocked()
                    effects.append("machine-default")
                for path, label in slots:
                    # Repeat exact admission after serialising the registry change.
                    if _approved_slot(reference, path, profile=label == "profile") is not None:
                        path.unlink()
                        effects.append("connection-profile" if label == "profile" else "connection-" + label + "-credential")
    return {"connection_id": reference.connection_id, "removed_brain_ids": list(ids) if not dry_run else [],
        "default_cleared": bool(clear_default and not dry_run),
        "profile_removed": any(label == "profile" for _, label in slots) and not dry_run,
        "credential_surfaces_removed": [label for _, label in slots if label != "profile"] if not dry_run else [],
        "remote_owner_closure_verified": not dry_run, "recorded_remote_owners_closed": closed_count, "recovery_preserved": True, "unknown_files_preserved": True,
        "remote_credential_revoked": False, "live_client_processes_terminated": False, "planned": dry_run}


async def _authenticated_check(reference, request, effects):
    """Use the same actual self-test and startup custody as host setup readiness."""
    from _command_interface.remote_readiness import installed_connection_startup
    from _command_interface.remote_readiness import verify_readiness, ReadinessFailure
    surface = EntrySurface(request.authenticated_surface)
    with installed_connection_startup(reference, surface) as startup:
        try:
            observed = await verify_readiness(startup.profile, startup.credential, startup.records,
                verify_no_grant_denial=request.verify_no_grant_denial,
                on_open=startup.opened, effects=effects)
        except ReadinessFailure as error:
            raise LifecycleFailure(error.code, unknown=error.unknown) from None
        return {"connection_id": reference.connection_id, **asdict(observed), "planned": False}


async def check_connection(reference, request, *, dry_run, effects):
    """Verify actual scoped TLS/name/validity and resource identity, without fallback."""
    if not dry_run and request.authenticated_surface is not None:
        return await _authenticated_check(reference, request, effects)
    profile = load_installed_profile(reference)
    if dry_run:
        return {"connection_id": reference.connection_id, "tls_resource_verified": False,
            "authenticated_surface": request.authenticated_surface, "read_verified": False,
            "no_grant_denial_verified": False, "close_state": "not_open", "planned": True}
    try:
        async with EndpointConnection(profile) as connection:
            await connection.request(ConnectionOperation.RESOURCE)
    except ConnectionFailure as failure:
        raise LifecycleFailure(_connection_failure_code(failure)) from None
    return {"connection_id": reference.connection_id, "tls_resource_verified": True,
        "authenticated_surface": None, "read_verified": False, "no_grant_denial_verified": False,
        "close_state": "not_open", "planned": False}


def execute_lifecycle(command_id, request, *, dry_run):
    """A bounded safe local packet; never serialise a profile, credential or remote body."""
    reference = ConnectionReference(request.connection_id)
    effects = []
    try:
        if command_id in {"remote-owner.list", "remote-owner.revoke"}:
            from _remote_owner_worker import owner_lifecycle
            with connection_lifecycle_lock(reference):
                result = asyncio.run(owner_lifecycle(reference, request, dry_run=dry_run, effects=effects))
        elif command_id == "connection.import":
            result = import_connection(reference, request, dry_run=dry_run, effects=effects)
        elif command_id == "connection.remove":
            result = remove_connection(reference, dry_run=dry_run, effects=effects)
        elif command_id == "connection.check":
            result = asyncio.run(check_connection(reference, request, dry_run=dry_run, effects=effects))
        else:
            raise LifecycleFailure("invalid_input")
        status, failure = "ok", None
    except LifecycleFailure as error:
        result, failure = None, error.code
        status = "unknown" if error.unknown else "partial" if effects else "error"
    except ConnectionInstallationError:
        result, failure, status = None, "unavailable", "partial" if effects else "error"
    except (OSError, ValueError, MutationLockError, vault_registry.RegistryReadError,
            vault_registry.RegistryPartialApplyError):
        result, failure = None, "removal_incomplete" if command_id == "connection.remove" else "invalid_input"
        status = "partial" if effects else "error"
    return {"schema": "brain.connection-lifecycle/1", "command": command_id,
        "status": status, "result": result, "effects": effects, "failure": failure}
