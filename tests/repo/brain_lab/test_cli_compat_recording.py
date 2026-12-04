"""The CLI compatibility recording tools without Docker: the set format, the host workflow and the recorder's reads.

The recorded sets themselves are checked by tests/application/test_cli_compat_fixtures.py.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

# The host workflow puts container/ on the path, so these are the module objects it uses.
import cli_compat_workflow as workflow
import cli_compat_fixture as fixture
import cli_compat_record as recorder

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_ROOT = REPO_ROOT / "tools" / "brain-lab"
SCENARIO = TOOL_ROOT / "scenarios" / "cli-compat-record.json"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "cli_compat"
SCRIPTS = REPO_ROOT / "src" / "brain-core" / "scripts"
COMMIT = "ca3f4294af116e8f1846b7fba40c69cd6035e7a7"
OTHER = "b685e5311ea86f8d455d4627cd6fc8b867d1486c"


def _envelope(result_id, **result):
    return {"command": "vault.check", "result": result, "delivery": {"result_id": result_id}}


def test_sanitise_numbers_result_ids_per_file_and_replaces_literals():
    recording = {
        "wire/b.json": [{"request": {"result_id": "first"}, "stdout": _envelope("second", path="/home/brain/vault/x")}],
        "wire/a.json": [{"stdout": _envelope("first", note="2026-12-04T03:20:56+00:00")}],
        "state/vaults": "vault\tlocal\t/home/brain/vault\n",
    }
    sanitised = fixture.sanitise(recording, {"/home/brain/vault": fixture.VAULT, "/home/brain": fixture.HOME})
    assert sanitised["wire/a.json"][0]["stdout"]["delivery"]["result_id"] == "<result-id-1>"
    # Numbering is per file, so a file appended to a set later cannot collide with an earlier one.
    assert sanitised["wire/b.json"][0]["request"]["result_id"] == "<result-id-1>"
    assert sanitised["wire/b.json"][0]["stdout"]["delivery"]["result_id"] == "<result-id-2>"
    assert sanitised["wire/b.json"][0]["stdout"]["result"]["path"] == "<vault>/x"
    assert sanitised["state/vaults"] == "vault\tlocal\t<vault>\n"
    # Timestamps are not machine-specific and stay as recorded.
    assert sanitised["wire/a.json"][0]["stdout"]["result"]["note"] == "2026-12-04T03:20:56+00:00"
    assert recording["wire/b.json"][0]["request"]["result_id"] == "first"


def test_sanitise_refuses_to_change_ranged_content():
    page = {"content": "root is /home/brain/vault", "content_range": {"start": 0, "end": 25, "total": 25}}
    with pytest.raises(fixture.RangedContentChanged, match="wire/a.json"):
        fixture.sanitise({"wire/a.json": [{"stdout": {"result": page}}]}, {"/home/brain/vault": fixture.VAULT})
    unranged = {"wire/a.json": [{"stdout": {"result": {"content": "/home/brain/vault"}}}]}
    assert fixture.sanitise(unranged, {"/home/brain/vault": fixture.VAULT})["wire/a.json"][0]["stdout"] == {
        "result": {"content": fixture.VAULT}}


def _recording(root, files, *, version="0.76.3", source=COMMIT):
    root.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_recording(files, root)
    fixture.write_index(root, version, source)
    return root


# The set format: the index maps every recorded file to its digest.

def test_write_index_lists_every_recorded_file_by_digest_and_not_itself(tmp_path):
    root = _recording(tmp_path / "set", {"wire/a.json": {"ok": True}, "state/text": "plain\n"})
    index = fixture.verified_index(root)
    assert index == {"schema": fixture.SCHEMA, "core_version": "0.76.3", "source_ref": COMMIT, "files": {
        "state/text": fixture.file_digest(root / "state" / "text"),
        "wire/a.json": fixture.file_digest(root / "wire" / "a.json")}}
    assert fixture.index_digest(root) == fixture.file_digest(root / fixture.INDEX)


@pytest.mark.parametrize("name", sorted(path.name for path in FIXTURES.iterdir() if path.is_dir()))
def test_recorded_indexes_are_the_format_modules_own(tmp_path, name):
    copy = shutil.copytree(FIXTURES / name, tmp_path / name)
    index = fixture.read_index(copy)
    (copy / fixture.INDEX).unlink()
    fixture.write_index(copy, index["core_version"], index["source_ref"])
    assert (copy / fixture.INDEX).read_bytes() == (FIXTURES / name / fixture.INDEX).read_bytes()


def test_verified_index_refuses_an_edited_unindexed_or_missing_file(tmp_path):
    root = _recording(tmp_path / "set", {"wire/a.json": {"ok": True}, "wire/b.json": {"ok": True}})
    (root / "wire" / "a.json").write_bytes(fixture.encode({"ok": False}))
    with pytest.raises(ValueError, match=r"\['wire/a.json'\] no longer match"):
        fixture.verified_index(root)
    fixture.write_index(root, "0.76.3", COMMIT)
    (root / "wire" / "c.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="but its index lists"):
        fixture.verified_index(root)
    (root / "wire" / "c.json").unlink()
    (root / "wire" / "b.json").unlink()
    with pytest.raises(ValueError, match="but its index lists"):
        fixture.verified_index(root)


def test_set_files_refuse_a_symlink(tmp_path):
    root = _recording(tmp_path / "set", {"wire/a.json": {"ok": True}})
    (root / "wire" / "link.json").symlink_to(root / "wire" / "a.json")
    with pytest.raises(ValueError, match="symlinks"):
        fixture.set_files(root)


@pytest.mark.parametrize("key", ["schema", "core_version", "source_ref", "files"])
def test_read_index_names_a_missing_key(tmp_path, key):
    root = _recording(tmp_path / "set", {"wire/a.json": {"ok": True}})
    index = json.loads((root / fixture.INDEX).read_text(encoding="utf-8"))
    del index[key]
    (root / fixture.INDEX).write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match=f"{fixture.INDEX} lacks {key}"):
        fixture.read_index(root)


@pytest.mark.parametrize("field,value,reason", [
    ("source_ref", "v0.76.3", "full SHA"),
    ("core_version", "0.76", "exact version"),
    ("files", ["wire/a.json"], "sha256 digest"),
    ("files", {"wire/a.json": "abc"}, "sha256 digest"),
])
def test_read_index_refuses_a_malformed_index(tmp_path, field, value, reason):
    root = _recording(tmp_path / "set", {"wire/a.json": {"ok": True}})
    index = json.loads((root / fixture.INDEX).read_text(encoding="utf-8"))
    (root / fixture.INDEX).write_text(json.dumps({**index, field: value}), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        fixture.read_index(root)


# Adoption and append: one append-only rule.

def test_adopt_moves_a_recording_by_version_and_prints_its_index_digest(tmp_path, capsys):
    recording = _recording(tmp_path / "recording", {"wire/a.json": {"ok": True}})
    digest = fixture.index_digest(recording)
    assert workflow.main(["adopt", str(recording), str(tmp_path / "sets")]) == 0
    assert capsys.readouterr().out == f"{tmp_path / 'sets' / '0.76.3'}\t{digest}\n"
    fixture.verified_index(tmp_path / "sets" / "0.76.3")
    assert not recording.exists()


def test_adopt_refuses_an_existing_set(tmp_path, capsys):
    existing = _recording(tmp_path / "sets" / "0.76.3", {"wire/a.json": {"ok": True}})
    before = fixture.index_digest(existing)
    recording = _recording(tmp_path / "recording", {"wire/a.json": {"ok": False}})
    assert workflow.main(["adopt", str(recording), str(tmp_path / "sets")]) == 1
    assert "append-only" in capsys.readouterr().err
    assert fixture.index_digest(existing) == before and recording.exists()


def test_append_adds_new_files_as_index_rows(tmp_path, capsys):
    existing = _recording(tmp_path / "sets" / "0.76.3", {"wire/a.json": {"ok": True}})
    recorded = fixture.read_index(existing)["files"]
    recording = _recording(tmp_path / "recording", {"wire/b.json": {"new": True}})
    assert workflow.main(["append", str(recording), str(tmp_path / "sets")]) == 0
    assert capsys.readouterr().out == f"{existing}\t{fixture.index_digest(existing)}\n"
    files = fixture.verified_index(existing)["files"]
    assert files == {**recorded, "wire/b.json": fixture.file_digest(existing / "wire" / "b.json")}
    assert json.loads((existing / "wire" / "b.json").read_text()) == {"new": True}


@pytest.mark.parametrize("held", [{"ok": True}, {"ok": False}], ids=["same-bytes", "different-bytes"])
def test_append_refuses_any_file_the_set_already_holds(tmp_path, held):
    existing = _recording(tmp_path / "sets" / "0.76.3", {"wire/a.json": {"ok": True}})
    before = fixture.index_digest(existing)
    recording = _recording(tmp_path / "recording", {"wire/a.json": held, "wire/b.json": {"new": True}})
    with pytest.raises(FileExistsError, match=r"already holds \['wire/a.json'\]"):
        workflow.append_files(recording, tmp_path / "sets")
    assert fixture.index_digest(existing) == before
    assert set(fixture.set_files(existing)) == {"wire/a.json"}


def test_append_refuses_a_recording_from_another_commit(tmp_path):
    existing = _recording(tmp_path / "sets" / "0.76.3", {"wire/a.json": {"ok": True}})
    before = fixture.index_digest(existing)
    recording = _recording(tmp_path / "recording", {"wire/b.json": {"new": True}}, source=OTHER)
    with pytest.raises(ValueError, match=f"is 0.76.3 from {COMMIT}, not 0.76.3 from {OTHER}"):
        workflow.append_files(recording, tmp_path / "sets")
    assert fixture.index_digest(existing) == before


def test_append_refuses_an_edited_set(tmp_path):
    existing = _recording(tmp_path / "sets" / "0.76.3", {"wire/a.json": {"ok": True}})
    (existing / "wire" / "a.json").write_bytes(fixture.encode({"ok": False}))
    recording = _recording(tmp_path / "recording", {"wire/b.json": {"new": True}})
    with pytest.raises(ValueError, match="no longer match"):
        workflow.append_files(recording, tmp_path / "sets")
    assert not (existing / "wire" / "b.json").exists()


def test_append_refuses_a_missing_set(tmp_path):
    recording = _recording(tmp_path / "recording", {"wire/b.json": {"new": True}})
    with pytest.raises(OSError):
        workflow.append_files(recording, tmp_path / "sets")


# The scenario request.

def test_scenario_records_one_parameterised_release_and_copies_out_to_staging(tmp_path):
    template = json.loads(SCENARIO.read_text(encoding="utf-8"))
    request = workflow.scenario_request(template, COMMIT, tmp_path / "recording", ("wire/new.json",))
    operations = [step["operation"] for step in request["steps"]]
    assert operations == ["base.build", "source.capture", "seed.template", "baseline.prepare", "run.start",
                          "run.exec", "run.copy-out", "run.discard"]
    assert request["steps"][1]["request"] == {"kind": "git", "repository": ".", "ref": COMMIT,
                                              "platform": "linux/arm64"}
    argv = request["steps"][5]["request"]["argv"]
    assert argv[1] == "/usr/local/lib/brain-lab/cli_compat_record.py"
    assert argv[argv.index("--source-ref") + 1] == COMMIT
    assert argv[-2:] == ["--surface", "wire/new.json"]
    assert request["steps"][6]["request"]["destination"] == str(tmp_path / "recording")
    assert workflow.RELEASE_COMMIT not in json.dumps(request)
    assert workflow.RECORDING_DESTINATION not in json.dumps(request)
    assert template["steps"][1]["request"]["ref"] == workflow.RELEASE_COMMIT
    # Run unprepared, the placeholder destination fails closed instead of writing into the worktree.
    assert (Path(workflow.RECORDING_DESTINATION).is_absolute()
            and not Path(workflow.RECORDING_DESTINATION).parent.exists())


def test_scenario_request_refuses_an_unresolved_ref(tmp_path):
    with pytest.raises(ValueError, match="full SHA"):
        workflow.scenario_request(json.loads(SCENARIO.read_text(encoding="utf-8")), "v0.76.3", tmp_path / "recording")


def _moved(template, step, key, value):
    template["steps"][step]["request"][key] = value
    return template


@pytest.mark.parametrize("change,reason", [
    (lambda template: _moved(template, 1, "ref", "main"), "not where the recorder expects"),
    (lambda template: _moved(template, 6, "destination", "/elsewhere"), "not where the recorder expects"),
    (lambda template: _moved(template, 2, "note", workflow.RELEASE_COMMIT), "does not expect"),
], ids=["capture-ref", "copy-out-destination", "extra-placeholder"])
def test_scenario_request_refuses_misplaced_placeholders(tmp_path, change, reason):
    template = change(json.loads(SCENARIO.read_text(encoding="utf-8")))
    with pytest.raises(ValueError, match=reason):
        workflow.scenario_request(template, COMMIT, tmp_path / "recording")


# Preparation: release provenance, then the target set, before any run.

def _git(tag_status=0, tag=COMMIT, version="0.76.0"):
    """Answer the workflow's git calls; the release tag lookup exits with ``tag_status``."""
    def run(*arguments):
        argv = ["git", *arguments]
        if arguments[0] == "show":
            return subprocess.CompletedProcess(argv, 0, version + "\n", "")
        if arguments[-1].startswith("refs/tags/"):
            stdout = tag + "\n" if tag_status == 0 else ""
            stderr = "fatal: bad object\n" if tag_status not in (0, 1) else ""
            return subprocess.CompletedProcess(argv, tag_status, stdout, stderr)
        return subprocess.CompletedProcess(argv, 0, COMMIT + "\n", "")
    return run


def _prepare(tmp_path, monkeypatch, surfaces=(), **git):
    monkeypatch.setattr(workflow, "_run_git", _git(**git))
    (tmp_path / "staging").mkdir(exist_ok=True)
    return workflow.prepare("v0.76.0", SCENARIO, tmp_path / "sets", tmp_path / "staging", surfaces)


def _worktree_version(tmp_path, monkeypatch, version):
    path = tmp_path / "VERSION"
    path.write_text(version + "\n", encoding="utf-8")
    monkeypatch.setattr(workflow, "WORKTREE_VERSION", path)


def test_prepare_writes_the_request_for_a_tagged_release(tmp_path, monkeypatch):
    request = json.loads(_prepare(tmp_path, monkeypatch).read_text())
    assert request["steps"][1]["request"]["ref"] == COMMIT


def test_prepare_records_the_worktree_version_untagged_as_the_release_candidate(tmp_path, monkeypatch):
    _worktree_version(tmp_path, monkeypatch, "0.76.0")
    request = json.loads(_prepare(tmp_path, monkeypatch, tag_status=1).read_text())
    assert request["steps"][1]["request"]["ref"] == COMMIT


def test_prepare_refuses_an_untagged_version_other_than_the_worktree_one(tmp_path, monkeypatch):
    _worktree_version(tmp_path, monkeypatch, "0.76.6")
    with pytest.raises(ValueError, match="release tag v0.76.0 not found locally; fetch tags"):
        _prepare(tmp_path, monkeypatch, tag_status=1)
    assert list((tmp_path / "staging").iterdir()) == []


def test_prepare_refuses_when_git_fails_other_than_a_missing_tag(tmp_path, monkeypatch):
    _worktree_version(tmp_path, monkeypatch, "0.76.0")
    with pytest.raises(workflow.GitFailed, match=r"refs/tags/v0.76.0\^\{commit\} failed \(128\): fatal: bad object"):
        _prepare(tmp_path, monkeypatch, tag_status=128)
    assert list((tmp_path / "staging").iterdir()) == []


def test_git_failures_carry_the_command_and_stderr(monkeypatch):
    monkeypatch.setattr(workflow, "_run_git", lambda *arguments: subprocess.CompletedProcess(
        ["git", *arguments], 128, "", "fatal: not a git repository\n"))
    with pytest.raises(ValueError, match="git rev-parse HEAD failed \\(128\\): fatal: not a git repository"):
        workflow._git("rev-parse", "HEAD")


def test_prepare_refuses_a_commit_other_than_the_release_tag(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="release tag v0.76.0"):
        _prepare(tmp_path, monkeypatch, tag=OTHER)
    assert list((tmp_path / "staging").iterdir()) == []


def test_prepare_refuses_an_existing_set_before_the_run(tmp_path, monkeypatch):
    (tmp_path / "sets" / "0.76.0").mkdir(parents=True)
    with pytest.raises(FileExistsError, match="append-only"):
        _prepare(tmp_path, monkeypatch)
    assert list((tmp_path / "staging").iterdir()) == []


def test_prepare_appends_only_new_surfaces_from_the_same_commit(tmp_path, monkeypatch):
    _recording(tmp_path / "sets" / "0.76.0", {"wire/a.json": {"ok": True}}, version="0.76.0")
    request = json.loads(_prepare(tmp_path, monkeypatch, surfaces=("wire/b.json",)).read_text())
    assert request["steps"][5]["request"]["argv"][-2:] == ["--surface", "wire/b.json"]
    (tmp_path / "again").mkdir()
    with pytest.raises(FileExistsError, match="never changes"):
        workflow.prepare("v0.76.0", SCENARIO, tmp_path / "sets", tmp_path / "again", ("wire/a.json",))


def test_prepare_refuses_to_append_to_a_set_from_another_commit(tmp_path, monkeypatch):
    _recording(tmp_path / "sets" / "0.76.0", {"wire/a.json": {"ok": True}}, version="0.76.0", source=OTHER)
    with pytest.raises(ValueError, match=f"from {OTHER}, not 0.76.0 from {COMMIT}"):
        _prepare(tmp_path, monkeypatch, surfaces=("wire/b.json",))


def test_dockerfile_ships_the_recorder_and_format_module_but_not_the_host_workflow():
    dockerfile = (TOOL_ROOT / "Dockerfile").read_text(encoding="utf-8")
    for script in ("cli_compat_fixture.py", "cli_compat_record.py"):
        assert f"COPY container/{script} /usr/local/lib/brain-lab/{script}" in dockerfile
    assert "cli_compat_workflow" not in dockerfile
    assert not (TOOL_ROOT / "container" / "cli_compat_workflow.py").exists()


# The recorder.

def test_recorder_writes_a_set_indexed_by_the_format_module(tmp_path):
    recording = {"wire/a.json": [{"stdout": _envelope("rid", path="/home/brain/vault/x")}],
                 "state/vault/.brain-core/VERSION": "0.76.3\n"}
    digest = recorder.write_set(recording, {"/home/brain/vault": fixture.VAULT}, tmp_path / "out", "0.76.3", COMMIT)
    index = fixture.verified_index(tmp_path / "out")
    assert digest == fixture.index_digest(tmp_path / "out")
    assert set(index["files"]) == set(recording)
    copy = shutil.copytree(tmp_path / "out", tmp_path / "copy")
    (copy / fixture.INDEX).unlink()
    assert fixture.write_index(copy, "0.76.3", COMMIT) == digest
    assert json.loads((tmp_path / "out" / "wire" / "a.json").read_text())[0]["stdout"]["result"]["path"] == "<vault>/x"


def test_recorder_refuses_to_sanitise_core_owned_evidence(tmp_path):
    recording = {"state/vault/.brain-core/VERSION": "/home/brain/vault\n"}
    with pytest.raises(recorder.RecordingFailure, match="Core-owned evidence"):
        recorder.write_set(recording, {"/home/brain/vault": fixture.VAULT}, tmp_path / "out", "0.76.3", COMMIT)


class ScriptedBrain:
    """Answers the recorder's command.py calls from scripted envelopes, keyed on the request."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def invoke(self, command, request, *, tier, session=None, workspace=None):
        self.calls.append((command, request, tier, session))
        envelope = self.answers[json.dumps(request, sort_keys=True)]
        return {"command": command, "request": request, "returncode": 0, "stdout": envelope, "stderr": ""}


def _page(result, **delivery):
    return {"command": "vault.check", "status": "ok", "result": result, "delivery": {"result_id": "r", **delivery}}


def _key(**request):
    return json.dumps({"result_id": "r", **request}, sort_keys=True)


def test_continuations_read_every_page_through_the_delivered_cursor():
    brain = ScriptedBrain({_key(continuation="c2"): _page({"n": 2}, has_more=True, continuation="c3"),
                           _key(continuation="c3"): _page({"n": 3}, has_more=False)})
    pages = recorder._continuations(brain, _page({"n": 1}, has_more=True, continuation="c2"), "session", "portable")
    assert [item["stdout"]["result"]["n"] for item in pages] == [2, 3]
    assert {call[2:] for call in brain.calls} == {("portable", "session")}


def test_details_read_each_linked_detail_once_with_its_pages():
    link = {"action": "result.read", "detail_reference": "d1"}
    nested = {"action": "result.read", "detail_reference": "d2"}
    brain = ScriptedBrain({
        _key(detail="d1"): _page([nested], has_more=True, continuation="c"),
        _key(continuation="c"): _page([nested], has_more=False),
        _key(detail="d2"): _page("text", has_more=False),
    })
    reads = recorder._details(brain, _page({"findings": link, "again": link}, has_more=False), "session")
    assert [item["request"] for item in reads] == [
        {"result_id": "r", "detail": "d1"}, {"result_id": "r", "continuation": "c"}, {"result_id": "r", "detail": "d2"}]


def test_command_flags_come_from_the_core_parser():
    from _command_interface.script import build_parser

    flags = recorder._command_flags()
    assert flags["positionals"] == ["noun", "verb"]
    assert flags["options"]["--json"] == {"takes_value": False, "required": False}
    assert flags["options"]["--request-json"] == {"takes_value": True, "required": False}
    declared = {option for action in build_parser()._actions for option in action.option_strings}
    assert set(flags["options"]) == declared


def test_initialise_flags_come_from_the_core_initialiser_source():
    flags = recorder._initialise_flags(SimpleNamespace(command_script=SCRIPTS / "command.py"))
    assert flags["options"]["--initialise-job-owner"] == {"takes_value": False, "required": True}
    assert flags["options"]["--vault"] == {"takes_value": True, "required": True}
    assert {"--result-session-file", "--operator-key", "--workspace"} <= set(flags["options"])


@pytest.mark.parametrize("source,reason", [
    ("def other():\n    pass\n", "declares no initialise_job"),
    ("def initialise_job(parser, flag):\n    parser.add_argument(flag)\n", "cannot describe"),
    ("def initialise_job(parser):\n    parser.add_argument('--x', required=REQUIRED)\n", "cannot describe"),
    ("def initialise_job(parser):\n    parser.add_argument('--x', nargs=2)\n", "cannot describe"),
    ("def initialise_job(parser):\n    parser.add_argument(1)\n", "cannot describe"),
], ids=["no-initialiser", "variable-flag", "variable-keyword", "unknown-keyword", "non-text-flag"])
def test_initialise_flags_refuse_source_they_cannot_describe(tmp_path, source, reason):
    script = tmp_path / "scripts" / "_command_interface" / "script.py"
    script.parent.mkdir(parents=True)
    script.write_text(source, encoding="utf-8")
    with pytest.raises(recorder.RecordingFailure, match=reason):
        recorder._initialise_flags(SimpleNamespace(command_script=tmp_path / "scripts" / "command.py"))
