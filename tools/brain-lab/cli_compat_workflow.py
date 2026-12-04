#!/usr/bin/env python3
"""Prepare, adopt and append CLI compatibility recordings on the host.

``make record-cli-compat`` runs ``prepare`` before the Brain Lab scenario and
``adopt`` (a new set) or ``append`` (new files for an existing set) after it
(see ``docs/CONTRIBUTING.md#cli-compatibility-fixtures``). The set format lives
in ``container/cli_compat_fixture.py``, which the recorder also uses inside the
Lab image; this host workflow stays outside ``container/`` so changing it does
not change the Lab base build.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "container"))

import cli_compat_fixture as fixture  # noqa: E402

WORKTREE_VERSION = Path(__file__).resolve().parents[2] / "src" / "brain-core" / "VERSION"
# Placeholders in scenarios/cli-compat-record.json that ``prepare`` replaces.
RELEASE_COMMIT = "<release-commit>"
RECORDING_DESTINATION = "/nonexistent-cli-compat-destination/recording"


class GitFailed(ValueError):
    def __init__(self, completed: subprocess.CompletedProcess) -> None:
        super().__init__(f"{' '.join(completed.args)} failed ({completed.returncode}): {completed.stderr.strip()}")
        self.returncode = completed.returncode


def _run_git(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)


def _git(*arguments: str) -> str:
    completed = _run_git(*arguments)
    if completed.returncode != 0:
        raise GitFailed(completed)
    return completed.stdout.strip()


def _release_tag(version: str) -> str | None:
    """The local release tag's commit, or ``None`` when no such tag exists locally."""
    try:
        return _git("rev-parse", "--verify", "--quiet", f"refs/tags/v{version}^{{commit}}")
    except GitFailed as exc:
        # ``--verify --quiet`` exits 1 only for a missing ref; any other failure is git's own.
        if exc.returncode == 1:
            return None
        raise


def scenario_request(template: Any, commit: str, destination: Path, surfaces: tuple[str, ...] = ()) -> Any:
    """The recording scenario for one release commit, copying out to ``destination``."""
    fixture.check_commit(commit)
    request = copy.deepcopy(template)
    steps = {step["operation"]: step["request"] for step in request["steps"]}
    argv = steps["run.exec"]["argv"]
    source_ref = argv.index("--source-ref") + 1
    placed = (steps["source.capture"]["ref"], argv[source_ref], steps["run.copy-out"]["destination"])
    if placed != (RELEASE_COMMIT, RELEASE_COMMIT, RECORDING_DESTINATION):
        raise ValueError("recording scenario placeholders are not where the recorder expects them")
    steps["source.capture"]["ref"] = commit
    argv[source_ref] = commit
    steps["run.copy-out"]["destination"] = str(destination)
    argv.extend(item for surface in surfaces for item in ("--surface", surface))
    text = json.dumps(request)
    if RELEASE_COMMIT in text or RECORDING_DESTINATION in text:
        raise ValueError("recording scenario has a placeholder the recorder does not expect")
    return request


def _refuse_existing_set(target: Path) -> None:
    if target.exists():
        raise FileExistsError(f"recorded fixture set already exists and is append-only: {target}")


def _check_appendable(target: Path, version: str, commit: str, new_files) -> None:
    """Refuse unless ``target`` is this release's intact set and holds none of ``new_files``."""
    index = fixture.verified_index(target)
    if (index["core_version"], index["source_ref"]) != (version, commit):
        raise ValueError(f"{target} is {index['core_version']} from {index['source_ref']}, "
                         f"not {version} from {commit}")
    held = sorted(set(new_files) & set(index["files"]))
    if held:
        raise FileExistsError(f"{target} already holds {held}; sets are append-only and a recorded file never changes")


def prepare(ref: str, scenario: Path, fixtures: Path, staging: Path, surfaces: tuple[str, ...] = ()) -> Path:
    """Resolve the release, check the target set, and write the scenario request.

    A plain recording refuses an existing set. With ``surfaces`` the recording
    adds only those files to the existing set recorded from the same commit.
    Everything that can refuse runs before the scenario starts, so a refusal
    never strands a Brain Lab run. A released version must be recorded from its
    local release tag; only the worktree's own version, the release being
    prepared, may be recorded untagged.
    """
    commit = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    version = _git("show", f"{commit}:src/brain-core/VERSION")
    fixture.version_tuple(version)
    tagged = _release_tag(version)
    if tagged is None and version != WORKTREE_VERSION.read_text(encoding="utf-8").strip():
        raise ValueError(f"release tag v{version} not found locally; fetch tags")
    if tagged is not None and tagged != commit:
        raise ValueError(f"{ref} is {commit}, but release tag v{version} is {tagged}")
    target = fixtures / version
    if surfaces:
        _check_appendable(target, version, commit, surfaces)
    else:
        _refuse_existing_set(target)
    destination = staging / "recording"
    if not staging.is_dir() or destination.exists():
        raise ValueError(f"staging must be an existing directory without a recording: {staging}")
    request = scenario_request(json.loads(scenario.read_text(encoding="utf-8")), commit, destination, surfaces)
    path = staging / "scenario-request.json"
    path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
    return path


def adopt_set(recording: Path, fixtures: Path) -> tuple[Path, str]:
    """Move a recording into a new ``fixtures/<version>/`` and return it with its index digest."""
    index = fixture.verified_index(recording)
    destination = fixtures / index["core_version"]
    _refuse_existing_set(destination)
    fixtures.mkdir(parents=True, exist_ok=True)
    shutil.move(str(recording), str(destination))
    fixture.verified_index(destination)
    return destination, fixture.index_digest(destination)


def append_files(recording: Path, fixtures: Path) -> tuple[Path, str]:
    """Add a recording's files to the existing set of its release and return it with its new index digest."""
    index = fixture.verified_index(recording)
    destination = fixtures / index["core_version"]
    _check_appendable(destination, index["core_version"], index["source_ref"], index["files"])
    for relative, source in fixture.set_files(recording).items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:
            handle.write(source.read_bytes())
    return destination, fixture.write_index(destination, index["core_version"], index["source_ref"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare, adopt and append CLI compatibility recordings.")
    commands = parser.add_subparsers(dest="command", required=True)
    preparing = commands.add_parser("prepare", help="Write the scenario request for one release into STAGING.")
    preparing.add_argument("ref")
    preparing.add_argument("scenario", type=Path)
    preparing.add_argument("fixtures", type=Path)
    preparing.add_argument("staging", type=Path)
    preparing.add_argument("--surface", action="append", default=[],
                           help="Record only this fixture path, to append to the existing set.")
    for name, help_text in (("adopt", "Move a recording into a new FIXTURES/<version>/ and print its index digest."),
                            ("append", "Add a recording's files to the existing set and print its index digest.")):
        adopting = commands.add_parser(name, help=help_text)
        adopting.add_argument("recording", type=Path)
        adopting.add_argument("fixtures", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "prepare":
            print(prepare(arguments.ref, arguments.scenario, arguments.fixtures, arguments.staging,
                          tuple(arguments.surface)))
        else:
            adoption = adopt_set if arguments.command == "adopt" else append_files
            destination, digest = adoption(arguments.recording, arguments.fixtures)
            print(f"{destination}\t{digest}")
    except (OSError, ValueError, KeyError) as exc:
        print(f"cli_compat_workflow: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
