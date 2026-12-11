#!/usr/bin/env python3
"""Render and run the CLI compatibility matrix on the host.

The matrix runs the candidate CLI against a Brain installed at each supported
historical Core release, without upgrading it. Its rows are the CLI's
full-support floor (``CLI_FULL_SUPPORT_CORE_VERSION`` in
``cli/_version_contract.py``) and the latest released patch of every minor from
the floor's own up to the candidate's, so raising the floor moves the rows. A
release is a version with a changelog entry (``docs/changelog/v<version>.md``);
the candidate's own version counts only once its release tag exists, so the
release being prepared is never a row.

``scenarios/cli-compat-matrix.json`` is the scenario for one row, whose release
commit and Core version are placeholders. ``prepare`` writes one request per
row into a staging directory outside the worktree, because a scenario
fingerprints untracked worktree files; Brain Lab reuses the base and the
candidate capture across rows. ``run`` runs every row, even after one fails,
keeps each row's result beside its request, prints one verdict per row and
fails when any row failed. Like ``cli_compat_workflow.py``, this stays outside
``container/`` so changing it does not change the Lab base build.
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Iterable, Sequence

TOOL_ROOT = Path(__file__).resolve().parent
REPO_ROOT = TOOL_ROOT.parents[1]
for _path in (TOOL_ROOT / "container", REPO_ROOT / "cli"):
    if str(_path) not in sys.path:
        sys.path.append(str(_path))

from _version_contract import parse_version_contract  # noqa: E402
import cli_compat_fixture as fixture  # noqa: E402
import cli_compat_workflow as workflow  # noqa: E402

VERSION_CONTRACT = REPO_ROOT / "cli" / "_version_contract.py"
CHANGELOG = REPO_ROOT / "docs" / "changelog"
CANDIDATE_VERSION = REPO_ROOT / "src" / "brain-core" / "VERSION"
LAB = TOOL_ROOT / "brain-lab"
# Placeholders in scenarios/cli-compat-matrix.json that ``row_request`` replaces.
RELEASE_COMMIT = "<release-commit>"
CORE_VERSION = "<core-version>"
# The template's leading steps, the same for every row: the Lab base and the candidate worktree.
SHARED_STEPS = (("base.build", None), ("source.capture", "worktree"))
_CHANGELOG_ENTRY = re.compile(r"^v(\d+\.\d+\.\d+)\.md$")

version_tuple = fixture.version_tuple


def support_floor(path: Path = VERSION_CONTRACT) -> str:
    """The CLI's full-support floor, read by the version contract's own parser."""
    floor = parse_version_contract(core=None, version_contract=path.read_text(encoding="utf-8")).full_support_core_version
    if floor is None:
        raise ValueError(f"{path} does not declare one CLI_FULL_SUPPORT_CORE_VERSION")
    return floor


def changelog_versions(changelog: Path = CHANGELOG) -> set[str]:
    """Every version with a changelog entry."""
    return {match.group(1) for path in changelog.iterdir() if (match := _CHANGELOG_ENTRY.fullmatch(path.name))}


def matrix_versions(floor: str, changelog: Iterable[str], candidate: str, *, candidate_released: bool) -> tuple[str, ...]:
    """The floor, then the latest released patch of each minor from the floor's own up to the candidate's.

    ``candidate_released`` says whether the candidate's own version is a
    published release; when it is not, that version is the one being prepared
    and is never a row. A floor that is not released is refused: a floor raised
    to the release being prepared has no released Brain to run against yet.
    """
    released = {version for version in changelog if candidate_released or version != candidate}
    if floor not in released:
        raise ValueError(f"the support floor {floor} is not a released version")
    lowest, highest = version_tuple(floor), version_tuple(candidate)
    latest: dict[tuple[int, int], tuple[int, int, int]] = {}
    for version in released:
        parsed = version_tuple(version)
        if lowest <= parsed <= highest:
            latest[parsed[:2]] = max(latest.get(parsed[:2], parsed), parsed)
    rows = {lowest, *latest.values()}
    return tuple(".".join(str(part) for part in row) for row in sorted(rows))


def _check_template(steps: list[dict]) -> None:
    shared = [(step["operation"], step["request"].get("kind")) for step in steps[:len(SHARED_STEPS)]]
    if shared != list(SHARED_STEPS):
        raise ValueError("matrix template does not start with the shared base and candidate worktree steps")
    row = steps[len(SHARED_STEPS):]
    captures = [step["request"] for step in row if step["operation"] == "source.capture"]
    commands = [step["request"]["argv"] for step in row if step["operation"] == "run.exec"]
    if len(captures) != 1 or captures[0].get("ref") != RELEASE_COMMIT or len(commands) != 1:
        raise ValueError("matrix template row does not capture one release commit and run one command")
    argv = commands[0]
    if "--brain-version" not in argv or argv[argv.index("--brain-version") + 1] != CORE_VERSION:
        raise ValueError("matrix template row does not pass the row's Core version where the matrix expects it")


def _fill(value: Any, replacements: dict[str, str]) -> Any:
    """``value`` with every string equal to a placeholder replaced by its value."""
    if isinstance(value, dict):
        return {key: _fill(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill(item, replacements) for item in value]
    return replacements.get(value, value) if isinstance(value, str) else value


def row_request(template: Any, version: str, commit: str) -> Any:
    """The scenario for one row: the Brain at ``version``, installed from release ``commit``."""
    version_tuple(version)
    fixture.check_commit(commit)
    _check_template(template["steps"])
    request = _fill(copy.deepcopy(template), {RELEASE_COMMIT: commit, CORE_VERSION: version})
    text = json.dumps(request)
    if RELEASE_COMMIT in text or CORE_VERSION in text:
        raise ValueError("matrix scenario has a placeholder the renderer does not expect")
    return request


def release_rows(versions: Iterable[str]) -> list[tuple[str, str]]:
    """Each row's version with the commit its local release tag names."""
    rows = []
    for version in versions:
        commit = workflow.release_tag(version)
        if commit is None:
            raise ValueError(f"release tag v{version} not found locally; fetch tags")
        rows.append((version, commit))
    return rows


def worktree_matrix_versions() -> tuple[str, ...]:
    """The rows for this worktree: its CLI's floor, the changelog and its own Core version."""
    candidate = CANDIDATE_VERSION.read_text(encoding="utf-8").strip()
    return matrix_versions(support_floor(), changelog_versions(), candidate,
                           candidate_released=workflow.release_tag(candidate) is not None)


def prepare(scenario: Path, staging: Path) -> list[tuple[str, Path]]:
    """Derive the rows, resolve their release commits and write one request per row into ``staging``.

    Everything that can refuse runs before any scenario starts, so a refusal
    never strands a Brain Lab run.
    """
    versions = worktree_matrix_versions()
    if not staging.is_dir() or any(staging.iterdir()):
        raise ValueError(f"staging must be an existing empty directory: {staging}")
    template = json.loads(scenario.read_text(encoding="utf-8"))
    requests = [(version, row_request(template, version, commit)) for version, commit in release_rows(versions)]
    paths = []
    for version, request in requests:
        path = staging / f"{version}.json"
        path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
        paths.append((version, path))
    return paths


@dataclass(frozen=True)
class RowVerdict:
    version: str
    passed: bool
    operation_id: str | None
    # Where a failed row stopped: the failing step, its operation and why; empty when it passed.
    detail: str = ""

    def line(self) -> str:
        return "\t".join((self.version, "passed" if self.passed else "failed", self.operation_id or "-", self.detail))


def row_verdict(version: str, returncode: int, stdout: str) -> RowVerdict:
    """One row's verdict from its scenario's exit code and result envelope."""
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError:
        return RowVerdict(version, False, None, f"scenario exited {returncode} without a result")
    operation_id = result.get("operation_id") if isinstance(result, dict) else None
    if returncode == 0 and isinstance(result, dict) and result.get("outcome") == "success":
        return RowVerdict(version, True, operation_id)
    payload = result.get("payload") if isinstance(result, dict) and isinstance(result.get("payload"), dict) else {}
    failed = [step for step in payload.get("steps", []) if isinstance(step, dict) and step.get("outcome") != "success"]
    source = failed[0] if failed else result if isinstance(result, dict) else {}
    errors = source.get("errors") or [{}]
    where = f"{source.get('operation')} {source.get('operation_id')}: " if failed else ""
    return RowVerdict(version, False, operation_id, where + str(errors[0].get("message", f"exit {returncode}")))


def run_rows(requests: Sequence[tuple[str, Path]], run_scenario: Callable[[Path], tuple[int, str]]) -> list[RowVerdict]:
    """Run every row, keeping each result beside its request; one row's failure does not stop the next."""
    verdicts = []
    for version, path in requests:
        returncode, stdout = run_scenario(path)
        path.with_name(f"{version}.result.json").write_text(stdout, encoding="utf-8")
        verdicts.append(row_verdict(version, returncode, stdout))
    return verdicts


def lab_scenario_runner(state_dir: Path) -> Callable[[Path], tuple[int, str]]:
    def run(path: Path) -> tuple[int, str]:
        with path.open("rb") as request:
            completed = subprocess.run([str(LAB), "--state-dir", str(state_dir), "--json", "scenario", "run",
                                        "--request-json", "-"], stdin=request, capture_output=True, check=False)
        sys.stderr.buffer.write(completed.stderr)
        return completed.returncode, completed.stdout.decode("utf-8", errors="replace")

    return run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render and run the CLI compatibility matrix.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("rows", help="Print the matrix rows, one Core version per line.")
    for name, help_text in (("prepare", "Write one scenario request per row into STAGING."),
                            ("run", "Prepare, then run every row and print one verdict per row.")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("scenario", type=Path)
        command.add_argument("staging", type=Path)
        if name == "run":
            command.add_argument("--state-dir", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "rows":
            print("\n".join(worktree_matrix_versions()))
            return 0
        requests = prepare(arguments.scenario, arguments.staging)
    except (OSError, ValueError, KeyError) as exc:
        print(f"cli_compat_matrix: {exc}", file=sys.stderr)
        if arguments.command != "rows":
            print(f"cli_compat_matrix: no scenario ran; staging is {arguments.staging}", file=sys.stderr)
        return 1
    if arguments.command == "prepare":
        print("\n".join(str(path) for _, path in requests))
        return 0
    verdicts = run_rows(requests, lab_scenario_runner(arguments.state_dir))
    for verdict in verdicts:
        print(verdict.line())
    print(f"cli_compat_matrix: requests and results kept at {arguments.staging}")
    return 0 if all(verdict.passed for verdict in verdicts) else 1


if __name__ == "__main__":
    raise SystemExit(main())
