"""Installed managed one-shot CLI adapter over the shared RemoteClient.

No local vault/context or remote discovery is needed for a known installed
command. Only canonical private records persist; stdout is bounded control data.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import sys

from _application.projection import canonical_wire_value
from _application.registry import current_application_catalogue, current_request_resolver
from _application.resolver import RequestResolutionError
from _application.types import Locality, Projection
from _bootstrap.application_envelope import validate_application_envelope
from _bootstrap.async_ownership import join_owned
from _bootstrap.connection_installation import load_installed_profile, ConnectionInstallationError
from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.connection_lifetime import connection_lifecycle_lock
from _bootstrap.file_lock import MutationLockError
from _command_interface.remote_contracts import command_contract
from brain_connection import EntrySurface, RemoteClient, read_credential
from brain_connection._client import ClientFailure
from brain_connection._protocol import InvocationTransport, ResultResponse, OperationStateResponse
from brain_connection._recovery_records import RecoveryRecords, RecoveryRecordError
from brain_connection._transport import ConnectionFailure
from launcher_catalogue import LAUNCHER_CATALOGUE
from _local_cli.remote_execution import (
    MAX_PROCESS_BYTES, MAX_NOTICE_BYTES, RemoteRecoverySelector, _FAILURES, _json_object,
)


class PreflightError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(_FAILURES[code])


@dataclass(frozen=True, slots=True)
class PreparedRemoteCall:
    entry: object
    arguments: dict
    contract: object
    status_lookup: bool


def prepare_remote_call(command_id, arguments, *, dry_run=False, operation_id=None,
                        result_owner_record_id=None, intent_record_id=None):
    catalogue = current_application_catalogue()
    entry = next((entry for entry in catalogue.entries if entry.command_id == command_id), None)
    if entry is None:
        code = ("unsupported_launcher" if any(item.command_id == command_id for item in LAUNCHER_CATALOGUE.entries)
                else "unknown_command")
        raise PreflightError(code)
    if Projection.CLI not in entry.eligible_projections or entry.locality is not Locality.SELECTED_BRAIN_LOCAL:
        raise PreflightError("unsupported_locality")
    if type(dry_run) is not bool or not isinstance(arguments, dict):
        raise PreflightError("invalid_request")
    if intent_record_id is not None:
        if (command_id != "invocation.read" or result_owner_record_id is None
                or arguments or dry_run or operation_id is not None):
            raise PreflightError("invalid_recovery")
        return PreparedRemoteCall(entry, {}, command_contract(entry), True)
    if command_id.startswith("result.") and result_owner_record_id is None:
        raise PreflightError("holder_required")
    try:
        transport = InvocationTransport(brain_operation=operation_id)
        request = current_request_resolver().resolve(command_id, arguments,
                                                    expected_version=entry.command_version)
        installed = catalogue.resolve(request)
        canonical = canonical_wire_value(request)
    except (ValueError, TypeError, KeyError, RequestResolutionError):
        raise PreflightError("invalid_request") from None
    return PreparedRemoteCall(installed, canonical, command_contract(installed), False)


def _write_line(stream, value, *, limit):
    line = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    if len(line.encode("utf-8")) > limit:
        raise ValueError("Private CLI frame exceeds its limit.")
    if stream.write(line) != len(line):
        raise OSError("Private CLI notice was not completely written.")
    stream.flush()  # Successful flush is required BEFORE returning to the sender.


def _notice(stream, kind, selector):
    value = {"kind": kind, "connection_id": selector.connection_id,
        "profile_fingerprint": selector.profile_fingerprint, "owner_record_id": selector.owner_record_id}
    if kind == "intent":
        value["intent_record_id"] = selector.intent_record_id
    _write_line(stream, value, limit=MAX_NOTICE_BYTES)


class ReportingRecoveryRecords(RecoveryRecords):
    """Report only already-durable selectors before the canonical sender proceeds."""

    def __init__(self, directory, *, connection_id, profile_fingerprint, stream):
        super().__init__(directory)
        self._connection_id, self._profile_fingerprint = connection_id, profile_fingerprint
        self._stream = stream

    def remember_owner(self, **kwargs):
        record = super().remember_owner(**kwargs)
        _notice(self._stream, "owner", RemoteRecoverySelector(self._connection_id,
            self._profile_fingerprint, record.record_id))
        return record

    def remember_intent(self, owner, **kwargs):
        intent = super().remember_intent(owner, **kwargs)
        _notice(self._stream, "intent", RemoteRecoverySelector(self._connection_id,
            self._profile_fingerprint, owner.record_id, intent.record_id))
        return intent


def _final(*, projection=None, failure=None, close_state="not_open", outcome_unknown=False):
    return {"kind": "final", "projection": projection, "failure": failure,
            "close_state": close_state, "outcome_unknown": outcome_unknown}


def _project(response, prepared):
    if not isinstance(response, ResultResponse):
        raise ValueError("Only an actual canonical result can be projected.")
    validate_application_envelope(response.envelope, prepared.entry.command_id, response.exit_code,
        command_version=prepared.entry.command_version, is_error=response.is_error,
        result_id=prepared.arguments.get("result_id"), invocation_id=prepared.arguments.get("invocation_id"))
    return {"command_id": response.command_id, "command_version": response.command_version,
        "envelope": response.envelope, "concise_text": response.concise_text,
        "is_error": response.is_error, "exit_code": response.exit_code}


async def execute_one_shot(reference, profile_fingerprint, prepared, *, stream,
                           dry_run=False, operation_id=None, result_owner_record_id=None,
                           intent_record_id=None):
    client = None
    opened = False
    close_state = "not_open"
    outcome = None
    startup = ExitStack()
    try:
        startup.enter_context(connection_lifecycle_lock(reference))
        profile = load_installed_profile(reference, expected_fingerprint=profile_fingerprint)
        credential = read_credential(reference.credential_path(EntrySurface.CLI),
                                     resource_id=profile.resource_id, surface=EntrySurface.CLI)
        records_type = RecoveryRecords if prepared.status_lookup else ReportingRecoveryRecords
        records = (records_type(reference.recovery_directory) if prepared.status_lookup else
            records_type(reference.recovery_directory, connection_id=reference.connection_id,
                         profile_fingerprint=profile.fingerprint, stream=stream))
        try:
            selected = (None if result_owner_record_id is None else records.select_owner(result_owner_record_id,
                                resource_id=profile.resource_id, surface=EntrySurface.CLI))
            intent = (records.select_intent(intent_record_id, owner=selected) if prepared.status_lookup else None)
        except RecoveryRecordError as error:
            if error.code == "invalid":
                raise PreflightError("invalid_recovery") from None
            raise
        if prepared.entry.command_id.startswith("result.") and (selected is None or selected.result_session is None):
            return _final(failure="holder_required")
        if prepared.status_lookup:
            # These explicitly selected files already exist durably. No new
            # intent is invented for STATUS and it never sends business INVOKE.
            selector = RemoteRecoverySelector(reference.connection_id, profile.fingerprint,
                                              selected.record_id, intent.record_id)
            _notice(stream, "owner", selector)
            _notice(stream, "intent", selector)
        client = RemoteClient(profile, credential, records)
        async def foreground():
            nonlocal opened
            opened = True
            await client.open(result_session=None if selected is None else selected.result_session)
            startup.close()
            if prepared.status_lookup:
                return await client.status(prepared.contract, intent=intent, owner_record=selected,
                    result_session=selected.result_session)
            return await client.invoke(prepared.contract, prepared.arguments,
                transport=InvocationTransport(brain_operation=operation_id), dry_run=dry_run)
        foreground_task = asyncio.create_task(foreground())
        interrupted = False
        try:
            response = await asyncio.shield(foreground_task)
        except asyncio.CancelledError:
            interrupted = True
            try:
                response = await join_owned(foreground_task)
            except (ClientFailure, ConnectionFailure, RecoveryRecordError, OSError):
                response = None
        if interrupted:
            outcome = _final(failure="interrupted", outcome_unknown=True)
        elif isinstance(response, ResultResponse):
            try:
                outcome = _final(projection=_project(response, prepared))
            except (ValueError, RuntimeError, TypeError):
                outcome = _final(failure="protocol", outcome_unknown=True)
        elif isinstance(response, OperationStateResponse):
            outcome = _final(failure="pending" if response.state == "pending" else "unknown", outcome_unknown=True)
        else:
            outcome = _final(failure="protocol", outcome_unknown=True)
    except (ConnectionFailure, ClientFailure) as error:
        code = error.code if error.code in {"permission", "authentication", "contract_mismatch", "persistence", "protocol"} else "client"
        outcome = _final(failure=code, outcome_unknown=error.outcome_unknown)
    except PreflightError as error:
        outcome = _final(failure=error.code)
    except (OSError, ValueError, ConnectionInstallationError, RecoveryRecordError, MutationLockError):
        outcome = _final(failure="installation", outcome_unknown=opened)
    finally:
        try:
            if client is not None:
                async def cleanup():
                    observation = "not_open"
                    try:
                        if opened:
                            try:
                                observation = (await client.close_owner()).state
                            except (ConnectionFailure, ClientFailure, ValueError, OSError):
                                observation = "unconfirmed"
                    finally:
                        # This joins actual normal+control tasks; it does not close
                        # the owner implicitly or reinterpret draining as closed.
                        await client.aclose()
                    return observation
                cleanup_task = asyncio.create_task(cleanup())
                try:
                    close_state = await join_owned(cleanup_task)
                except (ClientFailure, ConnectionFailure, RecoveryRecordError, OSError):
                    close_state = "unconfirmed"
        finally:
            startup.close()
    if outcome is None:
        outcome = _final(failure="client", outcome_unknown=opened)
    outcome["close_state"] = close_state
    return outcome


def main(stream=None, input_stream=None):
    stream = sys.stdout if stream is None else stream
    input_stream = sys.stdin if input_stream is None else input_stream
    try:
        raw = input_stream.read(MAX_PROCESS_BYTES + 1)
        value = _json_object(raw)
        fields = {"connection_id", "configuration_root", "private_state_root", "profile_fingerprint",
            "command_id", "arguments", "dry_run", "operation_id", "result_owner_record_id", "intent_record_id"}
        if set(value) != fields:
            raise PreflightError("invalid_request")
        prepared = prepare_remote_call(value["command_id"], value["arguments"], dry_run=value["dry_run"],
            operation_id=value["operation_id"], result_owner_record_id=value["result_owner_record_id"],
            intent_record_id=value["intent_record_id"])
        reference = ConnectionReference(value["connection_id"], Path(value["configuration_root"]),
                                        Path(value["private_state_root"]))
        RemoteRecoverySelector(reference.connection_id, value["profile_fingerprint"])
    except PreflightError as error:
        outcome = _final(failure=error.code)
    except (ValueError, OSError, TypeError):
        outcome = _final(failure="installation")
    else:
        outcome = asyncio.run(execute_one_shot(reference, value["profile_fingerprint"], prepared,
            stream=stream, dry_run=value["dry_run"], operation_id=value["operation_id"],
            result_owner_record_id=value["result_owner_record_id"], intent_record_id=value["intent_record_id"]))
    _write_line(stream, outcome, limit=MAX_PROCESS_BYTES)
    return 0
