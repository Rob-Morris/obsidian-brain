"""Composition refuses an invalid workspace with one typed refusal; recovery routes run with the verdict.

Every command composes through ``direct.py``: the script CLI here, and MCP
through the same composer. The selected folder is classified once per
invocation, and every command that is not a recovery route refuses, reads
included, with the classifier's details.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

CLI = Path(__file__).resolve().parents[2] / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

import vault_registry
import workspace_registry
from _application.registry import current_application_catalogue
from _bootstrap.workspace_binding import read_workspace_manifest
from _bootstrap.workspace_validity import ELSEWHERE
from _command_interface import script
from _command_interface.direct import (DirectContextComposer, DirectMaintenanceInvoker,
                                       WorkspaceCompatibilityError, compose_direct_context)
from _common._workspace import BindingState, InvalidBindingCause
from _local_cli import main as cli_main
from _repair_common import REPAIR_SCOPES
from test_workspace_validity import (CONDITIONS, FIX_CASES, NEXT_REASON, OFFERED, POSIX_USER, _older, _router,
                                     run_fix, verdict)

Cause = InvalidBindingCause
# Every recovery route a fix can name, admitted initially so the script CLI can run it from the folder.
FIX_COMMANDS = ("workspace.create", "workspace.register", "workspace.unregister", "workspace.update-policy",
                "workspace.update-metadata", "workspace.repair-registry", "runtime.refresh-router")


@pytest.fixture(autouse=True)
def _no_ambient_selection(monkeypatch):
    for name in ("BRAIN_WORKSPACE_DIR", "BRAIN_VAULT_ROOT"):
        monkeypatch.delenv(name, raising=False)


def _allow(root, *commands):
    """Authorise commands initially, as an operator's Brain policy would."""
    path = Path(root) / ".brain/config.yaml"
    config = yaml.safe_load(path.read_text()) if path.exists() else {}
    overrides = config.setdefault("defaults", {}).setdefault("access", {}).setdefault("overrides", {})
    overrides.update({command: True for command in commands})
    path.write_text(yaml.safe_dump(config))


def cli(root, folder, command, payload=None):
    """Run one command through the script CLI (``command.py``) with ``folder`` selected; return code and envelope."""
    out, err = io.StringIO(), io.StringIO()
    argv = [*command.split("."), "--request-json", json.dumps(payload or {}), "--vault", str(root), "--json"]
    if folder is not None:
        argv += ["--workspace", str(folder)]
    code = script.run(argv, stdout=out, stderr=err)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else None), err.getvalue()


def _refusal(root, folder):
    """A read through the script CLI from ``folder``: the refusal's error, or ``None`` when it ran."""
    code, envelope, stderr = cli(root, folder, "vault.read-router")
    assert envelope is not None, stderr
    return envelope["error"] if envelope["status"] == "error" else None


def _ctx(root, local, tmp_path, baseline, monkeypatch=None):
    return SimpleNamespace(root=root, local=local, tmp=tmp_path, baseline=baseline, monkeypatch=monkeypatch)


# ---------------------------------------------------------------------------
# One typed refusal, for every reason that reaches composition
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cause", [cause for cause, setup in CONDITIONS.items() if callable(setup)],
                         ids=lambda cause: cause.value)
def test_each_reason_refuses_a_read_through_the_script_cli(scoped, command_vault_baseline, tmp_path, cause):
    root, local, _app, _parents = scoped
    CONDITIONS[cause](_ctx(root, local, tmp_path, command_vault_baseline))
    expected = verdict(root, local, explicit=True).details
    error = _refusal(root, local)
    assert error["code"] == "conflict", error
    assert error["message"] == expected.message
    details = error["details"]
    assert (details["reason"], details["folder"], details["field"]) == (cause.value, str(local), expected.field)
    assert details["fields"] == list(expected.fields)
    assert details["next_commands"] == list(expected.next_commands)
    assert details["manual_fix"] == expected.manual_fix
    assert details["remediation_command"] == expected.remediation_command
    assert details["supported_version"] == 1


def test_outdated_metadata_keeps_the_released_refusal_and_its_wording(scoped):
    root, local, _app, _parents = scoped
    _older(local)
    error = _refusal(root, local)
    assert error["code"] == "conflict"
    assert error["message"].startswith("Workspace metadata schema legacy; supported schema 1. Run brain workspace upgrade")
    details = error["details"]
    assert (details["reason"], details["folder"], details["detected_version"], details["supported_version"]) == (
        "upgrade_required", str(local), None, 1)
    assert details["remediation_command"] == f"brain workspace upgrade --brain brain --workspace {local}"
    assert details["compatibility"] == "legacy"


def test_a_folder_with_no_binding_is_unbound_and_the_vault_itself_is_global(scoped, tmp_path):
    root, _local, _app, _parents = scoped
    bare = tmp_path / "bare"
    bare.mkdir()
    details = _refusal(root, bare)["details"]
    assert (details["reason"], details["next_commands"]) == ("unbound", [])
    assert _refusal(root, root) is None


def _session_start_details(root, local, monkeypatch):
    """The details session.start reports for ``local``, captured from the model it publishes."""
    from _application.adapter import ApplicationAdapter
    from _application.registry import current_request_resolver
    from test_session_start_owner import _mark_ready

    _managed(monkeypatch)
    _mark_ready(root)
    published = []
    context = compose_direct_context(vault_root=root, command_id="session.start", workspace_dir=local,
                                     result_session="new")
    context = replace(context, session_mirror=SimpleNamespace(publish=published.append))
    result = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        context, "session.start", {}).result
    assert result.status == "ok", result
    return published[0]["workspace_configuration"]


SESSION_REASONS = {
    "malformed_manifest": lambda root, local: (local / ".brain/local/workspace.yaml").write_text("brain: [unclosed\n"),
    "manifest_unreadable": lambda root, local: (local / ".brain/local/workspace.yaml").chmod(0),
    "unregistered": lambda root, local: workspace_registry.save_registry(root, {}),
}


@pytest.mark.parametrize("reason", sorted(SESSION_REASONS))
def test_session_start_reports_exactly_the_refusal_details(scoped, monkeypatch, reason):
    root, local, _app, _parents = scoped
    if reason == "manifest_unreadable" and not POSIX_USER:
        pytest.skip("permission refusal requires non-root POSIX")
    SESSION_REASONS[reason](root, local)
    try:
        refusal = _refusal(root, local)["details"]
        configuration = _session_start_details(root, local, monkeypatch)
    finally:
        (local / ".brain/local/workspace.yaml").chmod(0o644)
    assert refusal["reason"] == reason
    assert configuration["details"] == refusal
    # The folder's own next commands replace the generic registration guidance.
    assert not {"command", "selection", "effect"} & set(configuration)
    assert {"purpose", "remote_boundary"} <= set(configuration)


# ---------------------------------------------------------------------------
# Recovery routes, over the whole catalogue
# ---------------------------------------------------------------------------

RECOVERY_ROUTES = {
    "session.start", "command.list", "command.describe", "access.prepare", "access.request", "access.status",
    "access.reduce", "workspace.register", "workspace.rebind", "workspace.unregister", "workspace.create",
    "workspace.list", "workspace.read", "workspace.update-policy", "workspace.update-metadata",
    "workspace.repair-registry", "runtime.refresh-router", "vault.check", "result.read", "result.search",
    "result.clear", "invocation.read", "vault.read-config", "runtime.status", "runtime.warmup",
    "retrieval.refresh-lexical",
}


def test_each_command_declares_whether_it_is_a_recovery_route():
    declared = {entry.command_id for entry in current_application_catalogue().entries if entry.recovery_route}
    assert declared == RECOVERY_ROUTES


def test_every_offered_fix_is_a_recovery_route_or_a_launcher_command():
    routes = {entry.command_id for entry in current_application_catalogue().entries if entry.recovery_route}
    for _reason, verb in OFFERED:
        words = verb.split()
        if cli_main._launcher_entry_for_argv(words) is None:
            assert ".".join(words) in routes, verb


# ---------------------------------------------------------------------------
# Every next command a recovery route names is itself a recovery route (D6)
# ---------------------------------------------------------------------------
#
# The emitters are read from the source a recovery route runs: each route's
# owner module, the application pipeline that wraps every command
# (``application.py``, and ``context.py``, which composes the access session),
# and the ``_application`` modules each of those imports. A fixed next command
# is the literal first argument of ``CommandNextAction``. Guidance is the text
# of ``InstructionNextAction``, matched against the catalogue's command IDs. A
# next command held on an exception is resolved from that exception's own
# source. Error and finding messages are outside this rule: a manual fix may
# name a command that writes Brain content, to be run from the vault.

NEXT_ACTION_ROOTS = ("_application.application", "_application.context")


def _module_tree(name):
    return ast.parse(Path(importlib.util.find_spec(name).origin).read_text(encoding="utf-8"))


def _imported_application_modules(name):
    """The ``_application`` source modules ``name`` imports, at module or function level."""
    package = name if Path(importlib.util.find_spec(name).origin).name == "__init__.py" else name.rpartition(".")[0]
    found = set()
    for node in ast.walk(_module_tree(name)):
        if isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            base = ".".join(parts[:len(parts) - node.level + 1] + ([node.module] if node.module else [])) \
                if node.level else node.module
            candidates = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        elif isinstance(node, ast.Import):
            candidates = [alias.name for alias in node.names]
        else:
            continue
        for candidate in candidates:
            if not (candidate or "").startswith("_application"):
                continue
            try:
                spec = importlib.util.find_spec(candidate)
            except ModuleNotFoundError:
                continue
            if spec is not None and (spec.origin or "").endswith(".py"):
                found.add(candidate)
    return found


def _recovery_emitter_modules():
    roots = {entry.executor.__module__ for entry in current_application_catalogue().entries if entry.recovery_route}
    roots |= set(NEXT_ACTION_ROOTS)
    modules = set(roots)
    for root in roots:
        modules |= _imported_application_modules(root)
    return modules


def _router_source_next_commands():
    from _common._text_encoding import REPAIRABLE_TEXT_CODES, TextDiagnosis
    from _lifecycle.router_errors import UnreadableRouterSourceError

    return {UnreadableRouterSourceError("source.md", diagnosis).next_command
            for diagnosis in (TextDiagnosis(sorted(REPAIRABLE_TEXT_CODES)[0], True, b""), TextDiagnosis("not_utf8"))}


def _text_refusal_remedies():
    from _common._document_revision import NonStandardVaultTextError, UnreadableVaultTextFilesError
    from _common._text_encoding import REPAIRABLE_TEXT_CODES

    codes = (*sorted(REPAIRABLE_TEXT_CODES), "not_utf8")
    return ({NonStandardVaultTextError("note.md", code).remedy for code in codes} |
            {UnreadableVaultTextFilesError((("note.md", code, ""),)).remedy for code in codes})


def _index_refresh_commands():
    """Fail each stage of the post-transition index refresh and record the command it names."""
    from unittest import mock
    from _portable import lexical_maintenance, router_maintenance
    from _portable.transition_indexes import IndexRefreshIncomplete, reconcile_artefact_indexes

    def fail(*_args, **_kwargs):
        raise OSError("refresh failed")

    built = SimpleNamespace(status="ok")
    stages = ((mock.patch.object(router_maintenance, "maintain_router", fail),),
              (mock.patch.object(router_maintenance, "maintain_router", lambda *a, **k: built),
               mock.patch.object(lexical_maintenance, "maintain_lexical_index", fail)))
    commands = set()
    for patches in stages:
        for patch in patches:
            patch.start()
        try:
            with pytest.raises(IndexRefreshIncomplete) as incomplete:
                reconcile_artefact_indexes("/nonexistent-vault")
            commands.add(incomplete.value.command_id)
        finally:
            for patch in reversed(patches):
                patch.stop()
    return commands


# A next command carried on an exception, resolved from that exception's own source.
DYNAMIC_NEXT_COMMANDS = {
    ("_application._router_maintenance", "exc.next_command"): _router_source_next_commands,
    ("_application._text_warnings", "exc.remedy"): _text_refusal_remedies,
    ("_application._transition_indexes", "exc.command_id"): _index_refresh_commands,
}


def _guidance_text(function, argument):
    """The literal text of an ``InstructionNextAction`` argument, following a local name to its assignments."""
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        return [argument.value]
    if isinstance(argument, ast.JoinedStr):
        return ["".join(part.value for part in argument.values if isinstance(part, ast.Constant))]
    if isinstance(argument, ast.Call) and getattr(argument.func, "id", None) == "run_elsewhere":
        # The projection's own manual fix: it names the downgraded command by design, to run elsewhere.
        return []
    if isinstance(argument, ast.Name) and function is not None:
        return [text for node in ast.walk(function) if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == argument.id for target in node.targets)
                for text in _guidance_text(None, node.value)]
    raise AssertionError(f"guidance text cannot be read statically: {ast.unparse(argument)}")


def recovery_next_commands():
    """Every (kind, emitter, command) a recovery route can name as its next step, read from the real emitters.

    ``kind`` is ``next_action`` for a structured ``CommandNextAction`` and
    ``guidance`` for a command named in ``InstructionNextAction`` text.
    """
    command_ids = sorted((entry.command_id for entry in current_application_catalogue().entries), key=len,
                         reverse=True)
    mention = re.compile(r"(?<![\w.-])(" + "|".join(map(re.escape, command_ids)) + r")(?![\w-])")
    named = set()
    for module in sorted(_recovery_emitter_modules()):
        tree = _module_tree(module)
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            kind = getattr(call.func, "id", getattr(call.func, "attr", None))
            argument = call.args[0]
            if kind == "CommandNextAction":
                if isinstance(argument, ast.Constant):
                    named.add(("next_action", f"{module}:{call.lineno}", argument.value))
                    continue
                key = (module, ast.unparse(argument))
                assert key in DYNAMIC_NEXT_COMMANDS, f"unresolved dynamic next command at {module}:{call.lineno}"
                named |= {("next_action", f"{module}:{key[1]}", command) for command in DYNAMIC_NEXT_COMMANDS[key]()}
            elif kind == "InstructionNextAction":
                enclosing = next((function for function in functions if function.lineno <= call.lineno
                                  <= function.end_lineno and call in ast.walk(function)), None)
                for text in _guidance_text(enclosing, argument):
                    named |= {("guidance", f"{module}:{call.lineno}", command) for command in mention.findall(text)}
    return named


def _manual_fix_for(result, command, vault):
    """The projected refusal's manual fix: ``command`` rendered to run from the vault, and no runnable next command."""
    from _application.projection import project_identity
    from _application.results import InstructionNextAction

    action = result.error.next_action
    assert isinstance(action, InstructionNextAction), action
    rendered = " ".join(("brain", *project_identity(command).cli_argv, "--vault", str(vault)))
    assert action.instruction.startswith(f"Run {rendered}"), action.instruction
    assert ELSEWHERE in action.instruction and "--workspace" not in action.instruction, action.instruction
    return action.instruction


def test_every_next_command_a_recovery_route_names_runs_there_or_is_given_as_a_manual_fix(scoped):
    """Guidance names only recovery routes; a structured next command outside them is downgraded to a manual fix."""
    from _application.application import as_manual_fix_in_invalid_workspace
    from _application.results import CommandError, CommandNextAction, Error, ErrorCode

    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    selected = SimpleNamespace(vault_root=Path(root))
    invalid = SimpleNamespace(workspace_verdict=verdict(root, local, explicit=True), selected_brain=selected)
    valid = SimpleNamespace(workspace_verdict=None, selected_brain=selected)
    catalogue = current_application_catalogue()
    routes = catalogue.recovery_route_ids
    named = recovery_next_commands()
    # The scan reaches the generic emitters, session.start's warm-up guidance and the exception-held commands.
    assert {"invocation.read", "vault.read-config", "access.status", "runtime.refresh-router", "runtime.status",
            "runtime.warmup", "retrieval.refresh-lexical", "vault.repair-text"} <= {c for _k, _s, c in named}
    for _kind, site, command in sorted(named):
        if _kind == "guidance":
            assert command in routes, site
    # vault.repair-text writes Brain content, so it is the one structured next command outside the routes.
    assert {c for kind, _s, c in named if kind == "next_action" and c not in routes} == {"vault.repair-text"}
    source = next(entry for entry in catalogue.entries if entry.command_id == "runtime.refresh-router")
    for _kind, site, command in sorted(named):
        if _kind != "next_action":
            continue
        refused = Error(source.command_id, source.command_version,
                        CommandError(ErrorCode.CONFLICT, "refused", None, CommandNextAction(command)))
        projected = as_manual_fix_in_invalid_workspace(invalid, catalogue, refused)
        assert as_manual_fix_in_invalid_workspace(valid, catalogue, refused) is refused
        if command in routes:
            assert projected is refused, site
        else:
            _manual_fix_for(projected, command, root)


def test_every_command_outside_the_recovery_routes_refuses_in_an_invalid_folder(scoped):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    try:
        for entry in current_application_catalogue().entries:
            if entry.command_id.startswith("result."):
                continue  # navigation needs an owned result session; admitted in its own test below
            if entry.recovery_route:
                context = composer.compose(command_id=entry.command_id)
                assert context.workspace_verdict.cause is Cause.UNREGISTERED, entry.command_id
            else:
                with pytest.raises(WorkspaceCompatibilityError) as refused:
                    composer.compose(command_id=entry.command_id)
                assert refused.value.details.reason == "unregistered", entry.command_id
    finally:
        composer.close()


def test_a_valid_folder_composes_every_command_with_its_verdict(scoped):
    root, local, _app, _parents = scoped
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    try:
        for entry in current_application_catalogue().entries:
            if entry.command_id.startswith("result."):
                continue  # navigation needs an owned result session
            context = composer.compose(command_id=entry.command_id)
            assert context.workspace_verdict.state is BindingState.VALID, entry.command_id
            assert context.workspace_verdict.metadata.folder == local
    finally:
        composer.close()


def test_the_vault_itself_and_no_folder_compose_without_a_verdict(scoped):
    root, _local, _app, _parents = scoped
    for folder in (None, root):
        assert compose_direct_context(vault_root=root, command_id="artefact.list",
                                      workspace_dir=folder).workspace_verdict is None


@pytest.mark.skipif(not POSIX_USER, reason="permission refusal requires non-root POSIX")
@pytest.mark.parametrize("with_folder", [True, False])
def test_an_unreadable_vault_registry_refuses_every_command(scoped, with_folder):
    root, local, _app, _parents = scoped
    registry = Path(vault_registry.registry_path())
    registry.chmod(0)
    try:
        for entry in current_application_catalogue().entries:
            with pytest.raises(WorkspaceCompatibilityError) as refused:
                compose_direct_context(vault_root=root, command_id=entry.command_id,
                                       workspace_dir=local if with_folder else None)
            assert refused.value.details.reason == "vault_registry_unreadable", entry.command_id
            assert str(registry) in refused.value.details.manual_fix
    finally:
        registry.chmod(0o644)


@pytest.mark.parametrize("broken", [b"{broken", b"\xff\xfe not utf-8"], ids=["not-json", "not-utf-8"])
def test_an_unreadable_router_leaves_the_folder_unclassified(scoped, broken):
    root, local, _app, _parents = scoped
    (root / ".brain/local/compiled-router.json").write_bytes(broken)
    with pytest.raises(WorkspaceCompatibilityError) as refused:
        compose_direct_context(vault_root=root, command_id="artefact.list", workspace_dir=local)
    details = refused.value.details
    assert (details.reason, details.manual_fix) == ("router_unavailable", None)
    assert details.next_commands == (f"brain runtime refresh-router --vault {root}",)
    verdict_ = compose_direct_context(vault_root=root, command_id="runtime.refresh-router",
                                      workspace_dir=local).workspace_verdict
    assert (verdict_.state, verdict_.cause) == (BindingState.UNCLASSIFIED, Cause.ROUTER_UNAVAILABLE)
    assert verdict_.metadata.folder == local


# ---------------------------------------------------------------------------
# Every offered fix, run through the script CLI from the refusing folder
# ---------------------------------------------------------------------------

def run_cli_fix(root, folder, tmp_path, details, *, vault=None):
    """Run the refusal's first command: launcher commands in process, application commands through the script CLI."""
    command = details.next_commands[0]
    common, words = cli_main._parse_common(shlex.split(command)[1:])
    if cli_main._launcher_entry_for_argv(words) is not None:
        return run_fix(details.reason, command, folder, tmp_path, vault=vault)
    target = Path(vault_registry.require_live(common.brain_id)) if common.brain_id else Path(common.vault)
    payload = json.loads(common.request_json) if common.request_json else {}
    code, envelope, stderr = cli(target, folder, ".".join(words), payload)
    assert envelope is not None and envelope["status"] == "ok", (command, envelope, stderr)
    return envelope


@pytest.mark.parametrize("case", sorted(FIX_CASES), ids=lambda case: f"{case[0]}:{case[1]}")
def test_each_offered_command_runs_through_the_script_cli_and_the_refusal_moves_on(
        scoped, command_vault_baseline, tmp_path, monkeypatch, case):
    root, local, _app, _parents = scoped
    FIX_CASES[case](_ctx(root, local, tmp_path, command_vault_baseline, monkeypatch))
    details = verdict(root, local, explicit=True).details
    assert _refusal(root, local)["details"]["reason"] == details.reason == case[0]
    for brain in {Path(root), *(Path(path) for path in [tmp_path / "claimant"] if path.is_dir())}:
        _allow(brain, *FIX_COMMANDS)
    run_cli_fix(root, local, tmp_path, details)
    after = _refusal(root, local)
    assert (after["details"]["reason"] if after else None) == NEXT_REASON[case]
    if NEXT_REASON[case] == case[0]:
        assert after["details"]["next_commands"][:1] != list(details.next_commands[:1])


def test_a_stale_router_is_refreshed_from_the_folder_through_the_script_cli(scoped, tmp_path):
    root, local, _app, _parents = scoped
    hub = root / _router(root)["artefact_index"]["workspace/alpha"]["path"]
    hub.unlink()
    _allow(root, *FIX_COMMANDS)
    first = _refusal(root, local)["details"]
    assert first["reason"] == "hub_missing" and "runtime refresh-router" in first["next_commands"][0]
    run_cli_fix(root, local, tmp_path, verdict(root, local, explicit=True).details)
    second = _refusal(root, local)["details"]
    assert second["reason"] == "hub_missing" and "workspace create" in second["next_commands"][0]
    run_cli_fix(root, local, tmp_path, verdict(root, local, explicit=True).details)
    assert _refusal(root, local) is None


def test_the_agent_skills_folder_is_fixed_through_the_script_cli(command_vault_clone, tmp_path):
    import compile_router

    root = command_vault_clone.vault_root
    vault_registry.register(root, "brain")
    local = tmp_path / "agent-skills"
    (local / ".brain/local").mkdir(parents=True)
    (local / ".brain/local/workspace.yaml").write_text("brain: brain\nslug: agent-skills\n")
    compile_router.persist_compiled_router(str(root), compile_router.compile(str(root)))
    _allow(root, *FIX_COMMANDS, "artefact.create")
    seen = []
    while (error := _refusal(root, local)) is not None:
        seen.append(error["details"]["reason"])
        run_cli_fix(root, local, tmp_path, verdict(root, local, explicit=True).details)
    assert seen == ["hub_missing", "unregistered"]
    code, envelope, stderr = cli(root, local, "artefact.create",
                                 {"type": "living/design", "title": "Skill Notes", "key": "skill-notes"})
    assert envelope["status"] == "ok", (envelope, stderr)
    assert read_workspace_manifest(local)["schema_version"] == 1


# ---------------------------------------------------------------------------
# The composed verdict reaches the recovery routes that report it
# ---------------------------------------------------------------------------

def _managed(monkeypatch):
    """session.start is a managed-tier command; the test process stands in for the managed runtime."""
    import _command_interface.direct as direct

    monkeypatch.setattr(direct, "current_process_in_managed_runtime", lambda _root: True)


def test_session_start_reports_the_composed_details(scoped, monkeypatch):
    from _application.adapter import ApplicationAdapter
    from _application.registry import current_request_resolver
    from test_session_start_owner import _mark_ready

    root, local, _app, _parents = scoped
    _managed(monkeypatch)
    _mark_ready(root)
    (local / ".brain/local/workspace.yaml").write_text("brain: [unclosed\n")
    context = compose_direct_context(vault_root=root, command_id="session.start", workspace_dir=local,
                                     result_session="new")
    result = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        context, "session.start", {}).result
    assert result.status == "ok", result
    assert "malformed_manifest" in result.result.content
    assert str(local / ".brain/local/workspace.yaml") in result.result.content


def test_result_navigation_runs_in_an_invalid_folder(scoped, monkeypatch):
    from _application.adapter import ApplicationAdapter
    from _application.registry import current_request_resolver
    from test_session_start_owner import _mark_ready

    root, local, _app, _parents = scoped
    _managed(monkeypatch)
    _mark_ready(root)
    workspace_registry.save_registry(root, {})
    start = compose_direct_context(vault_root=root, command_id="session.start", workspace_dir=local,
                                   result_session="new")
    projection = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        start, "session.start", {})
    assert projection.result.status == "ok", projection.result
    credential = projection.result_session_credential
    assert credential
    for command_id in ("result.read", "result.search", "result.clear"):
        context = compose_direct_context(vault_root=root, command_id=command_id, workspace_dir=local,
                                         result_session=credential)
        assert context.workspace_verdict.cause is Cause.UNREGISTERED
    # session.start's retained pages can be read from the invalid folder.
    result_id = projection.structured_content["delivery"]["result_id"]
    reader = compose_direct_context(vault_root=root, command_id="result.read", workspace_dir=local,
                                    result_session=credential)
    page = ApplicationAdapter(current_application_catalogue(), current_request_resolver()).invoke(
        reader, "result.read", {"result_id": result_id})
    assert page.structured_content["status"] == "ok", page.structured_content


@pytest.mark.parametrize("command_id,payload", [
    ("runtime.status", {}),
    ("runtime.warmup", {}),
    ("vault.read-config", {}),
    ("invocation.read", {"invocation_id": "never-recorded"}),
    ("retrieval.refresh-lexical", {}),
])
def test_each_named_next_step_runs_in_an_invalid_folder(scoped, command_id, payload):
    from test_session_start_owner import _mark_ready

    root, local, _app, _parents = scoped
    _mark_ready(root)  # runtime.warmup then joins the recorded ready state instead of starting a worker
    workspace_registry.save_registry(root, {})
    assert _refusal(root, local)["details"]["reason"] == "unregistered"
    _allow(root, command_id)
    code, envelope, stderr = cli(root, local, command_id, payload)
    assert envelope is not None and envelope["status"] == "ok", (envelope, stderr)
    if command_id == "runtime.warmup":
        assert envelope["result"]["request_outcome"] == "already_ready"


# A Brain-content repair named by a recovery route's refusal: refresh-router meeting a repairable router
# source, and workspace.create meeting a repairable creation template (the text refusal every command shares).
TEXT_REPAIR_CASES = {
    "runtime.refresh-router": ("_Config/Taxonomy/Living/notes.md", {"force": True}),
    "workspace.create": ("_Config/Templates/Living/Workspaces.md", {"key": "sweep", "title": "Sweep"}),
}


@pytest.mark.parametrize("valid", [False, True], ids=["invalid-folder", "valid-folder"])
@pytest.mark.parametrize("command_id", sorted(TEXT_REPAIR_CASES))
def test_a_recovery_route_names_vault_repair_text_as_a_manual_fix_only_in_an_invalid_folder(
        scoped, command_id, valid):
    root, local, _app, _parents = scoped
    relative, payload = TEXT_REPAIR_CASES[command_id]
    source = root / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes("# text\n".encode("utf-16"))
    if not valid:
        workspace_registry.save_registry(root, {})
        assert _refusal(root, local)["details"]["reason"] == "unregistered"
    _allow(root, command_id)
    code, envelope, stderr = cli(root, local, command_id, payload)
    assert envelope is not None and envelope["status"] == "error", (envelope, stderr)
    assert envelope["error"]["details"]["reason"] == "utf16_bom" or relative in envelope["error"]["message"]
    action = envelope["error"]["next_action"]
    if valid:
        assert action["command_id"] == "vault.repair-text", action
    else:
        assert "command_id" not in action, action
        assert action["instruction"].startswith(f"Run brain vault repair-text --vault {root}"), action
        assert ELSEWHERE in action["instruction"] and "--workspace" not in action["instruction"], action


def _rendered_fix(instruction):
    """The command a manual fix names, and the parts the script CLI needs to run it."""
    rendered = instruction[len("Run "):instruction.index(f" from {ELSEWHERE}")]
    common, words = cli_main._parse_common(shlex.split(rendered)[1:])
    return Path(common.vault), ".".join(words), json.loads(common.request_json) if common.request_json else {}


def test_a_broken_router_and_a_repairable_source_do_not_cycle(scoped):
    """refresh-router names vault.repair-text as a manual fix; run from the vault, it lets the refresh succeed."""
    root, local, _app, _parents = scoped
    (root / ".brain/local/compiled-router.json").write_bytes(b"{broken")
    source = root / "_Config/Taxonomy/Living/notes.md"
    source.write_bytes("# text\n".encode("utf-16"))
    _allow(root, "runtime.refresh-router", "vault.repair-text")
    code, refused, stderr = cli(root, local, "runtime.refresh-router", {"force": True})
    assert refused is not None and refused["status"] == "error", (refused, stderr)
    action = refused["error"]["next_action"]
    assert "command_id" not in action and ELSEWHERE in action["instruction"], action
    vault, command_id, payload = _rendered_fix(action["instruction"])
    assert (vault, command_id) == (root, "vault.repair-text")
    code, repaired, stderr = cli(vault, None, command_id, payload)
    assert repaired is not None and repaired["status"] == "ok", (repaired, stderr)
    code, refreshed, stderr = cli(root, local, "runtime.refresh-router", {"force": True})
    assert refreshed is not None and refreshed["status"] == "ok", (refreshed, stderr)
    assert _refusal(root, local) is None


def test_a_non_utf8_router_refuses_naming_refresh_router_which_repairs_it_from_the_folder(scoped):
    root, local, _app, _parents = scoped
    (root / ".brain/local/compiled-router.json").write_bytes(b"\xff\xfe not utf-8")
    error = _refusal(root, local)
    assert error["code"] == "conflict", error
    details = error["details"]
    assert details["reason"] == "router_unavailable" and details["folder"] == str(local)
    assert details["next_commands"] == [f"brain runtime refresh-router --vault {root}"]
    assert details["remediation_command"] == details["next_commands"][0] and details["manual_fix"] is None
    assert error["next_action"] is None and error["message"].endswith(f"Run {details['next_commands'][0]}.")
    _allow(root, "runtime.refresh-router")
    code, refreshed, stderr = cli(root, local, "runtime.refresh-router", {"force": True})
    assert refreshed is not None and refreshed["status"] == "ok", (refreshed, stderr)
    assert _refusal(root, local) is None


@pytest.mark.skipif(not POSIX_USER, reason="permission refusal requires non-root POSIX")
def test_an_unreadable_vault_registry_projects_its_refusal_through_the_script_cli(scoped):
    root, local, _app, _parents = scoped
    registry = Path(vault_registry.registry_path())
    registry.chmod(0)
    try:
        error = _refusal(root, local)
    finally:
        registry.chmod(0o644)
    assert error["code"] == "conflict" and error["next_action"] is None, error
    details = error["details"]
    assert (details["reason"], details["folder"], details["next_commands"], details["remediation_command"]) == (
        "vault_registry_unreadable", str(local), [], "")
    assert details["manual_fix"] == f"Restore read access to {registry}."


def test_a_stale_router_is_refreshed_before_registering_an_unregistered_folder(scoped):
    """A recovery route that needs a fresh router names the refresh, which runs from the same folder."""
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    taxonomy = root / "_Config/Taxonomy/Living/notes.md"
    taxonomy.write_text(taxonomy.read_text() + "\nEdited after the router was compiled.\n")
    _allow(root, *FIX_COMMANDS)
    payload = {"slug": "alpha"}
    code, refused, stderr = cli(root, local, "workspace.register", payload)
    assert refused is not None and refused["status"] == "error", (refused, stderr)
    assert refused["error"]["next_action"]["command_id"] == "runtime.refresh-router", refused
    code, refreshed, stderr = cli(root, local, "runtime.refresh-router", {})
    assert refreshed is not None and refreshed["status"] == "ok", (refreshed, stderr)
    code, registered, stderr = cli(root, local, "workspace.register", payload)
    assert registered is not None and registered["status"] == "ok", (registered, stderr)
    assert _refusal(root, local) is None


def test_one_long_lived_composer_classifies_each_invocation_afresh(scoped):
    import compile_router

    root, local, _app, _parents = scoped
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    try:
        assert composer.compose(command_id="artefact.list").workspace_verdict.state is BindingState.VALID
        (root / _router(root)["artefact_index"]["workspace/alpha"]["path"]).unlink()
        with pytest.raises(WorkspaceCompatibilityError) as stale:
            composer.compose(command_id="artefact.list")
        assert stale.value.details.reason == "hub_missing"
        assert "runtime refresh-router" in stale.value.details.next_commands[0]
        compile_router.persist_compiled_router(str(root), compile_router.compile(str(root)))
        with pytest.raises(WorkspaceCompatibilityError) as recompiled:
            composer.compose(command_id="artefact.list")
        assert recompiled.value.details.reason == "hub_missing"
        assert "workspace create" in recompiled.value.details.next_commands[0]
    finally:
        composer.close()


def test_classifying_leaves_the_shared_router_snapshot_unchanged(scoped):
    import copy

    root, local, _app, _parents = scoped
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    try:
        shared = composer._derived_snapshots.peek_router()
        before = copy.deepcopy(shared)
        composer.compose(command_id="artefact.list")
        workspace_registry.save_registry(root, {})
        composer.compose(command_id="vault.check")
        assert composer._derived_snapshots.peek_router() is shared and shared == before
    finally:
        composer.close()


@pytest.mark.parametrize("command_id", ["vault.check", "session.start"])
def test_a_reporting_recovery_route_classifies_its_folder_once(scoped, monkeypatch, command_id):
    import _bootstrap.workspace_validity as validity
    from test_session_start_owner import _mark_ready

    root, local, _app, _parents = scoped
    _managed(monkeypatch)
    _mark_ready(root)
    workspace_registry.save_registry(root, {})
    calls = []
    original = validity.resolve_selected_workspace_binding
    monkeypatch.setattr(validity, "resolve_selected_workspace_binding",
                        lambda *args, **kwargs: calls.append(kwargs) or original(*args, **kwargs))
    _allow(root, command_id)
    code, envelope, stderr = cli(root, local, command_id, {"check": "workspace_contract"} if command_id == "vault.check" else {})
    assert envelope is not None and envelope["status"] == "ok", (envelope, stderr)
    assert len(calls) == 1 and calls[0]["explicit"] is True


def test_an_internal_classifier_fault_is_an_internal_error_not_an_invalid_request(scoped, monkeypatch):
    import _bootstrap.workspace_validity as validity

    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})

    def broken(_facts):
        raise ValueError("builder fault")

    monkeypatch.setitem(validity.BUILDERS, Cause.UNREGISTERED, broken)
    code, envelope, stderr = cli(root, local, "vault.read-router")
    assert (code, envelope) == (4, None)
    assert "internal_error" in stderr and "invalid request" not in stderr


def test_a_live_query_is_not_refreshed_in_a_folder_that_became_invalid(scoped, monkeypatch):
    """result.read reaches only owned results: a refresh would run the source where composition refuses it."""
    import _application.application as application
    from _application.adapter import ApplicationAdapter
    from _application.registry import current_request_resolver
    from test_session_start_owner import _mark_ready

    root, local, _app, _parents = scoped
    _managed(monkeypatch)
    _mark_ready(root)
    _allow(root, "artefact.list")
    adapter = ApplicationAdapter(current_application_catalogue(), current_request_resolver())
    start = compose_direct_context(vault_root=root, command_id="session.start", workspace_dir=local,
                                   result_session="new")
    credential = adapter.invoke(start, "session.start", {}).result_session_credential
    listing = adapter.invoke(compose_direct_context(vault_root=root, command_id="artefact.list", workspace_dir=local,
                                                    result_session=credential), "artefact.list", {})
    assert listing.structured_content["status"] == "ok", listing.structured_content
    result_id = listing.structured_content["delivery"]["result_id"]
    workspace_registry.save_registry(root, {})
    router = root / ".brain/local/compiled-router.json"
    stat = router.stat()
    os.utime(router, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))  # the live query is now stale
    ran = []
    original = application.CommandApplication._invoke
    monkeypatch.setattr(application.CommandApplication, "_invoke",
                        lambda self, request: ran.append(type(request).__name__) or original(self, request))
    reader = compose_direct_context(vault_root=root, command_id="result.read", workspace_dir=local,
                                    result_session=credential)
    page = adapter.invoke(reader, "result.read", {"result_id": result_id}).structured_content
    assert ran == ["ResultReadRequest"]
    assert page["status"] == "error" and page["error"]["details"]["reason"] == "unregistered", page
    assert page["error"]["message"] == _refusal(root, local)["message"]


def test_vault_check_reports_the_composed_verdict_with_reason_field_and_workspace(scoped):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    _allow(root, "vault.check")
    code, envelope, stderr = cli(root, local, "vault.check", {"check": "workspace_contract"})
    assert envelope is not None and envelope["status"] == "ok", (envelope, stderr)
    [finding] = [item for item in envelope["result"]["findings"] if item["code"] == "workspace_registry_missing"]
    assert finding["severity"] == "error"
    # The wire omits evidence; the raw finding built from the composed verdict declares it.
    import check

    context = compose_direct_context(vault_root=root, command_id="vault.check", workspace_dir=local)
    raw = check.run_checks(root, workspace_dir=local, workspace_verdict=context.workspace_verdict)["findings"]
    [declared] = [item for item in raw if item.get("code") == "workspace_registry_missing"]
    assert declared["severity"] == "error"
    assert declared["evidence"] == {"reason": "unregistered", "field": None, "workspace": "workspace/alpha"}


def test_the_maintenance_invoker_returns_the_typed_refusal_intact(scoped):
    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    try:
        result = DirectMaintenanceInvoker(composer).repair(REPAIR_SCOPES["temporaries"],
                                                         invocation_id="maintenance-test")
    finally:
        composer.close()
    assert result.status == "error" and result.error.code.value == "conflict"
    assert result.error.details.reason == "unregistered"
    assert result.error.details.next_commands


def test_mcp_projects_the_typed_refusal(scoped):
    import asyncio
    from _application.registry import current_request_resolver
    from brain_mcp._command_adapter import register_application_tools
    from mcp.server import MCPServer

    root, local, _app, _parents = scoped
    workspace_registry.save_registry(root, {})
    composer = DirectContextComposer(vault_root=root, workspace_dir=local)
    mcp = MCPServer("workspace-validity")

    def compose(*, command_id, catalogue, mcp_context, **metadata):
        return composer.compose(command_id=command_id, **metadata)

    try:
        register_application_tools(mcp, catalogue=current_application_catalogue(), resolver=current_request_resolver(),
                                   context_factory=compose, invocation_guard=lambda: None)
        response = asyncio.run(mcp.call_tool("vault_read-router", {}))
    finally:
        composer.close()
    assert response.is_error
    details = response.structured_content["error"]["details"]
    assert details["reason"] == "unregistered" and details["next_commands"]
