#!/usr/bin/env python3
"""fixed local private-stdin administrative transport; never an MCP tool."""
from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
import json
import os
from pathlib import Path
import sys

_MAX_PACKET_BYTES = 32768
_MAX_REPLY_BYTES = 1024 * 1024


def _json_value(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if is_dataclass(value):
        return _json_value(asdict(value))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _emit(value):
    encoded = json.dumps(_json_value(value), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("ascii")) > _MAX_REPLY_BYTES:
        raise ValueError("Administrative reply exceeds its byte limit.")
    print(encoded)


def read_operator_key_file(path):
    """Private local handoff supporting existing raw keys and generated key records.

    Return only to this process's administrator guard; never serialize the value.
    """
    from _bootstrap import private_files
    from brain_connection._profile import _json
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("An absolute private operator-key file is required.")
    descriptor = private_files.open_private_file(path)
    try:
        data = os.read(descriptor, 4097)
    finally:
        os.close(descriptor)
    if not data or len(data) > 4096:
        raise ValueError("Operator-key file is empty or exceeds its bound.")
    if data.lstrip().startswith(b"{"):
        value = _json(data)
        if (not isinstance(value, dict) or set(value) != {"schema", "operator_id", "key"}
                or value["schema"] != "brain.local-operator-key/1"
                or not isinstance(value["operator_id"], str) or not value["operator_id"]
                or not isinstance(value["key"], str) or not value["key"]):
            raise ValueError("Local operator-key record is invalid.")
        return value["key"], value["operator_id"]
    key = data.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
    if not key or any(ord(character) < 32 or ord(character) == 127 for character in key):
        raise ValueError("Local operator key must contain exactly one nonempty line.")
    return key, None


def _fields(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= set(value):
        raise ValueError("Administrative request fields are invalid.")


def _preview_or_apply(plan, request, dry_run, method, *, key):
    if dry_run:
        return {"status": "ok", "kind": "preview", "revision": plan.revision, "plan": _json_value(plan)}
    if request.get("expected_revision") != plan.revision:
        raise ValueError("Apply requires the exact current native preview revision.")
    result = method(plan, operator_key=key, expected_revision=plan.revision)
    return {"status": "ok", "kind": "result", "result": _json_value(result)}


def dispatch(root, command, request, *, dry_run):
    """Route one bounded local administrative packet to canonical owners. Bootstrap
    alone admits an empty registry; every later route requires a current registered
    administrator read from an explicit private key file. No remote tool or implicit
    grant is created.
    """
    from _application.registry import current_application_catalogue
    from _command_interface.remote_bootstrap import LocalRemoteAdministration
    from _command_interface.remote_credential_admin import LocalCredentialAdministration
    from _command_interface.remote_setup import LocalRemoteSetup
    from brain_connection import EntrySurface
    from datetime import datetime
    catalogue = current_application_catalogue()
    bootstrap = LocalRemoteAdministration(vault_root=root, catalogue=catalogue)
    if command == "remote.setup" and request.get("mode") == "bootstrap":
        _fields(request, {"mode", "operator_id", "key_output", "expected_revision"}, {"mode", "operator_id", "key_output"})
        plan = bootstrap.plan_bootstrap(operator_id=request["operator_id"], key_path=Path(request["key_output"]))
        if dry_run:
            return {"status": "ok", "kind": "preview", "revision": plan.revision, "plan": _json_value(plan)}
        if request.get("expected_revision") != plan.revision:
            raise ValueError("Apply requires the exact empty-registry bootstrap preview revision.")
        result = bootstrap.apply_bootstrap(plan, expected_revision=plan.revision)
        return {"status": "ok", "kind": "result", "result": _json_value(result)}
    key_file = request.get("operator_key_file")
    if not isinstance(key_file, str):
        raise PermissionError("A private operator-key file is required.")
    key, declared = read_operator_key_file(key_file)
    actor = bootstrap.require_local_administrator(operator_key=key)
    if declared is not None and declared != actor.operator_id:
        raise PermissionError("Private key record does not name the current administrator.")
    if command == "remote-credential.issue":
        _fields(request, {"operator_key_file", "state_directory", "operator_id", "surface", "output_path", "expires_at", "expected_revision"},
            {"operator_key_file", "state_directory", "operator_id", "surface", "output_path"})
        owner = LocalCredentialAdministration(vault_root=root, catalogue=catalogue)
        plan = owner.plan_issue(state_directory=Path(request["state_directory"]), operator_key=key,
            operator_id=request["operator_id"], surface=EntrySurface(request["surface"]),
            output_path=Path(request["output_path"]), expires_at=None if request.get("expires_at") is None else datetime.fromisoformat(request["expires_at"]))
        return _preview_or_apply(plan, request, dry_run, owner.apply_issue, key=key)
    if command == "remote-credential.revoke":
        _fields(request, {"operator_key_file", "state_directory", "credential_id", "expected_revision"},
            {"operator_key_file", "state_directory", "credential_id"})
        owner = LocalCredentialAdministration(vault_root=root, catalogue=catalogue)
        plan = owner.plan_revoke(state_directory=Path(request["state_directory"]), operator_key=key,
                                 credential_id=request["credential_id"])
        return _preview_or_apply(plan, request, dry_run, owner.apply_revoke, key=key)
    owner = LocalRemoteSetup(vault_root=root, catalogue=catalogue)
    if command == "remote.check":
        _fields(request, {"operator_key_file", "state_directory"}, {"operator_key_file", "state_directory"})
        return {"status": "ok", "kind": "result", "result": _json_value(owner.check_configuration(
            operator_key=key, state_directory=Path(request["state_directory"])))}
    if command != "remote.setup":
        raise ValueError("Administrative command is not a supported fixed route.")
    mode = request.get("mode")
    common = {"operator_key_file", "mode", "state_directory", "expected_revision"}
    if mode == "new":
        _fields(request, common | {"service_account", "executable", "endpoint", "bind_address", "port", "confirmed_names", "resource_id"},
            common - {"expected_revision"} | {"service_account", "executable", "endpoint", "bind_address", "port", "confirmed_names"})
        if not dry_run and request.get("resource_id") is None:
            raise ValueError("Apply must retain the resource_id from its native setup preview.")
        plan = owner.plan_setup(operator_key=key, service_account=request["service_account"],
            executable=Path(request["executable"]), state_directory=Path(request["state_directory"]),
            endpoint=request["endpoint"], bind_address=request["bind_address"], port=request["port"],
            confirmed_names=tuple(request["confirmed_names"]), resource_id=request.get("resource_id"))
        return _preview_or_apply(plan, request, dry_run, owner.apply_setup, key=key)
    if mode == "readiness":
        _fields(request, common | {"connection_id"}, common - {"expected_revision"} | {"connection_id"})
        plan = owner.plan_readiness(operator_key=key, state_directory=Path(request["state_directory"]),
            connection_id=request["connection_id"])
        return _preview_or_apply(plan, request, dry_run, owner.apply_readiness, key=key)
    if mode == "renew":
        _fields(request, common, common - {"expected_revision"})
        plan = owner.plan_renewal(operator_key=key, state_directory=Path(request["state_directory"]))
        return _preview_or_apply(plan, request, dry_run, owner.apply_renewal, key=key)
    if mode == "select":
        _fields(request, common | {"candidate_generation"}, common - {"expected_revision"} | {"candidate_generation"})
        plan = owner.plan_selection(operator_key=key, state_directory=Path(request["state_directory"]),
                                     candidate_generation=request["candidate_generation"])
        return _preview_or_apply(plan, request, dry_run, owner.apply_selection, key=key)
    if mode == "reconcile":
        _fields(request, common | {"generation"}, common - {"expected_revision"} | {"generation"})
        plan = owner.plan_reconciliation(operator_key=key, state_directory=Path(request["state_directory"]),
                                         generation=request["generation"])
        return _preview_or_apply(plan, request, dry_run, owner.apply_reconciliation, key=key)
    if mode in {"unit-preview", "unit-generation-check"}:
        _fields(request, {"mode", "operator_key_file", "state_directory", "unit_action"},
            {"mode", "operator_key_file", "state_directory", "unit_action"})
        plan = owner.plan_unit(operator_key=key, state_directory=Path(request["state_directory"]), action=request["unit_action"])
        if mode == "unit-preview":
            return {"status": "ok", "kind": "unit-plan", "revision": plan.revision, "plan": plan.to_wire()}
        owner.check_unit_generations(operator_key=key, state_directory=Path(request["state_directory"]),
                                     expected_revision=plan.host_revision)
        return {"status": "ok", "kind": "unit-generation-check", "revision": plan.revision,
                "plan": plan.to_wire(), "no_undrained_generations": True}
    raise ValueError("Choose an explicit supported setup mode.")


def run(argv=None):
    """Enter the selected Brain's verified managed runtime before consuming private
    stdin, then emit only bounded fixed metadata. Partial publication is reported as
    unknown without reflecting keys or backend exception contents.
    """
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--command", required=True,
        choices=("remote.setup", "remote.check", "remote-credential.issue", "remote-credential.revoke"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.vault)
    # -I intentionally strips script paths. Only this installed script directory
    # is admitted, and no private stdin byte is consumed before managed exec.
    scripts = str(Path(__file__).resolve().parent)
    sys.path.insert(0, scripts)
    try:
        from _bootstrap.remote_host_runtime import handoff_host_helper
        handoff_host_helper(root, Path(__file__), list(sys.argv[1:] if argv is None else argv))
    except (OSError, ValueError, RuntimeError):
        _emit({"status": "error", "code": "capability_unavailable",
               "message": "Selected Brain managed administrative runtime is unavailable; explicitly repair it first."})
        return 2
    from brain_connection._profile import _json
    from _command_interface.remote_bootstrap import BootstrapError, BootstrapIncomplete
    from _command_interface.remote_credential_admin import CredentialAdministrationIncomplete
    from _command_interface.remote_setup import RemoteSetupIncomplete
    try:
        raw = sys.stdin.buffer.read(_MAX_PACKET_BYTES + 1)
        if len(raw) > _MAX_PACKET_BYTES:
            raise ValueError("Private request exceeds its byte limit.")
        request = _json(raw)
        _emit(dispatch(root, args.command, request, dry_run=args.dry_run))
        return 0
    except (BootstrapIncomplete, CredentialAdministrationIncomplete, RemoteSetupIncomplete) as error:
        # Fixed local metadata only; never serialize the exception's raw object,
        # actor configuration, token, native key or arbitrary backend message.
        _emit({"status": "unknown", "phase": getattr(error, "phase", "bootstrap-registration"),
            "state_directory": str(getattr(error, "state_directory", "")),
            "output_path": str(getattr(error, "output_path", getattr(error, "key_path", ""))),
            "credential_id": getattr(error, "credential_id", None)})
        return 3
    except (PermissionError, BootstrapError) as error:
        _emit({"status": "error", "code": "authority_denied" if isinstance(error, PermissionError)
            or getattr(error, "code", None) == "authority" else "invalid_request",
            "message": "Current explicit local administrator or bootstrap admission was refused."})
        return 2
    except (OSError, ValueError, TypeError, RecursionError):
        _emit({"status": "error", "code": "invalid_request",
               "message": "Administrative request or current selected state is invalid; obtain a fresh native preview."})
        return 2


if __name__ == "__main__":
    raise SystemExit(run())
