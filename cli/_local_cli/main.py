"""CLI composition root for launcher and selected-Brain commands."""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
import getpass
import json
import os
from pathlib import Path
import sys
import tempfile
import shutil
import shlex
from typing import Mapping
from types import SimpleNamespace
from _bootstrap.owner_attachment import OwnerAttachment, ProcessIdentity, PROCESS_CONTEXT_ENV
from _bootstrap.consent_owner import OwnerConnectionError, OwnerTransportUnavailable
from _common._venv import ROLE_CLI, managed_command

from launcher_catalogue import LAUNCHER_CATALOGUE
from _launcher.adapter import LauncherAdapter, project_launcher_result
from _launcher.discovery import describe_command, list_commands
from _launcher.version import version_result, version_text

from .discovery import (
    ApplicationDiscoveryPage,
    ComposedCommandEntry,
    compose_application_description,
    compose_launcher_description,
    compose_list,
)
from .execution import (
    ApplicationProcessInvoker,
    application_process_diagnostic,
    reject_invalid_result_session,
    validate_application_envelope,
    LauncherCommandInvoker,
    LocalCliExecution,
    LocalExecutionProjection,
    SelectedBrainProcess,
    render_local_result,
    machine_process_options,
    machine_json_text,
)
from .parser import (
    discovery_request_argv,
    CommandDescribeArguments,
    CommandListArguments,
    LocalCliUsageError,
    parse_discovery_arguments,
    parser_exit_code,
)
from .runtime import (
    SelectedBrain,
    SelectedRemoteBrain,
    command_python,
    compose_launcher_context,
    resolve_selected_brain,
)


class CliError(RuntimeError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise LocalCliUsageError(message)


def run(argv: list[str] | None = None) -> int:
    attachment = None
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        common, command_argv = _parse_common(arguments)
        if common.version or command_argv == ["version"]:
            if _connection_selection(common):
                raise LocalCliUsageError("connection recovery selectors apply only to remote application commands")
            if common.result_session_file is not None:
                raise LocalCliUsageError("launcher commands do not accept result-session files")
            if common.request_json is not None and _request_payload(common.request_json):
                raise LocalCliUsageError("brain.version accepts an empty request only")
            if common.operation is not None:
                raise LocalCliUsageError("launcher commands do not accept application operation selectors")
            result = version_result()
            if common.json_mode:
                print(machine_json_text(project_launcher_result(result).json_text))
            else:
                sys.stdout.write(version_text(result.result))
            return 0
        attachment = OwnerAttachment.capture()
        return _run(argv, attachment)
    except LocalCliUsageError as exc:
        print(f"brain: invalid request — {exc}", file=sys.stderr)
        return parser_exit_code()
    except (OSError, ValueError) as exc:
        print(f"brain: infrastructure — {exc}", file=sys.stderr)
        return 4
    except (OwnerConnectionError, OwnerTransportUnavailable) as exc:
        print(f"brain: infrastructure — {exc}", file=sys.stderr)
        return 4
    finally:
        if attachment is not None:
            attachment.close()


def _run(argv, attachment) -> int:
    from _launcher.owners import LAUNCHER_OWNERS
    acquired = None
    acquired_success = False
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        common, command_argv = _parse_common(argv)
        common.owner_attachment = attachment
        if common.help or not command_argv:
            print(_help_text())
            return 0
        cli_binary, distribution_root = _trusted_distribution()
        if common.operation is not None and (not common.operation.strip() or len(common.operation.encode("utf-8")) > 128):
            raise LocalCliUsageError("--operation requires an ID of 1–128 UTF-8 bytes")
        if command_argv[:2] == ["session", "run"]:
            return _run_session(command_argv, common)
        if command_argv[:1] == ["command"]:
            if common.operation is not None:
                raise LocalCliUsageError("CLI discovery does not accept a prepared operation selector")
            selected = _resolve_for_command(common, None, {}, command_id="command.list")
            return _run_discovery(
                command_argv,
                common=common,
                selected=selected,
                cli_binary=cli_binary,
                distribution_root=distribution_root,
            )
        entry = _launcher_entry_for_argv(command_argv)
        if entry is not None and getattr(common, "result_session_file", None) is not None:
            raise LocalCliUsageError("launcher commands do not accept result-session files")
        if entry is not None and common.operation is not None:
            raise LocalCliUsageError("launcher commands do not accept application operation selectors")
        if entry is None:
            if len(command_argv) != 2:
                raise LocalCliUsageError(
                    "commands use one installed launcher entry point or exactly one "
                    "application noun and verb; pass request data with --request-json"
                )
            command_id = ".".join(command_argv)
            installed_launcher = _launcher_entry(command_id)
            if installed_launcher is not None:
                spelling = " ".join(installed_launcher.payload["entry_point"])
                raise LocalCliUsageError(
                    f"{command_id} uses the launcher entry point: {spelling}"
                )
        else:
            command_id = entry.command_id
        if command_id in {"workspace.setup", "workspace.ensure-registration", "workspace.bind"}:
            raise LocalCliUsageError(
                f"{command_id} is retired; use workspace create for canonical creation, "
                "workspace register for an existing workspace, or workspace rebind to change a folder binding"
            )
        payload = _request_payload(common.request_json)
        if common.remote_state is not None:
            if command_id != "remote.serve" or payload:
                raise LocalCliUsageError("--state is only the remote serve state selector and cannot combine with request data")
            payload = {"state_directory": common.remote_state}
        if command_id in {"remote.setup", "remote.check", "remote.remove", "remote.serve",
                           "remote-credential.issue", "remote-credential.revoke"} and common.operator_key is not None:
            raise LocalCliUsageError("Remote administration takes a private operator-key FILE path in --request-json; raw keys are not accepted")
        from _bootstrap.machine_cli import LIFECYCLE_SOURCE_ENV
        pinned_source = os.environ.get(LIFECYCLE_SOURCE_ENV)
        if pinned_source is not None and command_id in {"brain.install", "brain.upgrade"}:
            if (payload.get("source_root") != str(distribution_root)
                    or pinned_source != str(distribution_root) or payload.get("version") is not None):
                raise LocalCliUsageError("selected-source lifecycle request lost its source pin")
        if command_id in {"brain.install", "brain.upgrade"} and payload.get("source_root") is None:
            from _acquisition import acquire
            version = payload.get("version") or "latest"
            if not isinstance(version, str):
                raise LocalCliUsageError("version must be latest or an exact X.Y.Z")
            acquired = Path(tempfile.mkdtemp(prefix="brain-install-source-"))
            source = acquire(version, acquired)
            payload = {**payload, "source_root": str(source.source_root), "version": None}
        if command_id in {"brain.install", "brain.upgrade"}:
            child_code = _run_selected_lifecycle(
                command_argv, common, payload, cli_binary, distribution_root, attachment,
            )
            if child_code is not None:
                acquired_success = child_code == 0
                return child_code
        selected = _resolve_for_command(common, entry, payload, command_id=command_id)
        if command_id == "remote.serve":
            if selected is None or isinstance(selected, SelectedRemoteBrain):
                raise LocalCliUsageError("remote serve requires one selected local installed Brain")
            if common.dry_run:
                raise LocalCliUsageError("Use remote check for read-only host inspection")
            from _launcher.projection import resolve_request
            from _launcher.remote import RemoteServeRequest
            from _remote_host_runtime import handoff_remote_serve
            request = resolve_request(RemoteServeRequest, payload)
            handoff_remote_serve(selected, request, argv=argv, distribution_root=distribution_root)
        if entry is not None:
            if _connection_selection(common):
                raise LocalCliUsageError("launcher commands do not accept connection recovery selectors")
            if isinstance(selected, SelectedRemoteBrain):
                if _explicit(common):
                    raise LocalCliUsageError("This machine-local launcher workflow cannot forward a selected remote Brain; use its supported local inputs.")
                selected = None
            operator_key = _launcher_operator_key(command_id, common.operator_key)
            context = compose_launcher_context(
                cli_binary=cli_binary,
                distribution_root=distribution_root,
                selected=selected,
                dry_run=common.dry_run,
                operator_key=operator_key,
            )
            projection = LocalCliExecution(
                (
                    _unreachable_application_invoker(),
                    LauncherCommandInvoker(
                        context,
                        LauncherAdapter(LAUNCHER_CATALOGUE, LAUNCHER_OWNERS),
                    ),
                )
            ).invoke(entry, payload)
        else:
            selected = selected or _resolve_optional(common, required=True)
            if isinstance(selected, SelectedRemoteBrain):
                projection = _remote_application(selected, command_id, payload, common,
                                                 distribution_root=distribution_root)
            elif _connection_selection(common):
                raise LocalCliUsageError("connection recovery selectors require a remote Brain")
            elif not selected.supports_command_interface:
                projection = _upgrade_required(command_id, selected)
            else:
                entry = _application_entry(selected, command_id, common)
                invoker = _application_invoker(selected, entry, common)
                context = compose_launcher_context(
                    cli_binary=cli_binary,
                    distribution_root=distribution_root,
                    selected=selected,
                    dry_run=common.dry_run,
                    operator_key=common.operator_key,
                )
                projection = LocalCliExecution(
                    (
                        invoker,
                        LauncherCommandInvoker(
                            context,
                            LauncherAdapter(LAUNCHER_CATALOGUE, LAUNCHER_OWNERS),
                        ),
                    )
                ).invoke(entry, payload)
        stdout, stderr, code = render_local_result(projection, json_mode=common.json_mode)
        session_file = projection.structured_content.get("result_session_file")
        if not common.json_mode and isinstance(session_file, str):
            if projection.is_error:
                stderr += f"result_session_file: {session_file}\n"
            else:
                stdout += f"result_session_file: {session_file}\n"
        if stdout:
            sys.stdout.write(stdout)
        if stderr:
            sys.stderr.write(stderr)
        acquired_success = code == 0
        return code
    except LocalCliUsageError as exc:
        print(f"brain: invalid request — {exc}", file=sys.stderr)
        return parser_exit_code()
    except (CliError, OSError, ValueError) as exc:
        print(f"brain: infrastructure — {exc}", file=sys.stderr)
        return 4
    finally:
        if acquired is not None:
            if acquired_success or not (acquired / ".brain-source-receipt.json").is_file():
                shutil.rmtree(acquired)
            else:
                retry = [str(cli_binary), *command_argv, "--request-json", json.dumps(payload), "--json"]
                retry.extend(_lifecycle_options(common, redact_secrets=True))
                retry_command = _pinned_retry_command(retry, Path.cwd(), os.environ)
                print(f"brain: retained verified source at {acquired}. After inspecting the outcome, retry the same identity/context (replace any operator-key placeholder with the original key): {retry_command}", file=sys.stderr)


def _pinned_retry_command(argv, directory, environment, *, platform=None):
    """Render a pinned retry for PowerShell on Windows or the POSIX shell."""
    selected = {name: environment[name] for name in ("BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR") if name in environment}
    if (sys.platform if platform is None else platform) == "win32":
        def quote(value):
            value = str(value)
            if not value.isascii():
                encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
                return "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + encoded + "')))"
            return "'" + value.replace("'", "''") + "'"
        statements = ["Set-Location -LiteralPath " + quote(directory)]
        for name in ("BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR"):
            if name in selected:
                statements.append("$env:" + name + " = " + quote(selected[name]))
            else:
                statements.append("Remove-Item Env:" + name + " -ErrorAction SilentlyContinue")
        argv = list(argv)
        request_index = argv.index("--request-json") + 1
        request = json.dumps(json.loads(argv[request_index]), ensure_ascii=True)
        argv[request_index] = "-"
        # JSON travels over stdin, avoiding PowerShell/cmd.exe native argv quoting.
        statements.append(quote(request) + " | & " + " ".join(quote(value) for value in argv))
        return "; ".join(statements)
    invocation = ["env", *(name + "=" + value for name, value in selected.items()), *argv]
    return "cd " + shlex.quote(str(directory)) + " && " + shlex.join(invocation)


def main() -> None:
    raise SystemExit(run())


def _lifecycle_options(common, *, redact_secrets=False):
    """Preserve destination selectors and effect mode across delegation and retry."""
    argv = []
    for name, flag in (("vault", "--vault"), ("brain_id", "--brain"),
                       ("workspace", "--workspace"), ("operator_key", "--operator-key")):
        value = getattr(common, name)
        if value is not None:
            if name == "operator_key" and redact_secrets:
                value = "<same operator key>"
            argv.extend((flag, value))
    if common.dry_run:
        argv.append("--dry-run")
    if common.json_mode and "--json" not in argv:
        argv.append("--json")
    return argv


def _run_selected_lifecycle(command_argv, common, payload, binary, distribution, attachment):
    """Recompose lifecycle policy in its source snapshot, never this process's imports."""
    from _bootstrap.machine_cli import run_source_cli
    source_value = payload.get("source_root")
    if not isinstance(source_value, str) or not Path(source_value).is_absolute():
        raise LocalCliUsageError("source_root must be an absolute path")
    if payload.get("version") is not None:
        raise LocalCliUsageError("Select an explicit source or release version, not both")
    source = Path(source_value).resolve()
    if source == distribution:
        return None
    argv = [*command_argv, "--request-json", json.dumps({**payload, "source_root": str(source)})]
    argv.extend(_lifecycle_options(common))
    process = run_source_cli(source, binary, argv, owner_attachment=attachment,
                             selection_environment={key: os.environ[key] for key in
                                 ("BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR") if key in os.environ},
                             capture_output=True, text=True, timeout=1800)
    if process.returncode not in range(5):
        raise CliError("selected source lifecycle returned an invalid exit category; inspect before retrying")
    if common.json_mode and (process.returncode == 0 or process.stdout.strip()):
        try:
            validate_application_envelope(json.loads(process.stdout),
                                          "brain." + command_argv[0], process.returncode)
        except (ValueError, RuntimeError) as exc:
            raise CliError("selected source lifecycle returned an invalid receipt; inspect before retrying") from exc
    sys.stdout.write(process.stdout)
    sys.stderr.write(process.stderr)
    return process.returncode


def _parse_common(argv: list[str]):
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--vault")
    parser.add_argument("--brain", dest="brain_id")
    parser.add_argument("--workspace")
    parser.add_argument("--operator-key")
    parser.add_argument("--operation")
    parser.add_argument("--result-session-file")
    parser.add_argument("--connection-owner")
    parser.add_argument("--connection-intent")
    parser.add_argument("--request-json")
    parser.add_argument("--state", dest="remote_state")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", dest="json_mode", action="store_true")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--help", "-h", dest="help", action="store_true")
    return parser.parse_known_args(argv)


def _connection_selection(common):
    return any(getattr(common, name, None) is not None
               for name in ("connection_owner", "connection_intent"))


def _remote_application(selected, command_id, payload, common, *, distribution_root=None):
    """Use installed contracts without discovering or composing a local vault."""
    from .remote_execution import RemoteApplicationProcessInvoker

    if common.operator_key is not None or getattr(common, "result_session_file", None) is not None:
        raise LocalCliUsageError("Remote applications use their installed private credential and --connection-owner, not local operator keys or result-session files.")
    if distribution_root is None:
        _, distribution_root = _trusted_distribution()
    return RemoteApplicationProcessInvoker(selected.connection, distribution_root,
        owner_attachment=getattr(common, "owner_attachment", None),
        dry_run=common.dry_run, operation_id=getattr(common, "operation", None),
        result_owner_record_id=getattr(common, "connection_owner", None),
        intent_record_id=getattr(common, "connection_intent", None)).invoke(command_id, payload)


def _trusted_distribution() -> tuple[Path, Path]:
    binary = os.environ.get("BRAIN_CLI_BINARY")
    root = os.environ.get("BRAIN_CLI_DISTRIBUTION_ROOT")
    if not binary or not root:
        raise CliError("the CLI bootloader did not supply its distribution identity")
    binary_candidate = Path(binary).expanduser()
    root_candidate = Path(root).expanduser()
    from _bootstrap.machine_cli import LIFECYCLE_SOURCE_ENV
    source_preview = os.environ.get(LIFECYCLE_SOURCE_ENV) == str(root_candidate.resolve())
    if (not binary_candidate.is_absolute() or binary_candidate.is_symlink()
            or (not binary_candidate.is_file() and not (source_preview and not binary_candidate.exists()))):
        raise CliError("the CLI binary path is missing or unsafe")
    if root_candidate.is_symlink():
        raise CliError("the CLI distribution is missing or unsafe")
    binary_path = binary_candidate.resolve()
    root_path = root_candidate.resolve()
    if not (root_path / "cli" / "launcher_catalogue.py").is_file():
        raise CliError("the CLI distribution is missing or unsafe")
    return binary_path, root_path


def _resolve_optional(common, *, required: bool) -> SelectedBrain | SelectedRemoteBrain | None:
    try:
        return _resolve(common)
    except Exception as exc:
        if required or _explicit(common):
            raise CliError(str(exc)) from exc
        return None


def _explicit(common) -> bool:
    return any((common.vault, common.brain_id, common.workspace))


def _selection_arguments(common):
    attachment = getattr(common, "owner_attachment", None)
    inherited_job = (attachment is not None and attachment.kind == "cli-job"
                     and common.vault is None and common.brain_id is None)
    return {
        "vault": os.environ.get("BRAIN_VAULT_ROOT") if inherited_job else common.vault,
        "brain_id": common.brain_id,
        "workspace": (common.workspace or os.environ.get("BRAIN_WORKSPACE_DIR")) if inherited_job else common.workspace,
    }


def _resolve(common) -> SelectedBrain | SelectedRemoteBrain:
    return resolve_selected_brain(**_selection_arguments(common))


def _resolve_doctor_selection(common) -> SelectedBrain | None:
    """The Brain a caller selected for Doctor's vault section, or None to stay machine-wide.

    Only the machine fallback rungs (the default Brain, even a dangling one, or
    nothing at all) select no Brain. A selection that fails anywhere else (an
    explicit selector, ``BRAIN_WORKSPACE_DIR``, a cwd workspace binding, or the
    registry read that resolves one) fails the command with its own message, as
    an application command does, rather than reporting nothing in scope.
    """
    from _bootstrap.workspace_binding import MACHINE_FALLBACK_RUNGS, WorkspaceBindingError

    try:
        selected = _resolve(common)
    except WorkspaceBindingError as exc:
        if exc.rung in MACHINE_FALLBACK_RUNGS:
            return None
        raise CliError(str(exc)) from exc
    except Exception as exc:
        raise CliError(str(exc)) from exc
    return None if selected.source in MACHINE_FALLBACK_RUNGS else selected


def _resolve_for_command(common, entry, payload, *, command_id) -> SelectedBrain | SelectedRemoteBrain | None:
    if command_id in {"connection.import", "connection.check", "connection.remove", "remote-owner.list", "remote-owner.revoke"}:
        return None
    if command_id == "workspace.discover" or (
        command_id == "workspace.upgrade" and payload.get("scope") == "machine"
    ):
        return None
    if entry is not None and entry.command_id in {"mcp.configure", "mcp.repair"} and payload.get("scope") == "user":
        # Machine transport ownership is independent of target/runtime readiness.
        return None
    pre_binding_control = command_id in {
        "command.list", "command.describe", "access.prepare", "access.request", "access.status", "access.reduce",
    } and (common.workspace or os.environ.get("BRAIN_WORKSPACE_DIR"))
    if command_id in {"workspace.register", "workspace.rebind", "workspace.upgrade", "workspace.unregister"} or pre_binding_control or (
        entry is not None
        and entry.command_id in {"skill.expose", "skill.unexpose"}
        and payload.get("scope") == "project"
    ):
        from .runtime import resolve_folder_brain

        try:
            return resolve_folder_brain(**_selection_arguments(common), allow_remote=bool(pre_binding_control))
        except Exception as exc:
            raise CliError(str(exc)) from exc
    if entry is not None and entry.command_id == "brain.doctor":
        return _resolve_doctor_selection(common)
    return _resolve_optional(common, required=False)


def _request_payload(value: str | None) -> dict[str, object]:
    if value is None:
        return {}
    try:
        raw = getattr(sys.stdin, "buffer", sys.stdin).read() if value == "-" else value
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if value == "-":
            # Windows PowerShell can prepend more than one UTF-8 BOM.
            raw = raw.lstrip("\ufeff")
        decoded = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalCliUsageError(f"--request-json is invalid JSON: {exc}") from exc
    if not isinstance(decoded, dict):
        raise LocalCliUsageError("--request-json must decode to an object")
    return decoded


def _launcher_operator_key(command_id: str, supplied: str | None) -> str | None:
    if command_id != "permission.set-profile" or supplied:
        return supplied
    if not sys.stdin.isatty():
        raise LocalCliUsageError(
            "permission set-profile requires --operator-key when no interactive terminal is available"
        )
    value = getpass.getpass("Brain operator key: ")
    if not value.strip():
        raise LocalCliUsageError("permission set-profile requires a non-empty operator key")
    return value


def _launcher_entry(command_id: str) -> ComposedCommandEntry | None:
    page = list_commands(query=command_id, page_size=500)
    summary = next((item for item in page.entries if item.command_id == command_id), None)
    if summary is None:
        return None
    composed = compose_list(owner="launcher", launcher=type(page)(
        page.schema,
        page.catalogue_fingerprint,
        (summary,),
        None,
    ))
    return composed.entries[0]


def _launcher_entry_for_argv(command_argv: list[str]) -> ComposedCommandEntry | None:
    words = ("brain", *command_argv)
    match = next(
        (entry for entry in LAUNCHER_CATALOGUE.entries if entry.entry_point == words),
        None,
    )
    return _launcher_entry(match.command_id) if match is not None else None


def _application_entry(selected: SelectedBrain, command_id: str, common) -> ComposedCommandEntry:
    envelope = _invoke_application(
        selected,
        "command.describe",
        {"target_command_id": command_id},
        common,
        dependency_tier="bootstrap",
    )
    payload = _application_description_metadata(selected, envelope, common)
    description = compose_application_description(
        catalogue_schema=_required_text(payload, "catalogue_schema"),
        catalogue_fingerprint=_required_text(payload, "catalogue_fingerprint"),
        payload=payload,
    )
    summary = _required_text(payload, "summary")
    return ComposedCommandEntry(
        description.owner,
        description.catalogue_schema,
        description.catalogue_fingerprint,
        description.command_id,
        description.command_version,
        summary,
        payload,
    )


def _application_invoker(selected: SelectedBrain, entry: ComposedCommandEntry, common):
    tier = entry.payload.get("dependency_tier")
    if not isinstance(tier, str):
        raise CliError("selected Brain description omitted dependency_tier")
    return ApplicationProcessInvoker(
        SelectedBrainProcess(
            selected.vault_root,
            command_python(selected, tier),
            selected.workspace,
            common.operator_key,
            common.dry_run,
        ),
        owner_attachment=getattr(common, "owner_attachment", None),
        operation_id=getattr(common, "operation", None),
        **({"runner": _result_session_runner(common.result_session_file)}
           if getattr(common, "result_session_file", None) is not None else {}),
    )


def _run_session(command_argv, common) -> int:
    """Start one explicitly selected job after checking the selected Brain contract."""
    if len(command_argv) < 4 or command_argv[2] != "--":
        raise LocalCliUsageError("use brain session run -- <program> [args...]")
    if common.request_json is not None or common.operation is not None or common.dry_run or common.json_mode:
        raise LocalCliUsageError("session run accepts target/credential options and a program after --")
    selected = _resolve_optional(common, required=True)
    if isinstance(selected, SelectedRemoteBrain) or _connection_selection(common):
        raise LocalCliUsageError("Remote session-run supervision is not implemented; remote one-shot application commands remain available.")
    # A new job does not reuse an outer job's principal or target ownership.
    discovery = SimpleNamespace(operator_key=common.operator_key, owner_attachment=None)
    envelope = _invoke_application(selected, "command.list", {"owner": "application", "page_size": 1},
                                   discovery, dependency_tier="stdlib")
    payload = _ok_payload(envelope, "command.list")
    if type(payload.get("interface_epoch")) is not int or payload["interface_epoch"] != 3:
        raise CliError("selected Brain must support command interface epoch 3; upgrade it before starting a consent job")
    from .session import run_owned_job
    return run_owned_job(selected, command_argv[3:], initialise_owner=lambda owner: _initialise_selected_job(selected, owner, common))


def _initialise_selected_job(selected, owner, common) -> None:
    """Run authentication in selected Brain code through a private supervisor-only handoff."""
    attachment = OwnerAttachment.for_job(owner)
    try:
        options = machine_process_options(attachment.forwarded_process())
        options["env"][PROCESS_CONTEXT_ENV] = ProcessIdentity("cli-job", owner.identity.context_id).launch_value(initialise_owner=True)
        argv = [str(command_python(selected, "stdlib")), str(selected.command_script),
                "--initialise-job-owner", "--vault", str(selected.vault_root)]
        if common.operator_key is not None:
            argv.extend(("--operator-key", common.operator_key))
        if getattr(common, "result_session_file", None) is not None:
            argv.extend(("--result-session-file", common.result_session_file))
        if selected.workspace is not None:
            argv.extend(("--workspace", str(selected.workspace)))
        result = managed_command(argv, role=ROLE_CLI, env=options.pop("env")).run(
            **options, capture_output=True, timeout=30)
        if result.returncode != 0:
            raise CliError("selected Brain could not initialise the job: " + result.stderr.strip())
        expected = {"schema": "brain.owner-initialised/1", "context_id": owner.identity.context_id}
        if json.loads(result.stdout) != expected:
            raise CliError("selected Brain returned an invalid owner-initialisation acknowledgement")
    finally:
        attachment.close()


def _unreachable_application_invoker():
    missing = Path("/nonexistent/brain").resolve()
    return ApplicationProcessInvoker(SelectedBrainProcess(missing, Path(sys.executable).resolve()))


def _invoke_application(
    selected: SelectedBrain | SelectedRemoteBrain,
    command_id: str,
    payload: Mapping[str, object],
    common,
    *,
    dependency_tier: str,
    result_session_file: str | None = None,
) -> Mapping[str, object]:
    if isinstance(selected, SelectedRemoteBrain):
        if result_session_file is not None:
            raise LocalCliUsageError("Remote discovery uses a selected connection owner, not a local result-session file.")
        projection = _remote_application(selected, command_id, payload, common)
        common.connection_owner = projection.recovery_selector.owner_record_id
        if projection.diagnostic_text:
            print(projection.diagnostic_text, file=sys.stderr)
        return projection.structured_content
    noun, verb = command_id.split(".", 1)
    argv = [
        str(command_python(selected, dependency_tier)),
        str(selected.command_script),
        noun,
        verb,
        "--request-json",
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        "--vault",
        str(selected.vault_root),
        "--json",
    ]
    if selected.workspace is not None:
        argv.extend(("--workspace", str(selected.workspace)))
    if common.operator_key:
        argv.extend(("--operator-key", common.operator_key))
    if result_session_file is not None:
        argv.extend(("--result-session-file", result_session_file))
    attachment = getattr(common, "owner_attachment", None)
    options = machine_process_options(attachment.forwarded_process() if attachment is not None else {})
    completed = managed_command(argv, role=ROLE_CLI, env=options.pop("env", None)).run(
        capture_output=True, check=False, **options)
    reject_invalid_result_session(completed)
    diagnostic = application_process_diagnostic(completed.returncode, completed.stderr)
    if completed.returncode not in range(5):
        raise CliError("selected Brain discovery failed its structural process contract" + diagnostic)
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise CliError("selected Brain discovery returned invalid JSON" + diagnostic) from exc
    try:
        validate_application_envelope(result, command_id, completed.returncode,
            result_id=payload.get("result_id"), invocation_id=payload.get("invocation_id"))
    except RuntimeError as exc:
        raise CliError(str(exc) + diagnostic) from exc
    return result


def _run_discovery(command_argv, *, common, selected, cli_binary, distribution_root) -> int:
    if common.request_json is not None:
        command_argv = discovery_request_argv(command_argv, _request_payload(common.request_json))
    arguments = parse_discovery_arguments(command_argv)
    if isinstance(arguments, CommandListArguments):
        application = None
        launcher = None
        if arguments.owner in {"application", "all"}:
            selected = selected or _resolve_optional(common, required=True)
            if not isinstance(selected, SelectedRemoteBrain) and not selected.supports_command_interface:
                raise CliError(
                    f"selected Brain {selected.version or 'unknown'} requires upgrade before application discovery"
                )
            envelope = _invoke_application(
                selected,
                "command.list",
                arguments.application_payload() or {},
                common,
                dependency_tier="bootstrap",
                result_session_file=getattr(common, "result_session_file", None),
            )
            payload = _ok_payload(envelope, "command.list")
            entries = payload.get("entries")
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise CliError("selected Brain command.list returned invalid entries")
            application = ApplicationDiscoveryPage(
                _required_text(payload, "catalogue_schema"),
                _required_text(payload, "catalogue_fingerprint"),
                tuple(entries),
                payload.get("next_cursor") if isinstance(payload.get("next_cursor"), dict) else None,
            )
        if arguments.owner in {"launcher", "all"}:
            launcher = list_commands(
                providers=compose_launcher_context(
                    cli_binary=cli_binary,
                    distribution_root=distribution_root,
                    selected=selected,
                    dry_run=False,
                ).providers,
                **(arguments.launcher_filters() or {}),
            )
        composed = compose_list(owner=arguments.owner, application=application, launcher=launcher)
        catalogues = {}
        if application is not None:
            catalogues["application"] = {
                "schema": application.catalogue_schema,
                "fingerprint": application.catalogue_fingerprint,
            }
        if launcher is not None:
            catalogues["launcher"] = {
                "schema": launcher.schema, "fingerprint": launcher.catalogue_fingerprint,
            }
        brief_fields = ("command_id", "command_version", "summary", "authority",
                        "effect_class", "availability", "access", "entry_point",
                        "mcp_tool", "cli_argv")
        entries = []
        for item in composed.entries:
            fields = (dict(item.payload) if arguments.view == "detailed" or item.owner == "application" else
                      {key: item.payload[key] for key in brief_fields if key in item.payload})
            entries.append({**fields, "owner": item.owner})
        payload = {
            "schema": "brain.local-command-list/2",
            "catalogues": catalogues,
            "entries": entries,
            "application_next_cursor": composed.application_next_cursor,
            "launcher_next_cursor": composed.launcher_next_cursor,
        }
        if application is not None and isinstance(selected, SelectedRemoteBrain):
            payload["connection_owner_record_id"] = getattr(common, "connection_owner", None)
        if application is not None:
            for key in ("delivery", "result_session_file"):
                if key in envelope:
                    payload[key] = envelope[key]
            if "delivery" in payload:
                payload["delivery"] = {**payload["delivery"], "count_scope": "application-command-window"}
        payload = _bound_discovery(payload, arguments.launcher_cursor)
        return _render_discovery(payload, common.json_mode)

    assert isinstance(arguments, CommandDescribeArguments)
    launcher_description = None
    application_envelope = None
    if arguments.owner in {"launcher", "all"}:
        try:
            launcher_description = describe_command(arguments.target_command_id)
        except KeyError:
            launcher_description = None
    if launcher_description is not None:
        description = compose_launcher_description(
            launcher_description,
            catalogue_schema=LAUNCHER_CATALOGUE.schema,
            catalogue_fingerprint=LAUNCHER_CATALOGUE.fingerprint,
        )
    else:
        if arguments.owner == "launcher":
            raise LocalCliUsageError("launcher command is not installed")
        selected = selected or _resolve_optional(common, required=True)
        if not isinstance(selected, SelectedRemoteBrain) and not selected.supports_command_interface:
            raise CliError("selected Brain requires upgrade before application discovery")
        envelope = _invoke_application(
            selected,
            "command.describe",
            {"target_command_id": arguments.target_command_id},
            common,
            dependency_tier="bootstrap",
            result_session_file=getattr(common, "result_session_file", None),
        )
        application_envelope = envelope
        payload = _application_description_metadata(selected, envelope, common)
        description = compose_application_description(
            catalogue_schema=_required_text(payload, "catalogue_schema"),
            catalogue_fingerprint=_required_text(payload, "catalogue_fingerprint"),
            payload=payload,
        )
    payload = {"schema": "brain.local-command-description/1", **asdict(description)}
    if isinstance(selected, SelectedRemoteBrain) and application_envelope is not None:
        payload["connection_owner_record_id"] = getattr(common, "connection_owner", None)
    if application_envelope is not None:
        for key in ("delivery", "result_session_file"):
            if key in application_envelope:
                payload[key] = application_envelope[key]
    return _render_discovery(_bound_discovery(payload), common.json_mode)


def _ok_payload(envelope: Mapping[str, object], command_id: str) -> Mapping[str, object]:
    if envelope.get("schema") != "brain.command-result/1" or envelope.get("command") != command_id:
        raise CliError(f"selected Brain {command_id} returned the wrong contract")
    if envelope.get("status") != "ok" or not isinstance(envelope.get("result"), dict):
        error = envelope.get("error")
        message = error.get("message") if isinstance(error, dict) else "discovery failed"
        raise CliError(str(message))
    return envelope["result"]


def _upgrade_required(command_id: str, selected: SelectedBrain) -> LocalExecutionProjection:
    envelope = {
        "schema": "brain.command-result/1",
        "command": command_id,
        "command_version": 1,
        "status": "error",
        "warnings": [],
        "result": None,
        "error": {
            "code": "upgrade_required",
            "message": "The selected Brain predates the canonical command interface.",
            "details": {
                "brain_core_version": selected.version,
                "required_version": ".".join(str(item) for item in (0, 55, 0)),
            },
            "next_action": {"command": "brain.upgrade", "arguments": {}},
            "effects": "none",
            "retryable": False,
        },
    }
    text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    return LocalExecutionProjection(
        "application",
        command_id,
        1,
        envelope,
        text,
        f"{command_id}: upgrade_required — {envelope['error']['message']}",
        True,
        4,
    )


def _render_discovery(payload: Mapping[str, object], json_mode: bool) -> int:
    if json_mode:
        print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
        return 0
    entries = payload.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            print(f"{entry['command_id']}\t{entry['owner']}\t{entry['summary']}")
    else:
        print(f"{payload['command_id']}\t{payload['owner']}")
        inner = payload.get("payload")
        if isinstance(inner, dict) and isinstance(inner.get("summary"), str):
            print(inner["summary"])
    for key in ("delivery", "result_session_file", "application_next_cursor", "launcher_next_cursor", "launcher_pending"):
        if payload.get(key) is not None:
            print(f"{key}: " + json.dumps(payload[key], ensure_ascii=False, separators=(",", ":")))
    return 0


def _required_text(payload: Mapping[str, object], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise CliError(f"selected Brain discovery omitted {name}")
    return value


def _help_text() -> str:
    return """brain 3.0 — canonical Brain command interface

Usage:
  brain <launcher-entry-point> [--request-json JSON|-] [--vault PATH|--brain ID] [--json]
  brain <noun> <verb> [--request-json JSON|-] [--vault PATH|--brain ID] [--json]
  brain command list [--owner application|launcher|all] [filters] [--json]
  brain command describe <command-id> [--owner application|launcher|all] [--json]
  brain session run [--vault PATH|--brain ID] [--operator-key KEY] -- <program> [args...]
  brain --version

Application commands use their canonical noun/verb spelling. Launcher commands
use the entry point advertised by discovery. Run `brain command describe
<command-id> --json` for its exact request schema and minimal example.
Use --result-session-file PATH for a private reusable result context.
Run session start with a missing file to issue it; later calls reuse that file.
Session run accepts the same file option and seeds the job before its program starts.
Omitting the flag returns a new private client file path; managed jobs reuse their private context.
Use --operation ID on an application invocation to select explicitly authorised
specific consent. A session job ends when its root program exits.
Remote result navigation uses --connection-owner UUID from its private recovery selector.
Read an uncertain remote intent with invocation read --connection-owner UUID --connection-intent UUID.
"""


def _result_session_runner(path):
    # Only the credential file path crosses the process boundary.
    from _common._venv import run_managed

    def run(argv, **options):
        return run_managed([*argv, "--result-session-file", path], **options)

    return run


def _discovery_fits(payload):
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8")) <= 8000 and len(json.dumps(payload).encode("utf-8")) <= 32768


def _bound_discovery(payload, initial_launcher_cursor=None):
    """Bound the composed page without cutting an addressed application page."""
    value = dict(payload)
    entries = list(value.get("entries", ()))
    while not _discovery_fits(value):
        launcher = [i for i, entry in enumerate(entries) if entry.get("owner") == "launcher"]
        if not launcher:
            break
        entries.pop(launcher[-1])
        value["entries"] = entries
        remaining = [entry for entry in entries if entry.get("owner") == "launcher"]
        value["launcher_next_cursor"] = ({
            "catalogue_fingerprint": value["catalogues"]["launcher"]["fingerprint"],
            "command_id": remaining[-1]["command_id"],
        } if remaining else initial_launcher_cursor)
        value["launcher_pending"] = True
    if _discovery_fits(value):
        return value
    # Application boundaries/counts belong to its retained view. Never shorten
    # that page and leave the old navigation descriptor attached to it.
    value = {key: value[key] for key in (
        "schema", "owner", "command_id", "command_version", "catalogues",
        "catalogue_schema", "catalogue_fingerprint", "result_session_file",
        "application_next_cursor", "launcher_next_cursor", "launcher_pending",
        "connection_owner_record_id",
    ) if key in value}
    value["entries" if "entries" in payload else "payload"] = [] if "entries" in payload else None
    delivery = payload.get("delivery") or {}
    value["delivery"] = {
        "status": "unavailable", "availability": "unavailable", "count_scope": "composed-command-page",
        "result_id": delivery.get("result_id"), "view_id": delivery.get("view_id"),
        "message": "Composed discovery exceeds its delivery budget; read the retained application result using this result_id and private session file. Do not assume an empty inventory.",
    }
    for key in ("catalogues", "catalogue_schema", "catalogue_fingerprint", "result_session_file"):
        if _discovery_fits(value):
            break
        if key in value:
            value.pop(key)
            value.setdefault("metadata_unavailable", []).append(key)
    return value


def _application_description_metadata(selected, envelope, common):
    """Resolve only metadata required for real dispatch; preserve schema detail references."""
    payload = dict(_ok_payload(envelope, "command.describe"))
    if payload.get("root_type") == "dict" and isinstance(payload.get("fields"), list):
        fields = list(payload["fields"])
        cursor = (envelope.get("delivery") or {}).get("continuation")
        seen = set()
        while cursor is not None:
            marker = json.dumps(cursor, sort_keys=True)
            if marker in seen:
                raise CliError("selected Brain description delivery did not progress")
            seen.add(marker)
            frame = _invoke_application(selected, "result.read", {
                "result_id": envelope["delivery"]["result_id"], "continuation": cursor}, common,
                dependency_tier="stdlib", result_session_file=envelope.get("result_session_file"))
            source = _retained_source(frame, "command.describe")
            fields.extend(_ok_payload(source, "command.describe")["fields"])
            cursor = (frame.get("delivery") or {}).get("continuation")
        payload = {field["field"]: field["value"] for field in fields}
    required = ("catalogue_schema", "catalogue_fingerprint", "command_id", "command_version", "summary", "dependency_tier")
    for key in required:
        value = payload.get(key)
        if isinstance(value, dict) and "detail_reference" in value:
            payload[key] = _application_detail(selected, envelope, value["detail_reference"], common)
    return payload


def _retained_source(frame, command_id):
    """Accept released nested navigation and current direct source envelopes."""
    if frame.get("command") == "result.read":
        source = _ok_payload(frame, "result.read").get("envelope")
    else:
        source = frame
    if not isinstance(source, dict) or source.get("command") != command_id:
        raise CliError("selected Brain retained result has the wrong source")
    return source


def _application_detail(selected, envelope, detail, common):
    """Reconstruct a declared detail through bounded result reads on the same private file."""
    result_id = (envelope.get("delivery") or {}).get("result_id")
    path = envelope.get("result_session_file")
    remote_holder = isinstance(selected, SelectedRemoteBrain) and getattr(common, "connection_owner", None)
    if not result_id or (not path and not remote_holder and getattr(common, "owner_attachment", None) is None):
        raise CliError("selected Brain discovery detail has no reusable result context")
    seen = set()
    chunks = []
    fields = []
    root_type = None
    scalar = None
    while detail is not None:
        if detail in seen:
            raise CliError("selected Brain discovery detail did not progress")
        seen.add(detail)
        frame = _invoke_application(selected, "result.read", {"result_id": result_id, "detail": detail}, common,
                                    dependency_tier="stdlib", result_session_file=path)
        source = _retained_source(frame, envelope["command"])
        payload = _ok_payload(source, envelope["command"])
        if isinstance(payload.get("content"), str):
            chunks.append(payload["content"])
        elif isinstance(payload.get("fragments"), list):
            chunks.extend(item["text"] + item["line_ending"] for item in payload["fragments"])
        elif isinstance(payload, dict) and isinstance(payload.get("fields"), list):
            root_type = payload.get("root_type")
            fields.extend(payload["fields"])
        else:
            scalar = payload
        detail = (frame.get("delivery") or {}).get("next_detail")
    if chunks:
        return "".join(chunks)
    if root_type == "list":
        return [item["value"] for item in sorted(fields, key=lambda item: item["index"])]
    if root_type == "dict":
        return {item["field"]: item["value"] for item in fields}
    return scalar


if __name__ == "__main__":
    main()
