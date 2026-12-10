"""The current CLI honours every recorded released Brain contract from its support floor up.

A set under ``tests/fixtures/cli_compat/<version>/`` records one released
Core's contract: the request schemas and ``command.py`` flags it accepts, sample
responses for each route the CLI reads, and the Brain state the launcher reads.
Every request the CLI sends is validated against the schemas and flags of the
version under test; its readers are driven with the recorded responses, matched
by command and route. Sets are append-only: each file is checked against its
digest in the set's ``index.json``, and each index is pinned by digest, so an
append shows as added index rows and an edit as a changed row. The covered
surface and the rule for a failure (a shim in ``cli/_compat/`` or a deliberate
floor raise, never a fixture edit) are in
``docs/CONTRIBUTING.md#cli-compatibility-fixtures``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "cli"))
sys.path.insert(0, str(REPO_ROOT / "tools" / "brain-lab" / "container"))

import _common._venv as venv  # noqa: E402
from _bootstrap import runtime as bootstrap_runtime  # noqa: E402
from _bootstrap.file_transaction import FilePlan  # noqa: E402
from _bootstrap.workspace_schema import ManifestCompatibility, plan_workspace_migration  # noqa: E402
from _launcher import approval_management, cutover, workspace as launcher_workspace  # noqa: E402
from _launcher.discovery import LAUNCHER_CATALOGUE  # noqa: E402
from _launcher.doctor import DoctorSeverity, run_vault_check  # noqa: E402
from _local_cli import main, session as local_session  # noqa: E402
from _local_cli.parser import LocalCliUsageError, build_discovery_parser, parse_discovery_arguments  # noqa: E402
from _local_cli.runtime import SelectedBrain, command_python, resolve_selected_brain  # noqa: E402
from _version_contract import CLI_FULL_SUPPORT_CORE_VERSION, COMMAND_INTERFACE_CORE_VERSION, CoreSupport  # noqa: E402
import _distribution  # noqa: E402
import cli_compat_fixture as fixture  # noqa: E402
import workspace_registry  # noqa: E402

FIXTURES = REPO_ROOT / "tests" / "fixtures" / "cli_compat"
CHANGELOG = REPO_ROOT / "docs" / "changelog"
CURRENT_CORE_VERSION = (REPO_ROOT / "src" / "brain-core" / "VERSION").read_text(encoding="utf-8").strip()
OWNER_CONTEXT_ID = "context-00000000-0000-4000-8000-000000000000"

# The digest of each recorded set's index.json. Sets are append-only: an append
# adds index rows and moves its pin; an edit to a recorded file changes its row.
# A set is deleted only by a floor raise.
RECORDED = {
    "0.76.0": "sha256:977b43d6af4b69e911a9825ea790fcccb3dc0603dc94dbf2f4a6483679f1fb75",
    "0.76.1": "sha256:8a58234d817843bbf4a2f4a7ff3ee37cab311ff8ddb28f3670122bcd88ff5f57",
    "0.76.2": "sha256:b1aee7356726d1bdc738d1eaac07a52662f98ab26cfc88216a7c114fd88e3e41",
    "0.76.3": "sha256:48c7d49808e9b845f7c903e6b69fd7c4e3a748de7ab486623017158bb344d37c",
    "0.76.4": "sha256:10ec7845533cc1fda9ed8e96feac41b94714cb794ea5989666c6b3e5160d8fe1",
    "0.76.5": "sha256:8314c90f5649bc04c8dc8a18b5e51f1e75afe4f750ac5905dc5295eae3fb46ff",
    "0.76.6": "sha256:7f96c2514a68565baa361ce5155f7af472e5e0cd5f13a41a6360f1ece0a0dab3",
}

# The maintained index of which CLI readers consume each recorded file. The test
# enforces only that every set holds exactly these files, so a new entry needs
# that file recorded and appended for every supported version.
READERS = {
    "contract/command-flags.json": (main._invoke_application, main.ApplicationProcessInvoker, run_vault_check),
    "contract/initialise-flags.json": (main._initialise_selected_job,),
    "contract/request-schemas.json": (main._invoke_application, main.ApplicationProcessInvoker, run_vault_check),
    "wire/command-list.json": (main._run_discovery,),
    "wire/command-describe.json": (main._run_discovery, main._application_detail),
    "wire/result-read.json": (main._application_entry, main.ApplicationProcessInvoker),
    "wire/session-start.json": (main._application_entry, main.ApplicationProcessInvoker),
    "wire/workspace-session-start.json": (resolve_selected_brain, main._application_entry,
                                          main.ApplicationProcessInvoker),
    "wire/application-error.json": (main._application_entry, main.ApplicationProcessInvoker),
    "wire/bad-session.json": (main.reject_invalid_result_session,),
    "wire/session-run.json": (main._run_session, main._initialise_selected_job),
    "wire/vault-check.json": (run_vault_check,),
    "state/vault/.brain-core/VERSION": (SelectedBrain, cutover.preflight),
    "state/vault/.brain-core/approval-contract.json": (approval_management._contracts,),
    "state/vault/.brain-core/brain_mcp/requirements.txt": (command_python, bootstrap_runtime.target_managed_python),
    "state/vault/.brain-core/brain_mcp/requirements-semantic.txt": (command_python,
                                                                    bootstrap_runtime.target_managed_python),
    "state/vault/.brain-core/scripts/_common/_venv.py": (bootstrap_runtime.target_runtime_contract,),
    "state/vault/.brain-core/scripts/_bootstrap/workspace_schema.py": (launcher_workspace._contract,),
    "state/vault/.brain/local/workspaces.json": (launcher_workspace._rows,),
    "state/workspace/.brain/local/workspace.yaml": (launcher_workspace._manifest, plan_workspace_migration,
                                                    resolve_selected_brain),
    "state/config/brain/vaults": (resolve_selected_brain, cutover.preflight),
}


version_tuple = fixture.version_tuple


def _sets() -> list[str]:
    return sorted((path.name for path in FIXTURES.iterdir() if path.is_dir()), key=version_tuple)


def _released() -> set[tuple[int, int, int]]:
    """Versions with a changelog entry.

    The repository contract requires the current version's entry, and entries are never removed.
    """
    names = (re.fullmatch(r"v(\d+\.\d+\.\d+)\.md", path.name) for path in CHANGELOG.iterdir())
    return {version_tuple(match.group(1)) for match in names if match}


def test_recorded_sets_cover_every_released_version_from_the_floor():
    floor, current = version_tuple(CLI_FULL_SUPPORT_CORE_VERSION), version_tuple(CURRENT_CORE_VERSION)
    released, present = _released(), {version_tuple(name) for name in _sets()}
    assert sorted(item for item in present if item < floor) == [], "sets below the support floor must be deleted"
    assert sorted(item for item in present if item > current) == [], "sets above the current Core are refused"
    assert sorted(present - released - {current}) == [], "sets must belong to released versions"
    missing = sorted(item for item in released if floor <= item < current and item not in present)
    assert missing == [], "released versions from the floor lack recorded sets; record each with " + ", ".join(
        "make record-cli-compat CLI_COMPAT_REF=v{}.{}.{}".format(*item) for item in missing)


def test_recorded_set_indexes_are_pinned():
    assert set(_sets()) == set(RECORDED)
    for name in _sets():
        assert fixture.index_digest(FIXTURES / name) == RECORDED[name], (
            f"recorded set {name}'s index changed; sets are append-only, so only an append may move its pin")


def _release_tag(version):
    completed = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/v{version}^{{commit}}"],
                               cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    # ``--verify --quiet`` exits 1 only for a missing ref; any other failure is git's own.
    assert completed.returncode in (0, 1), completed.stderr
    return completed.stdout.strip() if completed.returncode == 0 else None


@pytest.mark.parametrize("name", _sets())
def test_every_recorded_file_matches_its_index_and_has_a_reader(name):
    index = fixture.verified_index(FIXTURES / name)
    assert index["core_version"] == name
    assert set(index["files"]) == set(READERS)
    tagged = _release_tag(name)
    # Shallow clones lack tags, so provenance is checked wherever the release tag exists locally.
    if tagged is not None:
        assert index["source_ref"] == tagged, f"set {name} was not recorded from release tag v{name}"


# The JSON-schema vocabulary Core's request projection emits. ``unsupported_keywords``
# gates every schema before jsonschema validates against it, because jsonschema
# ignores keywords it does not know and accepts any value in an open object.
_ANNOTATIONS = frozenset({"description", "default", "title", "examples"})
_VOCABULARY = frozenset({"type", "enum", "const", "pattern", "anyOf", "properties", "required",
                         "additionalProperties", "propertyNames", "items", "minProperties",
                         "$ref", "$defs"}) | _ANNOTATIONS
_TYPE_NAMES = frozenset({"object", "array", "string", "boolean", "null", "integer", "number"})
_LOCAL_REFERENCE = re.compile(r"#/\$defs/([^/]+)")

# Objects Core declares free-form on purpose, by command and schema path; each needs review.
OPEN_BY_DESIGN = {
    ("access.prepare", "$.properties.preparation.anyOf[0].properties.arguments"):
        "the target command's arguments, checked against that command's own request when prepared",
}


def _unconstrained(schema):
    return schema is True or (isinstance(schema, dict) and set(schema) <= _ANNOTATIONS)


def unsupported_keywords(schema, open_by_design=frozenset(), root=None, path="$"):
    """Every keyword, type, reference or open object outside the gate; validation must not guess.

    An object is closed only by ``additionalProperties: false`` or a constraining
    schema; ``true``, ``{}`` or an annotation-only schema leaves it open, as does
    omitting the keyword. ``open_by_design`` names the paths allowed to stay open.
    """
    root = schema if root is None else root
    if isinstance(schema, bool):
        return []
    found = [f"{path}.{key}" for key in sorted(set(schema) - _VOCABULARY)]
    kinds = schema.get("type", [])
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if (("object" in kinds or "properties" in schema) and _unconstrained(schema.get("additionalProperties", True))
            and path not in open_by_design):
        found.append(f"{path} is an open object")
    found += [f"{path}.type={kind}" for kind in kinds if kind not in _TYPE_NAMES]
    if "$ref" in schema:
        matched = _LOCAL_REFERENCE.fullmatch(schema["$ref"])
        if matched is None or matched.group(1) not in root.get("$defs", {}):
            found.append(f"{path}.$ref={schema['$ref']}")
    for key in ("items", "additionalProperties", "propertyNames"):
        if isinstance(schema.get(key), dict):
            found += unsupported_keywords(schema[key], open_by_design, root, f"{path}.{key}")
    for key in ("properties", "$defs"):
        for name, child in schema.get(key, {}).items():
            found += unsupported_keywords(child, open_by_design, root, f"{path}.{key}.{name}")
    for index, child in enumerate(schema.get("anyOf", [])):
        found += unsupported_keywords(child, open_by_design, root, f"{path}.anyOf[{index}]")
    return found


def schema_gaps(command, schema):
    return unsupported_keywords(schema, {path for owner, path in OPEN_BY_DESIGN if owner == command})


def request_error(command, schema, request):
    """Why ``command``'s ``schema`` rejects ``request``, or ``None``; a schema outside the gate rejects everything."""
    gaps = schema_gaps(command, schema)
    if gaps:
        return f"its schema is outside the validated vocabulary: {gaps}"
    error = best_match(Draft202012Validator(schema).iter_errors(request))
    return None if error is None else f"{error.json_path}: {error.message}"


@pytest.mark.parametrize("name", _sets())
def test_recorded_schemas_use_only_the_validated_vocabulary(name):
    schemas = json.loads((FIXTURES / name / "contract" / "request-schemas.json").read_text(encoding="utf-8"))
    assert {command: found for command, schema in schemas.items() if (found := schema_gaps(command, schema))} == {}
    for schema in schemas.values():
        Draft202012Validator.check_schema(schema)


_CLOSED = {"type": "object", "properties": {"mode": {"enum": ["a", "b"]}, "size": {"type": "integer"}},
           "required": ["size"], "additionalProperties": False}


@pytest.mark.parametrize("schema,value,reason", [
    (_CLOSED, {"size": 1, "extra": True}, "Additional properties are not allowed ('extra'"),
    (_CLOSED, {"size": "1"}, "$.size: '1' is not of type 'integer'"),
    (_CLOSED, {"size": 1, "mode": "c"}, "$.mode: 'c' is not one of"),
    (_CLOSED, {}, "'size' is a required property"),
    ({**_CLOSED, "requird": ["mode"]}, {"size": 1}, "$.requird"),
    ({**_CLOSED, "properties": {"size": {"$ref": "#/$defs/size"}}}, {"size": 1}, "$.properties.size.$ref=#/$defs/size"),
    ({**_CLOSED, "additionalProperties": True}, {"size": 1}, "$ is an open object"),
    ({**_CLOSED, "additionalProperties": {}}, {"size": 1}, "$ is an open object"),
    ({**_CLOSED, "additionalProperties": {"description": "anything"}}, {"size": 1}, "$ is an open object"),
    ({key: value for key, value in _CLOSED.items() if key != "additionalProperties"}, {"size": 1},
     "$ is an open object"),
], ids=["extra-key", "wrong-type", "wrong-enum", "missing-required", "unknown-keyword", "unresolvable-ref",
        "open-true", "open-empty", "open-annotation-only", "open-omitted"])
def test_request_validation_fails_closed(schema, value, reason):
    assert request_error("test.command", _CLOSED, {"size": 1, "mode": "a"}) is None
    found = request_error("test.command", schema, value)
    assert found is not None and reason in found, found


def test_only_reviewed_open_objects_pass_the_gate():
    floor = _sets()[0]
    schemas = json.loads((FIXTURES / floor / "contract" / "request-schemas.json").read_text(encoding="utf-8"))
    for command, path in OPEN_BY_DESIGN:
        assert f"{path} is an open object" in unsupported_keywords(schemas[command])
        assert schema_gaps(command, schemas[command]) == []
        # The allowance is for that command's path only.
        assert f"{path} is an open object" in schema_gaps("other.command", schemas[command])


@dataclass
class RecordedSet:
    root: Path
    home: Path
    vault: Path
    workspace: Path
    version: str

    @property
    def replacements(self):
        return {fixture.HOME: str(self.home), fixture.VAULT: str(self.vault),
                fixture.WORKSPACE: str(self.workspace), fixture.OWNER_CONTEXT_ID: OWNER_CONTEXT_ID}

    def read(self, relative):
        value = json.loads((self.root / relative).read_text(encoding="utf-8"))
        return fixture.substitute(value, self.replacements)

    def exchanges(self, route):
        """A route's recorded exchanges; a route with an owner initialisation records them beside it."""
        value = self.read(f"wire/{route}")
        return value["exchanges"] if isinstance(value, dict) else value

    def owner_initialisation(self, route):
        value = self.read(f"wire/{route}")
        return value["owner_initialisation"] if isinstance(value, dict) else None

    def envelope(self, route, index=0):
        return self.exchanges(route)[index]["stdout"]

    @property
    def selected(self):
        return SelectedBrain(self.vault, None, "explicit_vault")


class RecordedBrain:
    """The released Brain behind its process boundary, for one recorded route.

    Each request the CLI sends must use flags and a request the release accepts.
    Responses match by command within the route; a ``result.read`` matches by the
    navigation identity that came from recorded responses.
    """

    def __init__(self, recorded: RecordedSet, route: str):
        self.version = recorded.version
        self.route = route
        self.schemas = recorded.read("contract/request-schemas.json")
        self.flags = recorded.read("contract/command-flags.json")
        self.initialise_flags = recorded.read("contract/initialise-flags.json")
        self.script = str(recorded.vault / ".brain-core" / "scripts" / "command.py")
        self.initialisation = recorded.owner_initialisation(route)
        self.responses = {}
        for exchange in recorded.exchanges(route):
            key = self._key(exchange["command"], exchange["request"])
            assert key not in self.responses, f"route {route} records {key} twice"
            self.responses[key] = exchange
        self.asked = set()
        self.argv = []

    @staticmethod
    def _key(command, request):
        if command != "result.read":
            return (command,)
        return (command, request["result_id"], json.dumps(request.get("continuation")), request.get("detail"))

    def _fail(self, message):
        pytest.fail(f"Core {self.version}: {message}", pytrace=False)

    def _parse(self, arguments, flags, parser):
        """Positionals and options of one argv, checked against a recorded parser's declarations."""
        positionals, options, tokens = [], {}, iter(arguments)
        for token in tokens:
            if not token.startswith("-"):
                positionals.append(token)
                continue
            spec = flags["options"].get(token)
            if spec is None:
                self._fail(f"{parser} does not accept {token}")
            options[token] = next(tokens) if spec["takes_value"] else True
        if len(positionals) != len(flags.get("positionals", ())):
            self._fail(f"{parser} takes {flags.get('positionals', [])}, not {positionals}")
        missing = [flag for flag, spec in flags["options"].items() if spec["required"] and flag not in options]
        if missing:
            self._fail(f"{parser} requires {missing}")
        return positionals, options

    def _accepted(self, arguments):
        """The command and request of one ``command.py`` argv, validated against the release."""
        positionals, options = self._parse(arguments, self.flags, "command.py")
        command = ".".join(positionals)
        if command not in self.schemas:
            self._fail(f"has no command {command}")
        request = json.loads(options.get("--request-json", "{}"))
        found = request_error(command, self.schemas[command], request)
        if found:
            self._fail(f"{command} rejects the request: {found}")
        return command, request

    def run(self, argv, *, env=None, **_options):
        argv = [str(item) for item in argv]
        self.argv.append(argv)
        if argv[1] != self.script:
            self._fail(f"the CLI invoked {argv[1]}, not the selected Brain's {self.script}")
        if "--initialise-job-owner" in argv:
            record = self.initialisation
            if record is None:
                self._fail(f"route {self.route} recorded no owner initialisation")
            self._parse(argv[2:], self.initialise_flags, "job initialisation")
            context = record["process_context"]
            if json.loads((env or {}).get(context["variable"], "null")) != context["value"]:
                self._fail("owner initialisation process context differs from the recorded handoff")
        else:
            command, request = self._accepted(argv[2:])
            key = self._key(command, request)
            if key not in self.responses:
                self._fail(f"route {self.route} recorded no response for {key}")
            self.asked.add(key)
            record = self.responses[key]
        stdout = "" if record["stdout"] == "" else json.dumps(record["stdout"], ensure_ascii=False)
        return subprocess.CompletedProcess(argv, record["returncode"], stdout, record["stderr"])

    def managed_command(self, argv, *, role, env=None):
        del role
        return SimpleNamespace(run=lambda **options: self.run(argv, env=env, **options))

    def all_asked(self):
        return self.asked == set(self.responses)


def _recorded_set(name, home):
    return RecordedSet(FIXTURES / name, home, home / "vault", home / "workspace", name)


@pytest.mark.parametrize("arguments,reason", [
    (["command", "list", "--json", "--request-json", '{"nope": 1}'],
     "command.list rejects the request: $: Additional properties are not allowed ('nope' was unexpected)"),
    (["command", "list", "--json", "--request-json", '{"authority": "nobody"}'],
     "command.list rejects the request: $.authority: 'nobody' is not one of"),
    (["command", "list", "--json", "--request-json", '{"page_size": "25"}'],
     "command.list rejects the request: $.page_size: '25' is not of type 'integer'"),
    (["command", "describe", "--json"], "command.describe rejects the request: $: 'target_command_id' is a required"),
    (["command", "list", "--json", "--nope"], "command.py does not accept --nope"),
    (["command", "--json"], "command.py takes ['noun', 'verb'], not ['command']"),
    (["command", "list", "extra", "--json"], "command.py takes ['noun', 'verb'], not ['command', 'list', 'extra']"),
    (["nope", "verb", "--json"], "has no command nope.verb"),
], ids=["extra-key", "wrong-enum", "wrong-type", "missing-required-field", "unknown-flag", "too-few-positionals",
        "too-many-positionals", "unknown-command"])
def test_recorded_contract_refuses_what_the_release_refuses(tmp_path, arguments, reason):
    floor = _sets()[0]
    brain = RecordedBrain(_recorded_set(floor, tmp_path), "command-list.json")
    with pytest.raises(pytest.fail.Exception, match=re.escape(f"Core {floor}: {reason}")):
        brain._accepted(arguments)


def test_recorded_initialisation_parser_requires_its_required_flags(tmp_path):
    floor = _sets()[0]
    brain = RecordedBrain(_recorded_set(floor, tmp_path), "session-run.json")
    expected = f"Core {floor}: job initialisation requires ['--vault']"
    with pytest.raises(pytest.fail.Exception, match=re.escape(expected)):
        brain._parse(["--initialise-job-owner"], brain.initialise_flags, "job initialisation")


@pytest.fixture(params=_sets())
def recorded(request, tmp_path, monkeypatch):
    home = tmp_path.resolve()
    recorded = _recorded_set(request.param, home)
    layout = {"state/vault/": recorded.vault, "state/workspace/": recorded.workspace,
              "state/config/": home / ".config"}
    for relative, path in fixture.set_files(recorded.root).items():
        if not relative.startswith("state/"):
            continue
        prefix = next(item for item in layout if relative.startswith(item))
        destination = layout[prefix] / relative[len(prefix):]
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(fixture.encode(
            fixture.substitute(path.read_bytes().decode("utf-8"), recorded.replacements)))
    # The process boundary is faked; readers only require the entry point to exist.
    (recorded.vault / ".brain-core" / "scripts" / "command.py").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in ("BRAIN_VAULT_ROOT", "BRAIN_WORKSPACE_DIR"):
        monkeypatch.delenv(name, raising=False)
    return recorded


def _common(**overrides):
    values = dict(vault=None, brain_id=None, workspace=None, operator_key=None, operation=None,
                  result_session_file=None, request_json=None, dry_run=False, json_mode=True,
                  owner_attachment=None)
    values.update(overrides)
    return SimpleNamespace(**values)


def _discovery(recorded, argv, capsys, common=None):
    code = main._run_discovery(argv, common=common or _common(), selected=recorded.selected,
                               cli_binary=Path(sys.executable), distribution_root=REPO_ROOT)
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    return json.loads(out)


def _invoker(selected, entry, common, brain):
    invoker = main._application_invoker(selected, entry, common)
    # Without a session file the invoker keeps its class-bound default runner.
    return invoker if common.result_session_file is not None else replace(invoker, runner=brain.run)


def test_command_list_reads_the_released_first_page(recorded, monkeypatch, capsys):
    brain = RecordedBrain(recorded, "command-list.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    released = recorded.envelope("command-list.json")
    payload = _discovery(recorded, ["command", "list", "--owner", "application"], capsys)
    assert [entry["command_id"] for entry in payload["entries"]] == [
        entry["command_id"] for entry in released["result"]["entries"]]
    assert {entry["owner"] for entry in payload["entries"]} == {"application"}
    assert payload["catalogues"]["application"]["fingerprint"] == released["result"]["catalogue_fingerprint"]
    assert payload["delivery"]["result_id"] == released["delivery"]["result_id"]
    assert brain.all_asked()


def test_result_read_pages_through_a_released_listing(recorded, monkeypatch, capsys):
    brain = RecordedBrain(recorded, "result-read.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    monkeypatch.setattr(venv, "run_managed", brain.run)
    listing = _discovery(recorded, ["command", "list", "--owner", "application"], capsys)
    common = _common(result_session_file=listing["result_session_file"])
    entry = main._application_entry(recorded.selected, "result.read", common)
    invoker = _invoker(recorded.selected, entry, common, brain)
    entries, delivery = list(listing["entries"]), listing["delivery"]
    while delivery["has_more"]:
        projection = invoker.invoke(entry, {"result_id": delivery["result_id"],
                                            "continuation": delivery["continuation"]})
        assert (projection.is_error, projection.exit_code) == (False, 0)
        assert projection.structured_content["command"] == "command.list"
        entries.extend(projection.structured_content["result"]["entries"])
        delivery = projection.structured_content["delivery"]
    assert len(entries) == listing["delivery"]["total_items"]
    assert brain.all_asked()


def test_command_describe_and_its_detail_read_released_descriptions(recorded, monkeypatch, capsys):
    brain = RecordedBrain(recorded, "command-describe.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    released = recorded.envelope("command-describe.json")
    target = released["result"]["command_id"]
    payload = _discovery(recorded, ["command", "describe", target, "--owner", "application"], capsys)
    assert (payload["owner"], payload["command_id"]) == ("application", target)
    assert payload["payload"]["dependency_tier"] == released["result"]["dependency_tier"]
    detail = released["result"]["request_schema_json"]["detail_reference"]
    schema = main._application_detail(recorded.selected, released, detail, _common())
    assert json.loads(schema) == recorded.read("contract/request-schemas.json")[target]
    assert brain.all_asked()


@pytest.mark.parametrize("route,exit_code", [("session-start.json", 0), ("application-error.json", 2)])
def test_application_invocation_reads_released_ok_and_error_envelopes(recorded, monkeypatch, route, exit_code):
    brain = RecordedBrain(recorded, route)
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    monkeypatch.setattr(venv, "run_managed", brain.run)
    released = recorded.exchanges(route)[-1]
    # session.start issues the private result-session file the caller names.
    common = _common(result_session_file=released["stdout"].get("result_session_file") if exit_code == 0 else None)
    entry = main._application_entry(recorded.selected, released["command"], common)
    projection = _invoker(recorded.selected, entry, common, brain).invoke(entry, released["request"])
    assert projection.exit_code == exit_code
    assert projection.is_error is (exit_code != 0)
    if exit_code == 0:
        assert projection.structured_content["result"]["brain_core_version"] == recorded.version
    else:
        assert projection.structured_content["error"]["code"] == "not_found"
        assert projection.concise_text.startswith(f"{released['command']}: not_found")
    assert brain.all_asked()


def test_invocation_options_are_flags_the_released_command_py_accepts(recorded, monkeypatch):
    brain = RecordedBrain(recorded, "application-error.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    released = recorded.exchanges("application-error.json")[-1]
    common = _common(operator_key="operator-key", dry_run=True, operation="operation-1")
    entry = main._application_entry(recorded.selected, released["command"], common)
    invoker = replace(main._application_invoker(recorded.selected, entry, common), runner=brain.run)
    assert invoker.invoke(entry, released["request"]).exit_code == 2
    invoked = brain.argv[-1]
    assert {"--operator-key", "--dry-run", "--operation"} <= set(invoked)
    assert brain.all_asked()


def test_workspace_bound_selection_reaches_the_released_brain(recorded, monkeypatch):
    brain = RecordedBrain(recorded, "workspace-session-start.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    monkeypatch.setattr(venv, "run_managed", brain.run)
    selected = resolve_selected_brain(vault=None, brain_id=None, workspace=None, start_dir=recorded.workspace)
    released = recorded.exchanges("workspace-session-start.json")[-1]
    common = _common(result_session_file=released["stdout"]["result_session_file"])
    entry = main._application_entry(selected, "session.start", common)
    projection = _invoker(selected, entry, common, brain).invoke(entry, released["request"])
    assert (projection.is_error, projection.exit_code) == (False, 0)
    assert all(argv[argv.index("--workspace") + 1] == str(recorded.workspace) for argv in brain.argv)
    assert brain.all_asked()


def test_invalid_result_session_refusal_stays_cli_usage(recorded, monkeypatch):
    brain = RecordedBrain(recorded, "bad-session.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)
    with pytest.raises(LocalCliUsageError, match="Invalid result session"):
        main._run_discovery(["command", "list", "--owner", "application"],
                            common=_common(result_session_file=str(recorded.home / "invalid-session")),
                            selected=recorded.selected, cli_binary=Path(sys.executable), distribution_root=REPO_ROOT)
    assert brain.all_asked()


@pytest.mark.parametrize("bound", [False, True])
def test_session_run_checks_the_epoch_and_initialises_the_job_owner(recorded, monkeypatch, bound):
    brain = RecordedBrain(recorded, "session-run.json")
    monkeypatch.setattr(main, "managed_command", brain.managed_command)

    class Attachment:
        @classmethod
        def for_job(cls, owner):
            return cls()

        def forwarded_process(self):
            return {"env": {}}

        def close(self):
            pass

    started = []

    def run_owned_job(selected, argv, *, initialise_owner):
        initialise_owner(SimpleNamespace(identity=SimpleNamespace(context_id=OWNER_CONTEXT_ID)))
        started.append((selected.vault_root, argv))
        return 0

    monkeypatch.setattr(main, "OwnerAttachment", Attachment)
    monkeypatch.setattr(local_session, "run_owned_job", run_owned_job)
    common = _common(vault=str(recorded.vault), json_mode=False, operator_key="operator-key",
                     result_session_file=str(recorded.home / "job-session"),
                     workspace=str(recorded.workspace) if bound else None)
    code = main._run_session(["session", "run", "--", "program"], common)
    assert code == 0
    assert started == [(recorded.vault, ["program"])]
    initialised = next(argv for argv in brain.argv if "--initialise-job-owner" in argv)
    assert ("--workspace" in initialised) is bound
    assert brain.all_asked()


# Every request Doctor can send: each actionable mode, with and without each severity filter.
@pytest.mark.parametrize("actionable", [True, False])
@pytest.mark.parametrize("severity", [None, *(item.value for item in DoctorSeverity)])
def test_doctor_reads_a_released_paged_vault_check(recorded, monkeypatch, actionable, severity):
    brain = RecordedBrain(recorded, "vault-check.json")
    monkeypatch.setattr(venv, "run_managed", brain.run)
    released = recorded.envelope("vault-check.json")["result"]
    check = run_vault_check(recorded.vault, actionable=actionable, severity=severity)
    assert check["summary"] == {key: released[key] for key in ("errors", "warnings", "info")}
    assert len(check["findings"]) == released["errors"] + released["warnings"] + released["info"]
    assert json.loads(brain.argv[0][brain.argv[0].index("--request-json") + 1]) == (
        {"actionable": actionable} if severity is None else {"actionable": actionable, "severity": severity})
    assert brain.all_asked()


def _list_options():
    """Every option the CLI's own ``command list`` grammar declares."""
    def subcommands(parser):
        return next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices

    listing = subcommands(subcommands(build_discovery_parser())["command"])["list"]
    return {option for action in listing._actions for option in action.option_strings}


# Values for every application filter, from the vocabulary the CLI's own launcher discovery accepts.
_LIST_FILTERS = {
    "--availability": ("available", "unavailable"),
    "--authority": tuple(sorted({entry.authority for entry in LAUNCHER_CATALOGUE.entries})),
    "--dependency-tier": tuple(sorted({entry.dependency_tier for entry in LAUNCHER_CATALOGUE.entries})),
    "--locality": tuple(sorted({entry.locality for entry in LAUNCHER_CATALOGUE.entries})),
    "--effect-class": tuple(sorted({entry.effect_class for entry in LAUNCHER_CATALOGUE.entries})),
    "--retry-class": tuple(sorted({entry.retry_class for entry in LAUNCHER_CATALOGUE.entries})),
    "--projection": tuple(sorted({item.projection for entry in LAUNCHER_CATALOGUE.entries
                                  for item in entry.projections})),
}
# Options that never reach the application request: help, output mode and the launcher's own cursor.
_LIST_OPTIONS_OUTSIDE_THE_REQUEST = {"-h", "--help", "--json", "--launcher-cursor"}


def _cli_list_argvs(cursor):
    """``command list`` argv covering every application option, each filter value and both bounds."""
    full = ["command", "list", "--owner", "application", "--query", "note", "--domain", "artefact",
            *(item for flag, values in _LIST_FILTERS.items() for item in (flag, values[0])),
            "--refresh", "--page-size", "500", "--view", "detailed", "--application-cursor", json.dumps(cursor)]
    assert {item for item in full if item.startswith("--")} == _list_options() - _LIST_OPTIONS_OUTSIDE_THE_REQUEST
    variants = [full, ["command", "list", "--owner", "application", "--page-size", "1", "--view", "brief"]]
    for flag, values in _LIST_FILTERS.items():
        for value in values[1:]:
            variant = list(full)
            variant[variant.index(flag) + 1] = value
            variants.append(variant)
    return variants


@pytest.mark.parametrize("name", _sets())
def test_every_command_list_request_the_cli_builds_is_accepted(name, tmp_path):
    recorded = _recorded_set(name, tmp_path)
    schema = recorded.read("contract/request-schemas.json")["command.list"]
    # The cursor the CLI passes back is the one the release handed out.
    cursor = recorded.envelope("command-list.json")["result"]["next_cursor"]
    for argv in _cli_list_argvs(cursor):
        request = parse_discovery_arguments(argv).application_payload()
        assert request_error("command.list", schema, request) is None, (
            f"Core {name}: command.list rejects {request}: {request_error('command.list', schema, request)}")


def _workspace_migration(recorded):
    plan = FilePlan()
    source, current, _legacy, data = launcher_workspace._manifest(plan, recorded.workspace)
    assert source == current
    return plan_workspace_migration(data)


def test_selection_and_registry_reads_resolve_the_released_binding(recorded):
    brain_id = _workspace_migration(recorded).classification.brain
    bound = resolve_selected_brain(vault=None, brain_id=None, workspace=None, start_dir=recorded.workspace)
    assert (bound.vault_root, bound.workspace) == (recorded.vault, recorded.workspace)
    assert bound.support is CoreSupport.FULL
    by_id = resolve_selected_brain(vault=None, brain_id=brain_id, workspace=None, start_dir=recorded.home)
    assert by_id.vault_root == recorded.vault


def test_cutover_preflight_classifies_the_released_brain(recorded):
    brain_id = _workspace_migration(recorded).classification.brain
    contract = _distribution.source_interface_contract(REPO_ROOT)
    preflight = cutover.preflight(
        scope=cutover.PreflightScope.REGISTRY, selected_vault=recorded.vault,
        source_brain_core_version=contract.brain_core_version, old_cli_version=cutover.UNKNOWN_CLI,
        new_cli_version=contract.cli_version, interface_epoch=contract.interface_epoch,
        proxy_protocol=contract.proxy_protocol, acknowledge_global_cli_cutover=False, excluded_stale_brain_ids=(),
        previous_full_support_core_version=COMMAND_INTERFACE_CORE_VERSION,
        full_support_core_version=contract.full_support_core_version)
    assert preflight.selected_brain_ids == (brain_id,)
    assert [(item.brain_id, item.brain_core_version, item.requires_recovery_cli)
            for item in preflight.classified_brains] == [(brain_id, recorded.version, False)]


def test_workspace_manifest_registry_and_schema_contract_read_as_current(recorded):
    migration = _workspace_migration(recorded)
    assert migration.classification.compatibility is ManifestCompatibility.CURRENT
    assert migration.classification.linked and not migration.changed
    plan = FilePlan()
    rows = launcher_workspace._rows(plan, recorded.vault)
    assert rows[workspace_registry.canonical_path(recorded.workspace)]["slug"] == migration.classification.slug
    launcher_workspace._contract(plan, recorded.vault)


def test_approval_contract_reads_as_a_snapshot(recorded):
    facts, fingerprints = approval_management._contracts(FilePlan(), (recorded.vault,))
    assert len(facts) == 1 and facts[0]
    released = json.loads((recorded.vault / ".brain-core" / "approval-contract.json").read_text(encoding="utf-8"))
    assert fingerprints == [{"brain": str(recorded.vault), "fingerprint": released["fingerprint"]}]


def test_managed_python_resolves_through_the_released_runtime_contract(recorded, monkeypatch):
    launcher = Path(sys.executable)
    # Setup only: place a runtime where the released contract keeps it.
    planted = bootstrap_runtime.target_runtime_contract(recorded.vault).resolve_vault_venv_python(
        recorded.vault, launcher=launcher)
    planted.parent.mkdir(parents=True)
    planted.touch()
    probes = []

    def probe(argv, **_options):
        probes.append([str(item) for item in argv])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(bootstrap_runtime._venv_module, "run_managed", probe)
    assert command_python(recorded.selected, "managed") == planted
    assert bootstrap_runtime.target_managed_python(recorded.vault, launcher=launcher) == planted
    assert probes == [[str(planted), "-I", "-c", "import mcp"]]


def test_runtime_repair_plans_through_the_released_runtime_contract(recorded, monkeypatch):
    contract = bootstrap_runtime.target_runtime_contract(recorded.vault)

    def no_process(*_args, **_kwargs):
        raise AssertionError("a dry-run plan must not start a process")

    monkeypatch.setattr(contract, "subprocess", SimpleNamespace(
        **{name: getattr(subprocess, name) for name in ("SubprocessError", "TimeoutExpired", "CalledProcessError",
                                                         "CompletedProcess", "PIPE", "DEVNULL", "STDOUT")},
        run=no_process, Popen=no_process, check_output=no_process, check_call=no_process, call=no_process))
    summary = bootstrap_runtime.bootstrap_managed_runtime(
        recorded.vault, required_modules=bootstrap_runtime.required_modules_for_scope("runtime"),
        dependency_owner="runtime repair", launcher_python=sys.executable, dry_run=True,
        full_conformance=True, runtime_contract=contract)
    assert (summary["status"], summary["effect_outcome"]) == ("planned", "none"), summary
    assert summary["runtime_dir"] == str(contract.resolve_vault_venv_dir(recorded.vault, launcher=Path(sys.executable)))
