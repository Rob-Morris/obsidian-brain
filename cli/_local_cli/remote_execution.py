"""One-shot remote application handoff through the installed managed CLI.

Bare launcher code: no application catalogue or network runtime imports. Child
stdout is private control framing, never user output until canonical validation.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Mapping
from uuid import UUID

from _bootstrap import private_files
from _bootstrap.application_envelope import validate_application_envelope
from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.connection_installation import installed_profile_fingerprint
from _bootstrap.process_text import machine_process_options
from _common._venv import ROLE_CLI, run_managed
from _remote_runtime import client_environment, client_managed_python
from brain_connection._profile import _object
from .execution import LocalExecutionProjection
from .parser import LocalCliUsageError


MAX_PROCESS_BYTES = 2 * 1024 * 1024
MAX_NOTICE_BYTES = 1024
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CLOSE_STATES = {"not_open", "closed", "draining", "cleanup_required", "unconfirmed"}
_FAILURES = {
    "unknown_command": "This command is not in the installed application catalogue.",
    "unsupported_launcher": "Remote launcher/administration forwarding is not implemented for this command.",
    "unsupported_locality": "This command requires caller-local or mixed work; the remote one-shot route cannot execute it.",
    "unsupported_job": "Remote supervised jobs cannot inherit a local owner; remote session-run supervision is not implemented.",
    "holder_required": "Remote result navigation requires an explicitly selected private owner record with an existing holder.",
    "invalid_recovery": "Read-only remote recovery requires invocation.read, an explicit owner and intent, and no business payload or operation controls.",
    "invalid_request": "The request does not match the installed canonical command contract.",
    "installation": "The installed remote connection, private credential or recovery directory is unavailable or invalid.",
    "pending": "Remote work was accepted and remains pending; inspect its private intent instead of replaying it.",
    "unknown": "The remote outcome is unresolved; inspect its private intent instead of replaying it.",
    "protocol": "Remote output failed its canonical command/selector contract; inspect the private intent before repeating work.",
    "interrupted": "The CLI was interrupted; inspect its private intent before repeating any remote work.",
    "process": "The managed remote helper did not complete its process contract; inspect any retained private intent before repeating work.",
    "client": "Remote client state or transport failed; inspect any retained private intent before repeating work.",
    "permission": "Current remote permissions deny this command.",
    "authentication": "The installed remote credential was refused.",
    "contract_mismatch": "The installed command contract differs from the remote service; explicitly inspect and update before a new invocation.",
    "persistence": "Private recovery publication failed; inspect local records before proceeding.",
}
_USAGE = {"unknown_command", "unsupported_launcher", "unsupported_locality", "unsupported_job", "holder_required", "invalid_request", "invalid_recovery"}


def _uuid(value):
    try:
        valid = isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Remote helper identity is invalid.")
    return value


def _json_object(raw, *, limit=MAX_PROCESS_BYTES):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > limit:
        raise ValueError("Remote helper frame exceeds its limit.")
    def invalid(_value):
        raise ValueError("Non-finite control value")
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=invalid)
    if not isinstance(value, dict):
        raise ValueError("Remote helper frame must be an object.")
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value


@dataclass(frozen=True, slots=True)
class RemoteRecoverySelector:
    connection_id: str
    profile_fingerprint: str
    owner_record_id: str | None = None
    intent_record_id: str | None = None

    def __post_init__(self):
        _uuid(self.connection_id)
        if not isinstance(self.profile_fingerprint, str) or not _FINGERPRINT.fullmatch(self.profile_fingerprint):
            raise ValueError("Remote helper profile provenance is invalid.")
        for selected in (self.owner_record_id, self.intent_record_id):
            if selected is not None:
                _uuid(selected)
        if self.intent_record_id is not None and self.owner_record_id is None:
            raise ValueError("A private intent requires its owner record.")

    def diagnostic(self):
        parts = ["connection:" + self.connection_id, "profile:" + self.profile_fingerprint]
        if self.owner_record_id is not None:
            parts.append("owner-record:" + self.owner_record_id)
        if self.intent_record_id is not None:
            parts.append("intent:" + self.intent_record_id)
        return "Private recovery selector: " + " ".join(parts) + "."


class RemoteExecutionError(ValueError):
    def __init__(self, code, *, selector, close_state="unconfirmed", outcome_unknown=True):
        self.code, self.selector = code, selector
        self.close_state, self.outcome_unknown = close_state, outcome_unknown
        super().__init__(_FAILURES[code] + " " + selector.diagnostic()
                         + " Remote owner observation: " + close_state + ".")


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoteExecutionProjection(LocalExecutionProjection):
    """Keep private selector metadata available to composed CLI discovery."""

    recovery_selector: RemoteRecoverySelector


def _projection(value, requested_command):
    fields = {"command_id", "command_version", "envelope", "concise_text", "is_error", "exit_code"}
    if not isinstance(value, dict) or set(value) != fields or value["command_id"] != requested_command:
        raise ValueError("Remote helper result identity is invalid.")
    if (type(value["command_version"]) is not int or value["command_version"] < 1
            or type(value["exit_code"]) is not int or value["exit_code"] not in range(5)
            or type(value["is_error"]) is not bool or not isinstance(value["concise_text"], str)
            or not value["concise_text"]):
        raise ValueError("Remote helper result flags are invalid.")
    return value


def decode_process_output(text, *, command_id, selector, exit_code=0, stderr=""):
    """Retain validated pre-send notices even if the final child frame is lost."""
    current, final, notices = selector, None, 0
    try:
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_PROCESS_BYTES:
            raise ValueError("Invalid remote helper output")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if len(lines) > 3:
            raise ValueError("Too many remote helper frames")
        for line in lines:
            value = _json_object(line)
            kind = value.get("kind")
            if kind in {"owner", "intent"}:
                if final is not None or len(line.encode("utf-8")) > MAX_NOTICE_BYTES:
                    raise ValueError("Invalid notice order or size")
                fields = {"kind", "connection_id", "profile_fingerprint", "owner_record_id"}
                if kind == "intent":
                    fields.add("intent_record_id")
                if set(value) != fields:
                    raise ValueError("Unexpected notice fields")
                selected = RemoteRecoverySelector(value["connection_id"], value["profile_fingerprint"],
                    value["owner_record_id"], value.get("intent_record_id"))
                if (selected.owner_record_id is None
                        or kind == "intent" and selected.intent_record_id is None):
                    raise ValueError("Notice has no durable private record selector")
                if (selected.connection_id != selector.connection_id
                        or selected.profile_fingerprint != selector.profile_fingerprint
                        or kind == "owner" and notices != 0
                        or kind == "intent" and (notices != 1 or selected.owner_record_id != current.owner_record_id)):
                    raise ValueError("Notice provenance or order changed")
                current, notices = selected, notices + 1
            elif kind == "final":
                if final is not None or set(value) != {"kind", "projection", "failure", "close_state", "outcome_unknown"}:
                    raise ValueError("Invalid final frame")
                if value["close_state"] not in _CLOSE_STATES or type(value["outcome_unknown"]) is not bool:
                    raise ValueError("Invalid final control state")
                if (value["projection"] is None) == (value["failure"] is None):
                    raise ValueError("Result and failure must be distinct alternatives")
                if value["failure"] is not None and value["failure"] not in _FAILURES:
                    raise ValueError("Unknown failure code")
                final = value
            else:
                raise ValueError("Unknown helper frame")
        if exit_code != 0 or stderr or final is None:
            raise RemoteExecutionError("process", selector=current)
        if final["failure"] is not None:
            code = final["failure"]
            if code in _USAGE:
                if notices or final["close_state"] != "not_open" or final["outcome_unknown"]:
                    raise ValueError("Usage refusal followed remote effects")
                raise LocalCliUsageError(_FAILURES[code])
            raise RemoteExecutionError(code, selector=current,
                close_state=final["close_state"], outcome_unknown=final["outcome_unknown"])
        result = _projection(final["projection"], command_id)
        if notices != 2 or final["outcome_unknown"] or final["close_state"] == "not_open":
            raise ValueError("Business result has no durably reported intent")
        envelope = result["envelope"]
        # The caller supplies original request selectors below; do not accept a
        # source navigation result until the invoker checks its exact origin.
        return current, final["close_state"], result
    except (LocalCliUsageError, RemoteExecutionError):
        raise
    except (ValueError, TypeError, UnicodeError, KeyError):
        raise RemoteExecutionError("protocol", selector=current) from None


@dataclass(frozen=True, slots=True)
class RemoteApplicationProcessInvoker:
    reference: ConnectionReference
    distribution_root: Path
    owner_attachment: object | None = None
    dry_run: bool = False
    operation_id: str | None = None
    result_owner_record_id: str | None = None
    intent_record_id: str | None = None

    def invoke(self, command_id: str, payload: Mapping[str, object]) -> RemoteExecutionProjection:
        if self.owner_attachment is not None:
            raise LocalCliUsageError(_FAILURES["unsupported_job"])
        if not isinstance(self.reference, ConnectionReference) or not isinstance(payload, Mapping):
            raise LocalCliUsageError(_FAILURES["invalid_request"])
        python = client_managed_python(self.distribution_root, launcher=Path(sys.executable))
        fingerprint = installed_profile_fingerprint(self.reference)
        selector = RemoteRecoverySelector(self.reference.connection_id, fingerprint)
        request = {"connection_id": self.reference.connection_id,
            "configuration_root": str(self.reference.configuration_root),
            "private_state_root": str(self.reference.private_state_root), "profile_fingerprint": fingerprint,
            "command_id": command_id, "arguments": dict(payload), "dry_run": self.dry_run,
            "operation_id": self.operation_id, "result_owner_record_id": self.result_owner_record_id,
            "intent_record_id": self.intent_record_id}
        raw = json.dumps(request, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_PROCESS_BYTES:
            raise LocalCliUsageError(_FAILURES["invalid_request"])
        helper = self.distribution_root / "cli" / "_remote_cli.py"
        if helper.is_symlink() or not helper.is_file():
            raise ValueError("The installed managed remote CLI helper is missing or unsafe.")
        options = machine_process_options({"env": client_environment()})
        completed = run_managed([str(python), "-I", "-B", str(helper)], role=ROLE_CLI,
            input=raw, capture_output=True, check=False, **options)
        selected, close_state, result = decode_process_output(completed.stdout,
            command_id=command_id, selector=selector, exit_code=completed.returncode, stderr=completed.stderr)
        try:
            validate_application_envelope(result["envelope"], command_id, result["exit_code"],
                command_version=result["command_version"], is_error=result["is_error"],
                result_id=payload.get("result_id"), invocation_id=payload.get("invocation_id"))
        except RuntimeError:
            raise RemoteExecutionError("protocol", selector=selected,
                close_state=close_state) from None
        return RemoteExecutionProjection("application", command_id, result["command_version"],
            result["envelope"], json.dumps(result["envelope"], ensure_ascii=False, separators=(",", ":")),
            result["concise_text"], result["is_error"], result["exit_code"],
            "Remote owner observation: " + close_state + ". " + selected.diagnostic(),
            recovery_selector=selected)
