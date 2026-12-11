from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from brain_lab import host_state
from brain_lab.host_state import capture_host_state


def test_the_lab_watches_the_server_name_core_registers():
    from _bootstrap.mcp_state import BRAIN_SERVER_NAME

    assert host_state.BRAIN_SERVER_NAME == BRAIN_SERVER_NAME, "a drifted name would make the leak gate vacuous"


def test_host_state_detects_machine_config_and_vault_changes(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    config = home / ".config" / "brain"
    config.mkdir(parents=True)
    (config / "vaults").write_text("brain\tlocal\t/vault\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("one", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))

    before = capture_host_state(home=home, vaults=[vault])
    (config / "default").write_text("brain\n", encoding="utf-8")
    (vault / "note.md").write_text("two", encoding="utf-8")
    after = capture_host_state(home=home, vaults=[vault])

    assert before["fingerprint"] != after["fingerprint"]
    assert before["files"]["brain_machine_config"] != after["files"]["brain_machine_config"]


def test_host_state_git_fingerprint_includes_dirty_state(tmp_path: Path):
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.name", "Test"], check=True)
    (repository / "file").write_text("one", encoding="utf-8")
    subprocess.run(["git", "-C", str(repository), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "initial"], check=True)
    before = capture_host_state(home=tmp_path / "home", worktrees=[repository])
    (repository / "file").write_text("two", encoding="utf-8")
    after = capture_host_state(home=tmp_path / "home", worktrees=[repository])

    assert before["fingerprint"] != after["fingerprint"]


def _write_claude_state(home: Path, payload) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / ".claude.json").write_text(json.dumps(payload), encoding="utf-8")


def test_host_state_ignores_claude_code_churn_outside_brain_entries(tmp_path: Path):
    home = tmp_path / "home"
    server = {"command": "/runtime/python", "args": ["-m", "brain_mcp.proxy"]}
    _write_claude_state(home, {
        "numStartups": 1,
        "mcpServers": {"brain": server, "other": {"command": "x"}},
        "projects": {"/work": {"history": [], "mcpServers": {"brain": server}}},
    })
    before = capture_host_state(home=home)
    _write_claude_state(home, {
        "numStartups": 2,
        "tipsHistory": {"tip": 3},
        "mcpServers": {"brain": server, "other": {"command": "y"}},
        "projects": {"/work": {"history": ["prompt"], "mcpServers": {"brain": server}}, "/new": {}},
    })
    after = capture_host_state(home=home)

    assert before["fingerprint"] == after["fingerprint"]


@pytest.mark.parametrize("change", ["user", "project", "added_project"])
def test_host_state_detects_brain_server_changes(tmp_path: Path, change: str):
    home = tmp_path / "home"
    server = {"command": "/runtime/python"}
    payload = {"mcpServers": {"brain": server}, "projects": {"/work": {"mcpServers": {"brain": server}}}}
    _write_claude_state(home, payload)
    before = capture_host_state(home=home)
    moved = {"command": "/elsewhere/python"}
    if change == "user":
        payload["mcpServers"]["brain"] = moved
    elif change == "project":
        payload["projects"]["/work"]["mcpServers"]["brain"] = moved
    else:
        payload["projects"]["/new"] = {"mcpServers": {"brain": server}}
    _write_claude_state(home, payload)
    after = capture_host_state(home=home)

    assert before["files"]["claude_global"] != after["files"]["claude_global"]
    assert before["fingerprint"] != after["fingerprint"]


def test_host_state_falls_back_to_file_hash_when_claude_state_is_unreadable(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text("{not json", encoding="utf-8")
    before = capture_host_state(home=home)
    (home / ".claude.json").write_text("{still not json", encoding="utf-8")
    after = capture_host_state(home=home)

    assert before["files"]["claude_global"]["unreadable"] is True
    assert before["fingerprint"] != after["fingerprint"]


def _machine_home(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    config = home / ".config" / "brain"
    config.mkdir(parents=True)
    (config / "vaults").write_text("brain\tlocal\t/vault\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    return home, config


def test_a_brain_owner_starting_during_a_run_is_not_a_host_change(tmp_path: Path, monkeypatch):
    from _bootstrap.consent_owner import ConsentOwner

    home, config = _machine_home(tmp_path, monkeypatch)
    vault = tmp_path / "vault"
    vault.mkdir()
    first = ConsentOwner(vault)
    first.close()
    lock = first.coordination_path
    assert lock.parent.parent == config, "the owner-pins lock moved out of the captured machine config"
    before = capture_host_state(home=home)
    # A later owner on the same root rewrites the lock's owner line, as any MCP or CLI use does.
    lock.write_text("pid=1 acquired=1.000\n", encoding="utf-8")
    second = ConsentOwner(vault)
    second.close()
    after = capture_host_state(home=home)

    assert before["files"]["brain_machine_config"]["entries"][lock.relative_to(config).as_posix()] == {
        "path": lock.relative_to(config).as_posix(), "mode": lock.stat().st_mode & 0o7777,
        "kind": "file", "present": True, "contents": "excluded"}
    assert host_state.host_state_differences(before, after) == []
    assert before["fingerprint"] == after["fingerprint"]


def test_a_lock_created_or_removed_during_a_run_still_counts(tmp_path: Path, monkeypatch):
    home, config = _machine_home(tmp_path, monkeypatch)
    before = capture_host_state(home=home)
    (config / "locks").mkdir()
    (config / "locks" / "owner-pins-x.lock").write_text("pid=1\n", encoding="utf-8")
    after = capture_host_state(home=home)

    assert host_state.host_state_differences(before, after) == [{
        "component": "files.brain_machine_config", "path": "locks/owner-pins-x.lock", "change": "added"}]


def test_only_lock_files_in_the_machine_config_lose_their_contents(tmp_path: Path, monkeypatch):
    home, config = _machine_home(tmp_path, monkeypatch)
    (config / "vaults.lock").write_text("pid=1\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "x.lock").write_text("one", encoding="utf-8")
    before = capture_host_state(home=home, vaults=[vault])
    (config / "vaults.lock").write_text("pid=22\n", encoding="utf-8")
    (config / "vaults").write_text("other\tlocal\t/other\n", encoding="utf-8")
    (vault / "x.lock").write_text("two", encoding="utf-8")
    after = capture_host_state(home=home, vaults=[vault])

    assert host_state.host_state_differences(before, after) == [
        {"component": "files.brain_machine_config", "path": "vaults", "change": "changed",
         "fields": ["sha256"]},
        {"component": "vaults", "path": str(vault.resolve()), "change": "changed"},
    ]


def test_differences_name_the_component_and_path(tmp_path: Path, monkeypatch):
    home, _ = _machine_home(tmp_path, monkeypatch)
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
                    "commit", "-q", "--allow-empty", "-m", "initial"], check=True)
    before = capture_host_state(home=home, worktrees=[repository])
    (repository / "untracked").write_text("x", encoding="utf-8")
    _write_claude_state(home, {"mcpServers": {"brain": {"command": "x"}}})
    after = capture_host_state(home=home, worktrees=[repository])

    rows = host_state.host_state_differences(before, after)
    assert rows == [
        {"component": "files.claude_global", "change": "changed", "fields": ["present", "sha256"]},
        {"component": "worktrees", "path": str(repository.resolve()), "change": "changed",
         "fields": ["status_sha256"]},
    ]
    assert [host_state.describe_difference(row) for row in rows] == [
        "files.claude_global: changed (present, sha256)",
        f"worktrees {repository.resolve()}: changed (status_sha256)",
    ]


def test_differences_name_a_managed_runtime_and_any_other_component():
    before = {"managed_runtimes": [{"name": "a", "pyvenv": 1}, {"name": "b", "pyvenv": 1}],
              "worktrees": {}, "fingerprint": "x"}
    after = {"managed_runtimes": [{"name": "a", "pyvenv": 2}, {"name": "c", "pyvenv": 1}],
             "worktrees": {}, "extra": 1, "fingerprint": "y"}

    assert host_state.host_state_differences(before, after) == [
        {"component": "extra", "change": "added"},
        {"component": "managed_runtimes", "path": "a", "change": "changed", "fields": ["pyvenv"]},
        {"component": "managed_runtimes", "path": "b", "change": "removed"},
        {"component": "managed_runtimes", "path": "c", "change": "added"},
    ]


def test_a_directory_that_appears_names_each_file_it_gained(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    before = capture_host_state(home=home)
    config = home / ".config" / "brain"
    (config / "locks").mkdir(parents=True)
    (config / "vaults").write_text("brain\tlocal\t/vault\n", encoding="utf-8")
    (config / "locks" / "owner-pins-x.lock").write_text("pid=1\n", encoding="utf-8")
    after = capture_host_state(home=home)

    assert before["files"]["brain_machine_config"] == {"present": False}
    assert host_state.host_state_differences(before, after) == [
        {"component": "files.brain_machine_config", "path": "locks/owner-pins-x.lock", "change": "added"},
        {"component": "files.brain_machine_config", "path": "vaults", "change": "added"},
    ]
    assert host_state.host_state_differences(after, before)[0]["change"] == "removed"
