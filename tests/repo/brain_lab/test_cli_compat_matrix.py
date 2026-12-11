"""The CLI compatibility matrix without Docker: its rows, its rendered scenario and its container assertions.

The live matrix is ``make test-brain-lab-cli-compat-matrix-docker``.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import runpy

import pytest

import cli_compat_matrix as matrix
from brain_lab.container_contract import CONTAINER_PYTHON

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_ROOT = REPO_ROOT / "tools" / "brain-lab"
TEMPLATE = TOOL_ROOT / "scenarios" / "cli-compat-matrix.json"
RELEASED = {"0.75.0", "0.76.0", "0.76.1", "0.76.2", "0.76.3", "0.76.4", "0.76.5", "0.76.6"}
COMMIT_A = "ca3f4294af116e8f1846b7fba40c69cd6035e7a7"
COMMIT_B = "0c965ae4dc112bf57807220c792e28f5ff97fafd"
ROW_OPERATIONS = ["source.capture", "seed.template", "baseline.prepare", "run.start", "run.copy-in", "run.exec",
                  "run.discard"]


# The rows: the floor, then the latest released patch of each minor up to the candidate.

def test_rows_are_the_floor_and_the_latest_patch_of_each_minor():
    assert matrix.matrix_versions("0.76.0", RELEASED, "0.76.6", candidate_released=True) == ("0.76.0", "0.76.6")


def test_rows_take_the_latest_patch_of_every_minor_from_the_floor():
    released = RELEASED | {"0.77.0", "0.77.1", "0.77.2", "0.78.0"}
    assert matrix.matrix_versions("0.76.0", released, "0.78.0", candidate_released=True) == (
        "0.76.0", "0.76.6", "0.77.2", "0.78.0")


def test_the_candidates_own_unreleased_version_is_never_a_row():
    # Release preparation adds the candidate's changelog entry before its tag exists.
    assert matrix.matrix_versions("0.76.0", RELEASED | {"0.77.0"}, "0.77.0", candidate_released=False) == (
        "0.76.0", "0.76.6")


def test_a_released_candidate_version_is_a_row():
    # Between releases the worktree keeps the last release's VERSION, which is tagged and published.
    assert matrix.matrix_versions("0.76.0", RELEASED, "0.76.6", candidate_released=False) == ("0.76.0", "0.76.5")
    assert matrix.matrix_versions("0.76.0", RELEASED, "0.76.6", candidate_released=True)[-1] == "0.76.6"


@pytest.mark.parametrize(("floor", "rows"), [
    ("0.76.0", ("0.76.0", "0.76.6", "0.77.1")),
    ("0.76.3", ("0.76.3", "0.76.6", "0.77.1")),
    ("0.76.6", ("0.76.6", "0.77.1")),
    ("0.77.0", ("0.77.0", "0.77.1")),
])
def test_a_floor_raise_moves_the_rows(floor, rows):
    released = RELEASED | {"0.77.0", "0.77.1"}
    assert matrix.matrix_versions(floor, released, "0.77.1", candidate_released=True) == rows


def test_a_floor_at_the_latest_patch_is_one_row():
    assert matrix.matrix_versions("0.76.6", RELEASED, "0.76.6", candidate_released=True) == ("0.76.6",)


def test_versions_below_the_floor_or_above_the_candidate_are_not_rows():
    released = RELEASED | {"0.77.0"}
    assert matrix.matrix_versions("0.76.0", released, "0.76.6", candidate_released=True) == ("0.76.0", "0.76.6")


def test_a_floor_raised_to_the_release_being_prepared_is_refused():
    # Raising the floor to the candidate's own unreleased version leaves no released Brain at the floor to run.
    with pytest.raises(ValueError, match="the support floor 0.77.0 is not a released version"):
        matrix.matrix_versions("0.77.0", RELEASED | {"0.77.0"}, "0.77.0", candidate_released=False)


def test_the_floor_is_read_by_the_version_contract_parser(tmp_path):
    contract = tmp_path / "_version_contract.py"
    contract.write_text('X = 1\nCLI_FULL_SUPPORT_CORE_VERSION = "0.76.3"\n', encoding="utf-8")
    assert matrix.support_floor(contract) == "0.76.3"
    contract.write_text('CLI_FULL_SUPPORT_CORE_VERSION = "0.76.3"\nCLI_FULL_SUPPORT_CORE_VERSION = "0.76.4"\n',
                        encoding="utf-8")
    with pytest.raises(ValueError, match="does not declare one"):
        matrix.support_floor(contract)


def test_the_worktree_rows_start_at_the_cli_floor_and_end_at_the_latest_release(monkeypatch):
    floor = matrix.support_floor()
    assert re.search(rf'^CLI_FULL_SUPPORT_CORE_VERSION = "{re.escape(floor)}"$',
                     (REPO_ROOT / "cli" / "_version_contract.py").read_text(encoding="utf-8"), re.MULTILINE)
    candidate = matrix.CANDIDATE_VERSION.read_text(encoding="utf-8").strip()
    assert candidate in matrix.changelog_versions()
    monkeypatch.setattr(matrix.workflow, "release_tag", lambda version: COMMIT_A)
    rows = matrix.worktree_matrix_versions()
    assert rows[0] == floor and rows[-1] == candidate
    monkeypatch.setattr(matrix.workflow, "release_tag", lambda version: None)
    assert candidate not in matrix.worktree_matrix_versions()


# The rendered scenario: one request per row, sharing the base and the candidate worktree.

def _template():
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _reference(value):
    matched = re.fullmatch(r"\$\{steps\.(\d+)\.resource\.id\}", value)
    assert matched, value
    return int(matched.group(1))


@pytest.mark.parametrize(("version", "commit"), [("0.76.0", COMMIT_A), ("0.76.6", COMMIT_B)])
def test_a_row_request_runs_the_release_baseline_with_the_candidate_copied_in(version, commit):
    request = matrix.row_request(_template(), version, commit)
    steps = request["steps"]
    assert [step["operation"] for step in steps] == ["base.build", "source.capture", *ROW_OPERATIONS]
    assert steps[1]["request"]["kind"] == "worktree"
    capture, seed, baseline, start, copy_in, row, discard = (step["request"] for step in steps[2:])
    assert (capture["kind"], capture["ref"]) == ("git", commit)
    assert _reference(seed["source_id"]) == 2
    assert [_reference(baseline[key]) for key in ("base_id", "source_id", "seed_id")] == [0, 2, 3]
    assert baseline["mode"] == "template"
    assert (_reference(start["baseline_id"]), start["network"]) == (4, "none")
    assert _reference(copy_in["source_id"]) == 1, "the row copies in the candidate worktree"
    assert {_reference(item["id"]) for item in (copy_in, row, discard)} == {5}
    assert row["argv"][0] == CONTAINER_PYTHON
    assert row["argv"][1] == "/usr/local/lib/brain-lab/cli_compat_matrix_acceptance.py"
    assert row["argv"][row["argv"].index("--brain-version") + 1] == version
    assert row["argv"][row["argv"].index("--candidate-source") + 1] == copy_in["destination"]
    assert request["host_state"] == {"worktrees": ["."], "vaults": []}
    assert "<" not in json.dumps(request)


def test_rendering_refuses_a_bad_commit_or_version():
    with pytest.raises(ValueError):
        matrix.row_request(_template(), "0.76.0", "v0.76.0")
    with pytest.raises(ValueError):
        matrix.row_request(_template(), "v0.76.0", COMMIT_A)


@pytest.mark.parametrize("change", [
    lambda steps: steps[2]["request"].update(ref="v0.76.0"),
    lambda steps: steps[7]["request"]["argv"].__setitem__(-1, "0.76.0"),
    lambda steps: steps[1]["request"].update(kind="git"),
    lambda steps: steps.pop(0),
])
def test_rendering_refuses_a_template_whose_placeholders_moved(change):
    template = _template()
    change(template["steps"])
    with pytest.raises(ValueError, match="matrix template"):
        matrix.row_request(template, "0.76.0", COMMIT_A)


def _staging(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    return staging


def test_prepare_writes_one_request_per_row_into_an_empty_staging_directory(tmp_path, monkeypatch):
    tags = {"0.76.0": COMMIT_A, "0.76.6": COMMIT_B}
    monkeypatch.setattr(matrix, "worktree_matrix_versions", lambda: ("0.76.0", "0.76.6"))
    monkeypatch.setattr(matrix.workflow, "release_tag", tags.get)
    staging = _staging(tmp_path)
    requests = matrix.prepare(TEMPLATE, staging)
    assert requests == [("0.76.0", staging / "0.76.0.json"), ("0.76.6", staging / "0.76.6.json")]
    for version, path in requests:
        assert json.loads(path.read_text(encoding="utf-8")) == matrix.row_request(_template(), version, tags[version])
    with pytest.raises(ValueError, match="existing empty directory"):
        matrix.prepare(TEMPLATE, staging)


def test_prepare_refuses_a_row_without_a_local_release_tag_before_writing_any(tmp_path, monkeypatch):
    monkeypatch.setattr(matrix, "worktree_matrix_versions", lambda: ("0.76.0", "0.76.6"))
    monkeypatch.setattr(matrix.workflow, "release_tag", {"0.76.0": COMMIT_A}.get)
    staging = _staging(tmp_path)
    with pytest.raises(ValueError, match="release tag v0.76.6 not found locally; fetch tags"):
        matrix.prepare(TEMPLATE, staging)
    assert list(staging.iterdir()) == []


# Running the rows: every row runs, each gets a verdict, and any failure fails the matrix.

def _scenario_result(operation_id, failed_step=None):
    steps = [{"operation": "run.start", "operation_id": "op-start", "outcome": "success", "errors": []}]
    if failed_step:
        steps.append({"operation": "run.exec", "operation_id": failed_step, "outcome": "failure",
                      "errors": [{"message": "run command failed with exit code 1"}]})
    return json.dumps({"operation_id": operation_id, "outcome": "failure" if failed_step else "success",
                       "errors": [{"message": "scenario stopped after 2 of 3 steps"}] if failed_step else [],
                       "payload": {"steps": steps}})


def test_every_row_runs_after_a_failure_and_keeps_its_result(tmp_path):
    staging = _staging(tmp_path)
    requests = [(version, staging / f"{version}.json") for version in ("0.76.0", "0.76.6", "0.77.1")]
    results = {"0.76.0": (1, _scenario_result("op-a", failed_step="op-a-exec")),
               "0.76.6": (0, _scenario_result("op-b")),
               "0.77.1": (4, "")}
    ran = []

    def run(path):
        ran.append(path.stem)
        return results[path.stem]

    verdicts = matrix.run_rows(requests, run)

    assert ran == ["0.76.0", "0.76.6", "0.77.1"]
    assert [verdict.line() for verdict in verdicts] == [
        "0.76.0\tfailed\top-a\trun.exec op-a-exec: run command failed with exit code 1",
        "0.76.6\tpassed\top-b\t",
        "0.77.1\tfailed\t-\tscenario exited 4 without a result",
    ]
    assert (staging / "0.76.6.result.json").read_text(encoding="utf-8") == results["0.76.6"][1]


def test_run_fails_the_matrix_when_any_row_fails_and_names_the_staging_directory(tmp_path, monkeypatch, capsys):
    staging = _staging(tmp_path)
    requests = [("0.76.0", staging / "0.76.0.json"), ("0.76.6", staging / "0.76.6.json")]
    monkeypatch.setattr(matrix, "prepare", lambda scenario, directory: requests)
    outcomes = iter([(0, _scenario_result("op-a")), (1, _scenario_result("op-b", failed_step="op-b-exec"))])
    monkeypatch.setattr(matrix, "lab_scenario_runner", lambda state_dir: lambda path: next(outcomes))

    assert matrix.main(["run", str(TEMPLATE), str(staging), "--state-dir", str(tmp_path / "state")]) == 1
    output = capsys.readouterr().out
    assert "0.76.0\tpassed\top-a" in output and "0.76.6\tfailed\top-b" in output
    assert f"kept at {staging}" in output


def test_the_renderer_stays_outside_the_lab_image():
    dockerfile = (TOOL_ROOT / "Dockerfile").read_text(encoding="utf-8")
    script = "cli_compat_matrix_acceptance.py"
    assert f"COPY container/{script} /usr/local/lib/brain-lab/{script}" in dockerfile
    assert "cli_compat_matrix.py" not in dockerfile
    assert not (TOOL_ROOT / "container" / "cli_compat_matrix.py").exists()


# The container row's assertions, over recorded-shape envelopes.

def _row(name):
    return runpy.run_path(str(TOOL_ROOT / "container" / "cli_compat_matrix_acceptance.py"), run_name=name)


def _doctor(root, **changes):
    brain = {"alias": "vault", "vault_root": str(root), "core_version": "0.76.0", "support": "full",
             "newer_than_cli": False, "next_commands": []}
    result = {"healthy": True, "exit_code": 0, "cli": {}, "machine": {"healthy": True, "brains": [brain]},
              "vault": {"state": "checked", "vault_root": str(root)}}
    for key, value in changes.items():
        target = brain if key in brain else result
        target[key] = value
    return {"status": "ok", "result": result}


def test_row_accepts_a_fully_supported_brain_from_doctor(tmp_path):
    _row("matrix_doctor_ok")["require_fully_supported"](_doctor(tmp_path), tmp_path, "0.76.0")


@pytest.mark.parametrize(("changes", "reason"), [
    ({"support": "recovery_only"}, "fully supported"),
    ({"core_version": "0.76.6"}, "fully supported"),
    ({"next_commands": ["brain upgrade --brain vault"]}, "fully supported"),
    ({"vault": {"state": "recovery_only", "vault_root": "x"}}, "did not check the Brain"),
    ({"healthy": False, "exit_code": 1}, "not healthy"),
    ({"brains": []}, "exactly once"),
])
def test_row_rejects_doctor_without_full_support(tmp_path, changes, reason):
    helper = _row("matrix_doctor_reject")
    envelope = _doctor(tmp_path, **{key: value for key, value in changes.items() if key != "brains"})
    if "brains" in changes:
        envelope["result"]["machine"]["brains"] = changes["brains"]
    with pytest.raises(helper["AcceptanceFailure"], match=reason):
        helper["require_fully_supported"](envelope, tmp_path, "0.76.0")


def _installed_cli(tmp_path, identity):
    binary = tmp_path / "bin" / "brain"
    binary.parent.mkdir(exist_ok=True)
    binary.write_text(f'#!/bin/bash\nBRAIN_CLI_VERSION="6.3.2"\nBRAIN_DISTRIBUTION_ID="{identity}"\n')
    return binary


def test_row_proves_the_install_put_the_candidate_distribution_in_place(tmp_path):
    helper = _row("matrix_install")
    identity = "6.3.2-0.76.6-candidate"
    installed = {"cli_version": "6.3.2", "brain_core_version": "0.76.6",
                 "distribution_root": f"/home/brain/.local/lib/brain-cli/{identity}"}
    helper["require_candidate_installed"](installed, _installed_cli(tmp_path, identity), identity, "6.3.2", "0.76.6")
    with pytest.raises(helper["AcceptanceFailure"], match="runs 6.3.2-0.76.6-released"):
        helper["require_candidate_installed"](installed, _installed_cli(tmp_path, "6.3.2-0.76.6-released"),
                                              identity, "6.3.2", "0.76.6")
    with pytest.raises(helper["AcceptanceFailure"], match="not the candidate distribution"):
        helper["require_candidate_installed"]({**installed, "distribution_root": "/x/6.3.2-0.76.6-released"},
                                              _installed_cli(tmp_path, identity), identity, "6.3.2", "0.76.6")
    with pytest.raises(helper["AcceptanceFailure"], match="not the candidate's"):
        helper["require_candidate_installed"]({**installed, "brain_core_version": "0.76.0"},
                                              _installed_cli(tmp_path, identity), identity, "6.3.2", "0.76.6")


def _core(root):
    scripts = root / ".brain-core" / "scripts"
    scripts.mkdir(parents=True)
    (root / ".brain-core" / "VERSION").write_text("0.76.6\n")
    (scripts / "session.py").write_text("RULES = 1\n")
    return scripts


def test_row_notices_a_reapplied_core_file_even_at_the_same_version(tmp_path):
    helper = _row("matrix_untouched_core")
    scripts = _core(tmp_path)
    before = helper["brain_state"](tmp_path)
    assert set(before["core"]) == {"VERSION", "scripts/session.py"}
    (scripts / "__pycache__").mkdir()
    (scripts / "__pycache__" / "session.cpython-312.pyc").write_bytes(b"bytecode")
    (scripts / "stale.pyc").write_bytes(b"bytecode")
    helper["require_brain_untouched"](tmp_path, before, "after brain doctor")
    (scripts / "session.py").write_text("RULES = 2\n")
    with pytest.raises(helper["AcceptanceFailure"], match=r"changed after brain doctor: \['.brain-core/scripts/session.py'\]"):
        helper["require_brain_untouched"](tmp_path, before, "after brain doctor")


def test_row_notices_an_added_core_file_or_a_written_install_receipt(tmp_path):
    helper = _row("matrix_untouched_receipt")
    scripts = _core(tmp_path)
    before = helper["brain_state"](tmp_path)
    (scripts / "added.py").write_text("")
    (tmp_path / ".brain" / "local").mkdir(parents=True)
    (tmp_path / ".brain" / "local" / "install-source.json").write_text("{}")
    with pytest.raises(helper["AcceptanceFailure"],
                       match=r"\['.brain-core/scripts/added.py', '.brain/local/install-source.json'\]"):
        helper["require_brain_untouched"](tmp_path, before, "now")


def _session(**delivery):
    return {"status": "ok", "command": "session.start", "result_session_file": "/tmp/session",
            "result": {"brain_core_version": "0.76.0", "content": "x", "content_range": {"start": 0, "end": 3725}},
            "delivery": {"has_more": True, "continuation": "t1_next", "result_id": "abc", **delivery}}


def test_row_continues_the_session_page_through_result_read():
    helper = _row("matrix_session")
    assert helper["require_session"](_session(), "0.76.0") == ("abc", "t1_next", 3725)
    with pytest.raises(helper["AcceptanceFailure"], match="selected Core"):
        helper["require_session"](_session(), "0.76.6")
    with pytest.raises(helper["AcceptanceFailure"], match="continuation"):
        helper["require_session"](_session(has_more=False), "0.76.0")
    page = {"status": "ok", "command": "session.start", "result": {"content": "y", "content_range": {"start": 3725}}}
    helper["require_next_page"](page, 3725)
    with pytest.raises(helper["AcceptanceFailure"], match="did not continue the session at 4000"):
        helper["require_next_page"](page, 4000)


def test_row_requires_discovery_to_compose_both_catalogues():
    helper = _row("matrix_discovery")
    payload = {"schema": "brain.local-command-list/2", "catalogues": {"application": {}, "launcher": {}},
               "entries": [{"command_id": "access.prepare", "owner": "application"},
                           {"command_id": "brain.doctor", "owner": "launcher"}]}
    assert helper["require_discovery"](payload) == 2
    payload["entries"] = payload["entries"][:1]
    with pytest.raises(helper["AcceptanceFailure"], match="both catalogues"):
        helper["require_discovery"](payload)


def test_row_reads_the_candidate_cli_and_floor_from_its_launcher(tmp_path):
    helper = _row("matrix_version")
    helper["require_cli_version_line"]("brain 6.3.2\nDistributed with Brain Core: 0.76.6\n", "6.3.2", "here")
    with pytest.raises(helper["AcceptanceFailure"], match="does not name CLI 6.3.3 here"):
        helper["require_cli_version_line"]("brain 6.3.2\n", "6.3.3", "here")
    report = {"status": "ok", "result": {"cli_version": "6.3.2", "distributed_with_core_version": "0.76.6",
                                         "full_support_core_version": "0.76.0"}}
    helper["require_version_report"](report, "6.3.2", "0.76.6", "0.76.0")
    with pytest.raises(helper["AcceptanceFailure"], match="not the candidate's"):
        helper["require_version_report"](report, "6.3.2", "0.76.6", "0.76.3")


def test_row_requires_skills_but_not_artefacts_in_a_template_brain():
    helper = _row("matrix_listing")
    empty = {"status": "ok", "result": {"items": []}}
    assert helper["require_listing"](empty, "artefact.list", populated=False) == 0
    with pytest.raises(helper["AcceptanceFailure"], match="skill.list returned no items"):
        helper["require_listing"](empty, "skill.list", populated=True)
    with pytest.raises(helper["AcceptanceFailure"], match="artefact.list returned no items"):
        helper["require_listing"]({"status": "ok", "result": {}}, "artefact.list", populated=False)
