#!/usr/bin/env python3
"""Record one released Brain Core's CLI contract as a compatibility fixture set.

Runs inside a Brain Lab run whose Brain and CLI were installed from one
release (see ``docs/CONTRIBUTING.md#cli-compatibility-fixtures``). A set
records the release's contract, not answers to any particular CLI:

- what the Core accepts: the closed request schema ``command.describe``
  publishes for every catalogue command, resolved through ``result.read``,
  the flags of its own ``command.py`` parser, and the options its private
  job-initialisation parser declares;
- what the Core returns: one self-contained sample response sequence per
  route the CLI reads, and the Brain state files the launcher reads with its
  bundled Core.

Sets are append-only, so ``--surface`` records only the named files, for
adding to a set recorded earlier from the same release.

It enumerates the catalogue and parser through the recorded Core's own
modules, so it follows that Core's private layout; the image ships it beside
``cli_compat_fixture``, which owns the set format: sanitising, encoding and
the index of file digests.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli_compat_fixture as fixture  # noqa: E402

WORKSPACE_KEY = "compat"
SEEDED_FINDINGS = 60
LIST_REQUEST = {"owner": "application", "refresh": False, "page_size": 25}
EPOCH_REQUEST = {"owner": "application", "page_size": 1}
DESCRIBED_WITH_DETAIL = "document.structured-edit"
MISSING_REFERENCE = "Ideas/cli-compat-missing.md"
# Core-owned files are evidence verbatim; sanitising must not change them.
VERBATIM = (
    "state/vault/.brain-core/VERSION",
    "state/vault/.brain-core/approval-contract.json",
    "state/vault/.brain-core/brain_mcp/requirements.txt",
    "state/vault/.brain-core/brain_mcp/requirements-semantic.txt",
    "state/vault/.brain-core/scripts/_common/_venv.py",
    "state/vault/.brain-core/scripts/_bootstrap/workspace_schema.py",
)


class RecordingFailure(RuntimeError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RecordingFailure(message)


class ReleasedCore:
    """The released Brain, invoked through its own ``command.py``."""

    def __init__(self, vault: Path) -> None:
        self.vault = vault
        self.command_script = vault / ".brain-core" / "scripts" / "command.py"
        # Non-managed tiers run on the launcher interpreter, as the CLI's do.
        self.launcher = Path(sys.executable).resolve()

    def python(self, tier: str) -> Path:
        if tier != "managed":
            return self.launcher
        from _common._venv import find_runnable_python

        candidate = find_runnable_python(self.vault, launcher=self.launcher)
        _require(candidate is not None, "the released Brain has no runnable managed runtime")
        return Path(candidate).absolute()

    def invoke(self, command: str, request: dict, *, tier: str, session: str | None = None,
               workspace: Path | None = None) -> dict:
        noun, verb = command.split(".", 1)
        argv = [str(self.python(tier)), str(self.command_script), noun, verb,
                "--request-json", json.dumps(request, ensure_ascii=False, separators=(",", ":")),
                "--vault", str(self.vault), "--json"]
        if workspace is not None:
            argv.extend(("--workspace", str(workspace)))
        if session is not None:
            argv.extend(("--result-session-file", session))
        completed = subprocess.run(argv, env={**os.environ, "PYTHONIOENCODING": "utf-8"}, capture_output=True,
                                   text=True, encoding="utf-8", timeout=300, check=False)
        stdout = json.loads(completed.stdout) if completed.stdout.strip() else ""
        return {"command": command, "request": request, "returncode": completed.returncode,
                "stdout": stdout, "stderr": completed.stderr}

    def describe(self, command: str, *, workspace: Path | None = None) -> tuple[dict, str]:
        exchange = self.invoke("command.describe", {"target_command_id": command}, tier="bootstrap",
                               workspace=workspace)
        tier = _ok(exchange, "command.describe")["result"].get("dependency_tier")
        _require(isinstance(tier, str), f"{command} description has no dependency tier")
        return exchange, tier


def _ok(exchange: dict, command: str) -> dict:
    envelope = exchange["stdout"]
    _require(exchange["returncode"] == 0 and isinstance(envelope, dict) and envelope.get("status") == "ok"
             and envelope.get("command") == command,
             f"{exchange['command']} {exchange['request']} did not return an ok {command}: "
             f"{exchange['returncode']} {str(envelope)[:400]} {exchange['stderr'][:400]}")
    return envelope


def _run_cli(*argv: str, request: dict) -> dict:
    """Run the installed CLI; job children inherit the supervisor's owner descriptor."""
    completed = subprocess.run(["brain", *argv, "--request-json", json.dumps(request), "--json"],
                               capture_output=True, text=True, timeout=600, close_fds=False, check=False)
    try:
        envelope = json.loads(completed.stdout)
    except json.JSONDecodeError:
        envelope = None
    _require(completed.returncode == 0 and isinstance(envelope, dict) and envelope.get("status") == "ok",
             f"brain {' '.join(argv)} failed: {completed.returncode} {completed.stdout[:400]} {completed.stderr[:400]}")
    return envelope["result"]


def register_workspace(workspace: Path) -> None:
    """Inside ``brain session run``: consent to and perform the workspace registration."""
    status = _run_cli("access", "status", request={"target_command_id": "workspace.register"})
    review = status["command"]["command_review"]
    _run_cli("access", "request", request={"consent": {"scope": "command", "command_id": "workspace.register",
                                                     "review": review}})
    _run_cli("workspace", "register", "--workspace", str(workspace), request={"slug": WORKSPACE_KEY})


def _create_workspace(vault: Path, workspace: Path) -> None:
    _run_cli("workspace", "create", "--vault", str(vault),
           request={"key": WORKSPACE_KEY, "title": "CLI compatibility"})
    workspace.mkdir()
    completed = subprocess.run(
        ["brain", "session", "run", "--vault", str(vault), "--",
         sys.executable, os.path.abspath(__file__), "register-workspace", "--workspace", str(workspace)],
        capture_output=True, text=True, timeout=900, check=False)
    _require(completed.returncode == 0,
             f"workspace registration failed: {completed.stdout[-800:]} {completed.stderr[-800:]}")


def _detail_chain(brain: ReleasedCore, envelope: dict, reference: str) -> list[dict]:
    """A deferred value's pages, read through ``next_detail`` as the CLI's detail reader does."""
    chain = []
    while reference is not None:
        exchange = brain.invoke("result.read", {"result_id": envelope["delivery"]["result_id"], "detail": reference},
                                tier="stdlib", session=envelope["result_session_file"])
        chain.append(exchange)
        reference = _ok(exchange, envelope["command"])["delivery"].get("next_detail")
    return chain


def _continuations(brain: ReleasedCore, envelope: dict, session: str, tier: str) -> list[dict]:
    """The result.read pages that finish one delivered result or detail."""
    exchanges = []
    result_id = envelope["delivery"]["result_id"]
    delivery = envelope["delivery"]
    while delivery.get("has_more"):
        exchange = brain.invoke("result.read", {"result_id": result_id, "continuation": delivery["continuation"]},
                                tier=tier, session=session)
        exchanges.append(exchange)
        delivery = _ok(exchange, envelope["command"])["delivery"]
    return exchanges


def _details(brain: ReleasedCore, envelope: dict, session: str) -> list[dict]:
    """Every linked detail of a result, each with its continuation pages, read once."""
    result_id = envelope["delivery"]["result_id"]
    exchanges: list[dict] = []
    seen: set[str] = set()

    def resolve(value: Any) -> None:
        if isinstance(value, dict):
            reference = value.get("detail_reference")
            if value.get("action") == "result.read" and isinstance(reference, str):
                if reference not in seen:
                    seen.add(reference)
                    exchange = brain.invoke("result.read", {"result_id": result_id, "detail": reference},
                                            tier="portable", session=session)
                    exchanges.append(exchange)
                    page = _ok(exchange, envelope["command"])
                    pages = _continuations(brain, page, session, "portable")
                    exchanges.extend(pages)
                    for frame in (page, *(item["stdout"] for item in pages)):
                        resolve(frame["result"])
                return
            for child in value.values():
                resolve(child)
        elif isinstance(value, list):
            for child in value:
                resolve(child)

    resolve(envelope["result"])
    return exchanges


def _request_schemas(brain: ReleasedCore) -> dict[str, Any]:
    """The closed request schema the release publishes for each catalogue command."""
    from _application.registry import current_application_catalogue

    schemas = {}
    for command in sorted(entry.command_id for entry in current_application_catalogue().entries):
        exchange = brain.invoke("command.describe", {"target_command_id": command}, tier="bootstrap")
        envelope = _ok(exchange, "command.describe")
        _require(envelope["delivery"].get("has_more") is False and "fields" not in envelope["result"],
                 f"{command} description is not one compact page")
        published = envelope["result"]["request_schema_json"]
        if isinstance(published, dict):
            published = "".join(_ok(item, "command.describe")["result"]["content"]
                                for item in _detail_chain(brain, envelope, published["detail_reference"]))
        schemas[command] = json.loads(published)
    return schemas


def _command_flags() -> dict[str, Any]:
    """The arguments the release's own ``command.py`` parser accepts."""
    from _command_interface.script import build_parser

    positionals, options = [], {}
    for action in build_parser()._actions:
        if action.option_strings:
            for option in action.option_strings:
                options[option] = {"takes_value": action.nargs != 0, "required": action.required}
        else:
            positionals.append(action.dest)
    return {"positionals": positionals, "options": options}


def _initialise_flags(brain: ReleasedCore) -> dict[str, Any]:
    """The options the release's private job-initialisation parser declares, read from its source."""
    source = brain.command_script.parent / "_command_interface" / "script.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    function = next((node for node in tree.body
                     if isinstance(node, ast.FunctionDef) and node.name == "initialise_job"), None)
    _require(function is not None, f"{source} declares no initialise_job")
    options = {}
    for node in ast.walk(function):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"):
            continue
        undescribable = f"initialise_job declares an option this recorder cannot describe: {ast.dump(node)}"
        _require(all(isinstance(item, ast.Constant) for item in (*node.args, *(k.value for k in node.keywords))),
                 undescribable)
        keywords = {item.arg: item.value.value for item in node.keywords}
        _require(set(keywords) <= {"action", "required"} and keywords.get("action", "store") in {"store", "store_true"}
                 and all(isinstance(argument.value, str) for argument in node.args), undescribable)
        for argument in node.args:
            options[argument.value] = {"takes_value": keywords.get("action", "store") == "store",
                                       "required": bool(keywords.get("required", False))}
    _require("--initialise-job-owner" in options, "initialise_job declares no --initialise-job-owner option")
    return {"options": options}


def _owner_initialisation(brain: ReleasedCore, workspace: Path, session: Path) -> tuple[dict, str]:
    """The private supervisor handoff ``brain session run`` makes, bound to a workspace and a result session."""
    from _bootstrap.consent_owner import ConsentOwner
    from _bootstrap.owner_attachment import PROCESS_CONTEXT_ENV, OwnerAttachment, ProcessIdentity
    from _bootstrap.process_text import machine_process_options

    owner = ConsentOwner(brain.vault)
    try:
        attachment = OwnerAttachment.for_job(owner)
        try:
            options = machine_process_options(attachment.forwarded_process())
            options["env"][PROCESS_CONTEXT_ENV] = ProcessIdentity(
                "cli-job", owner.identity.context_id).launch_value(initialise_owner=True)
            argv = [str(brain.python("stdlib")), str(brain.command_script),
                    "--initialise-job-owner", "--vault", str(brain.vault),
                    "--result-session-file", str(session), "--workspace", str(workspace)]
            context = json.loads(options["env"][PROCESS_CONTEXT_ENV])
            completed = subprocess.run(argv, **options, capture_output=True, timeout=30, check=False)
        finally:
            attachment.close()
        context_id = owner.identity.context_id
    finally:
        owner.close()
    _require(completed.returncode == 0, f"owner initialisation failed: {completed.stderr[:400]}")
    return {"argv": argv[1:], "process_context": {"variable": PROCESS_CONTEXT_ENV, "value": context},
            "returncode": completed.returncode, "stdout": json.loads(completed.stdout),
            "stderr": completed.stderr}, context_id


def _wire(brain: ReleasedCore, home: Path, workspace: Path) -> tuple[dict[str, Any], str]:
    wire: dict[str, Any] = {}

    listed = brain.invoke("command.list", LIST_REQUEST, tier="bootstrap")
    listing = _ok(listed, "command.list")
    _require(listing["delivery"].get("has_more") is True, "command.list did not page its delivered result")
    wire["wire/command-list.json"] = [listed]

    # Each route is self-contained, so it can be appended to a set on its own.
    relisted = brain.invoke("command.list", LIST_REQUEST, tier="bootstrap")
    relisting = _ok(relisted, "command.list")
    described, read_tier = brain.describe("result.read")
    pages = _continuations(brain, relisting, relisting["result_session_file"], read_tier)
    wire["wire/result-read.json"] = [relisted, described, *pages]

    detailed = brain.invoke("command.describe", {"target_command_id": DESCRIBED_WITH_DETAIL}, tier="bootstrap")
    description = _ok(detailed, "command.describe")
    chain = _detail_chain(brain, description, description["result"]["request_schema_json"]["detail_reference"])
    _require(len(chain) > 1, f"{DESCRIBED_WITH_DETAIL} request schema detail did not page")
    wire["wire/command-describe.json"] = [detailed, *chain]

    described, tier = brain.describe("session.start")
    started = brain.invoke("session.start", {}, tier=tier, session=str(home / "cli-compat-session"))
    _ok(started, "session.start")
    wire["wire/session-start.json"] = [described, started]

    described, tier = brain.describe("session.start", workspace=workspace)
    bound = brain.invoke("session.start", {}, tier=tier, session=str(home / "cli-compat-workspace-session"),
                         workspace=workspace)
    _ok(bound, "session.start")
    wire["wire/workspace-session-start.json"] = [described, bound]

    described, tier = brain.describe("artefact.read")
    failed = brain.invoke("artefact.read", {"reference": MISSING_REFERENCE}, tier=tier)
    _require(failed["returncode"] == 2 and failed["stdout"]["error"]["code"] == "not_found",
             f"artefact.read of a missing note did not return not_found: {failed}")
    wire["wire/application-error.json"] = [described, failed]

    invalid = home / "cli-compat-invalid-session"
    invalid.write_text("not a result session\n", encoding="utf-8")
    invalid.chmod(0o600)
    rejected = brain.invoke("command.list", LIST_REQUEST, tier="bootstrap", session=str(invalid))
    _require(rejected["returncode"] == 2 and rejected["stdout"] == "", f"invalid session was not refused: {rejected}")
    wire["wire/bad-session.json"] = [rejected]

    probed = brain.invoke("command.list", EPOCH_REQUEST, tier="stdlib")
    _ok(probed, "command.list")
    initialised, context_id = _owner_initialisation(brain, workspace, home / "cli-compat-job-session")
    wire["wire/session-run.json"] = {"exchanges": [probed], "owner_initialisation": initialised}

    for index in range(1, SEEDED_FINDINGS + 1):
        (brain.vault / "Ideas" / f"cli-compat-finding-{index}.md").write_text(
            f"A note without frontmatter ({index}).\n", encoding="utf-8")
    checked = brain.invoke("vault.check", {"actionable": True}, tier="portable")
    check = _ok(checked, "vault.check")
    reads = _details(brain, check, check["result_session_file"])
    _require(any("continuation" in item["request"] for item in reads), "vault.check findings did not page")
    wire["wire/vault-check.json"] = [checked, *reads]
    return wire, context_id


def _state(vault: Path, workspace: Path, config: Path) -> dict[str, str]:
    import vault_registry
    from _bootstrap.workspace_binding import manifest_path_for

    sources = {relative: vault / relative.removeprefix("state/vault/") for relative in VERBATIM}
    sources["state/vault/.brain/local/workspaces.json"] = vault / ".brain/local/workspaces.json"
    manifest = manifest_path_for(workspace)
    sources["state/workspace/" + manifest.relative_to(workspace).as_posix()] = manifest
    registry = Path(vault_registry.registry_path())
    sources["state/config/" + registry.relative_to(config).as_posix()] = registry
    return {relative: path.read_bytes().decode("utf-8") for relative, path in sources.items()}


def record(vault: Path, workspace: Path, output: Path, source_ref: str, surfaces: tuple[str, ...] = ()) -> None:
    _require(not output.exists(), f"recording destination already exists: {output}")
    home = Path.home().resolve()
    config = Path(os.environ["XDG_CONFIG_HOME"]).resolve()
    vault, workspace = vault.resolve(), workspace.absolute()
    sys.path.insert(0, str(vault / ".brain-core" / "scripts"))
    brain = ReleasedCore(vault)

    _create_workspace(vault, workspace)
    state = _state(vault, workspace, config)
    contract = {"contract/request-schemas.json": _request_schemas(brain),
                "contract/command-flags.json": _command_flags(),
                "contract/initialise-flags.json": _initialise_flags(brain)}
    wire, context_id = _wire(brain, home, workspace)
    core_version = state["state/vault/.brain-core/VERSION"].strip()
    recording = {**state, **contract, **wire}
    unknown = sorted(set(surfaces) - set(recording))
    _require(not unknown, f"no such recorded surface: {unknown}")
    if surfaces:
        recording = {relative: recording[relative] for relative in surfaces}
    literals = {str(vault): fixture.VAULT, str(workspace): fixture.WORKSPACE, str(home): fixture.HOME,
                context_id: fixture.OWNER_CONTEXT_ID}
    digest = write_set(recording, literals, output, core_version, source_ref)
    print(json.dumps({"core_version": core_version, "output": str(output), "digest": digest}, sort_keys=True))


def write_set(recording: dict[str, Any], literals: dict[str, str], output: Path, core_version: str,
              source_ref: str) -> str:
    """Sanitise and write a recording, then index the written bytes; returns the index digest."""
    sanitised = fixture.sanitise(recording, literals)
    for relative in set(VERBATIM) & set(recording):
        _require(sanitised[relative] == recording[relative], f"sanitising changed Core-owned evidence: {relative}")
    fixture.write_recording(sanitised, output)
    return fixture.write_index(output, core_version, source_ref)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    recording = commands.add_parser("record")
    recording.add_argument("--vault", type=Path, required=True)
    recording.add_argument("--workspace", type=Path, required=True)
    recording.add_argument("--output", type=Path, required=True)
    recording.add_argument("--source-ref", required=True, help="The release commit the Brain was installed from.")
    recording.add_argument("--surface", action="append", default=[],
                           help="Record only this fixture path; repeat for several.")
    registering = commands.add_parser("register-workspace")
    registering.add_argument("--workspace", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "register-workspace":
            register_workspace(arguments.workspace)
        else:
            record(arguments.vault, arguments.workspace, arguments.output, arguments.source_ref,
                   tuple(arguments.surface))
    except RecordingFailure as exc:
        print(f"cli_compat_record: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
