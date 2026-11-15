"""Pure untrusted application-output rules shared by CLI and upstream MCP."""

from __future__ import annotations

from typing import Mapping
from .result_metadata import retained_invocation_digest


def validate_application_envelope(
    envelope,
    command_id: str,
    exit_code: int,
    *,
    command_version: int | None = None,
    result_id: object = None,
    invocation_id: object = None,
    is_error: bool | None = None,
) -> None:
    """Validate untrusted application identity, status and retained-source selectors.

    Callers supply the requested command and its installed version, not another
    originating command advertised inside a result.read source envelope.
    """
    if not isinstance(envelope, dict):
        raise RuntimeError("selected Brain command result must be a JSON object")
    if envelope.get("schema") != "brain.command-result/1":
        raise RuntimeError("selected Brain command result schema is unsupported")
    source_navigation = is_retained_source(command_id, envelope)
    if source_navigation:
        delivery = envelope.get("delivery")
        valid_selector = False
        if isinstance(delivery, dict):
            if invocation_id is None:
                valid_selector = isinstance(result_id, str) and bool(result_id) and delivery.get("result_id") == result_id
            elif result_id is None:
                digest = retained_invocation_digest(invocation_id)
                valid_selector = (digest is not None
                    and delivery.get("originating_invocation_digest") == digest
                    and isinstance(delivery.get("result_id"), str) and bool(delivery["result_id"]))
        if (not valid_selector
                or not isinstance(envelope.get("command"), str) or not envelope["command"]):
            raise RuntimeError("selected Brain retained result identity changed after discovery")
        command_id = envelope["command"]
        command_version = None
    version = envelope.get("command_version")
    if (
        envelope.get("command") != command_id
        or not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
        or (command_version is not None and version != command_version)
    ):
        raise RuntimeError("selected Brain command result identity changed after discovery")
    try:
        expected_exit = envelope_exit_code(envelope)
    except ValueError as exc:
        raise RuntimeError(f"selected Brain {exc}") from exc
    if exit_code != (0 if source_navigation else expected_exit):
        raise RuntimeError("selected Brain result and exit category disagree")
    if is_error is not None and (type(is_error) is not bool
            or is_error != (not source_navigation and envelope.get("status") != "ok")):
        raise RuntimeError("selected Brain result and error flag disagree")


def is_retained_source(command_id: str, envelope: Mapping[str, object]) -> bool:
    return command_id == "result.read" and envelope.get("command") != command_id


def envelope_exit_code(envelope: Mapping[str, object]) -> int:
    status = envelope.get("status")
    if status == "ok":
        return 0
    if status == "partial":
        return 1
    if status != "error":
        raise ValueError("command result status is invalid")
    error = envelope.get("error")
    if not isinstance(error, Mapping) or not isinstance(error.get("code"), str):
        raise ValueError("command error requires a structural error code")
    if error["code"] in {"invalid_request", "not_found", "conflict"}:
        return 2
    if error["code"] in {"authority_denied", "authorisation_required", "capability_unavailable"}:
        return 3
    return 4
