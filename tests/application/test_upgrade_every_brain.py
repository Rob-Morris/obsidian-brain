"""`brain upgrade` with scope all: one shared CLI refresh, then one transaction per registered Brain."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = REPO_ROOT / "cli"
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from _launcher import lifecycle  # noqa: E402
from _launcher.contracts import ErrorCode, ReceiptState  # noqa: E402
from _launcher.lifecycle import (  # noqa: E402
    BrainRunOutcome,
    BrainRunRecord,
    BrainUpgradeRequest,
    BrainUpgradeScope,
    LifecycleStatus,
    UpgradePolicy,
)
from test_launcher_lifecycle_owners import (  # noqa: E402
    CORE_VERSION,
    _installed_cli,
    _invocation,
    _probe_reports,
    _Receipts,
    _record_cli_install,
    _registry_rows,
)


ALL = BrainUpgradeScope.ALL
QUIET = dict(definition_sync=UpgradePolicy.DISABLE, dependency_sync=UpgradePolicy.DISABLE)


def _brain(tmp_path, name, version):
    """A registered-looking Brain carrying only its Core version."""
    root = (tmp_path / name).resolve()
    (root / ".brain-core").mkdir(parents=True)
    (root / ".brain-core" / "VERSION").write_text(version + "\n")
    (root / ".brain" / "local").mkdir(parents=True)
    return root


def _real_brain(tmp_path, name, version):
    """A Brain the real Core upgrader can upgrade: this tree's Core, declaring an older version."""
    from test_upgrade import _make_minimal_upgrade_vault

    parent = tmp_path / name
    parent.mkdir()
    vault = _make_minimal_upgrade_vault(parent, version=version).resolve()
    shutil.rmtree(vault / ".brain-core")
    shutil.copytree(REPO_ROOT / "src" / "brain-core", vault / ".brain-core",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    (vault / ".brain-core" / "VERSION").write_text(version + "\n")
    return vault


def _core_bytes(vault):
    return {path.relative_to(vault).as_posix(): path.read_bytes()
            for path in sorted((vault / ".brain-core").rglob("*")) if path.is_file()}


def _version(vault):
    return (vault / ".brain-core" / "VERSION").read_text().strip()


def _brains(payload):
    """Each Brain's outcome step in a run's result, by Brain ID."""
    return {step.name.removeprefix("brain_upgrade:"): step for step in payload.post_commit_reconciliation
            if step.name.startswith("brain_upgrade:")}


def _retries(payload):
    return {followup.id.removeprefix("retry_upgrade:"): followup for followup in payload.followups
            if followup.id.startswith("retry_upgrade:")}


def _fake_per_vault(monkeypatch, result_for):
    """A fake upgrader honouring the preparation hook, whose result depends on the Brain it upgrades."""
    from test_launcher_lifecycle_owners import _emulated

    seen = []

    def fake_upgrade(vault, core, **kwargs):
        seen.append(Path(vault))
        return result_for(Path(vault), kwargs)

    monkeypatch.setattr(lifecycle, "_load_upgrade",
                        lambda _core: _emulated(type("Upgrade", (), {"upgrade": staticmethod(fake_upgrade)})))
    return seen


def _commits(vault, kwargs):
    """A fake transaction that runs the commit step and then writes the target VERSION."""
    old = _version(vault)
    if kwargs["dry_run"]:
        return {"status": "ok", "old_version": old, "new_version": CORE_VERSION}
    commit = kwargs["commit_callback"]({})
    (vault / ".brain-core" / "VERSION").write_text(CORE_VERSION + "\n")
    return {"status": "ok", "old_version": old, "new_version": CORE_VERSION, "files_modified": ["VERSION"],
            "cutover_commit": commit}


def test_every_brain_below_the_target_is_upgraded_by_the_real_core_after_one_refresh(
    tmp_path, monkeypatch, fake_home,
):
    first = _real_brain(tmp_path, "first", "0.76.0")
    second = _real_brain(tmp_path, "second", "0.76.3")
    current = _brain(tmp_path, "current", CORE_VERSION)
    _registry_rows(monkeypatch, tmp_path, ("current", current), ("first", first), ("second", second))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    import _distribution

    installs = []

    def install(source_root, binary, *, bootstrap_python=None):
        # The refresh commits before any Brain's transaction starts.
        installs.append({name: _version(vault) for name, vault in (("first", first), ("second", second))})
        return _distribution.InstalledDistribution(
            binary, (tmp_path / "lib" / "brain-cli" / "new").resolve(), "6.3.2", CORE_VERSION, "sha256:abc")

    monkeypatch.setattr(_distribution, "install_from_source", install)
    receipts = _Receipts()
    invocation = _invocation(tmp_path, receipts=receipts)

    result = invocation.invoke(BrainUpgradeRequest(scope=ALL, **QUIET))

    assert result.status == "ok", result
    assert installs == [{"first": "0.76.0", "second": "0.76.3"}], "one refresh, before any Brain"
    assert _version(first) == _version(second) == CORE_VERSION
    payload = result.result
    assert payload.vault_root is None and payload.new_version == CORE_VERSION
    assert {name: (step.status, step.message) for name, step in _brains(payload).items()} == {
        "first": (LifecycleStatus.CHANGED, f"upgraded from Brain Core 0.76.0 to {CORE_VERSION}."),
        "second": (LifecycleStatus.CHANGED, f"upgraded from Brain Core 0.76.3 to {CORE_VERSION}."),
    }, "a Brain already at the target is not in the run"
    assert _retries(payload) == {}
    # Each Brain's own steps follow under its ID.
    assert any(step.name == "first:router_compile" for step in payload.post_commit_reconciliation)
    assert payload.preflight.registry_complete is True
    assert payload.preflight.selected_brain_ids == ("first", "second")
    assert payload.cli_distribution_fingerprint == "sha256:abc"
    assert payload.post_commit_reconciliation[0] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.CHANGED, "Did refresh the shared Brain CLI, which bundles an older Brain Core.")
    subjects = [effect.subject for effect in result.committed_effects]
    assert subjects[:2] == [f"file:{invocation._context.cli_binary}",
                            f"directory:{(tmp_path / 'lib/brain-cli/new').resolve()}"]
    assert f"upgrade:{first}" in subjects and f"upgrade:{second}" in subjects
    # The refresh and each Brain ran under their own invocation identities, with their own receipts.
    references = [receipt.reference.invocation_id for receipt in receipts.values]
    assert len(set(references)) == 4 and references[0] == "inv-lifecycle-cli-refresh"
    assert references[-1] == "inv-lifecycle"
    assert all(receipt.state is ReceiptState.COMMITTED for receipt in receipts.values)


def test_a_failed_refresh_upgrades_no_brain(tmp_path, monkeypatch):
    import _distribution

    first = _brain(tmp_path, "first", "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    seen = _fake_per_vault(monkeypatch, _commits)

    for verified in (True, False):
        def failed(*_args, verified=verified, **_kwargs):
            raise _distribution.DistributionInstallError(
                "CLI distribution install failed: disk full", rollback_verified=verified,
                recovery_paths=() if verified else (tmp_path / "lib/brain-cli/new",))

        monkeypatch.setattr(_distribution, "install_from_source", failed)

        result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

        assert result.status == "error", result
        assert result.effects == ("none" if verified else "unknown")
        assert result.error.message.startswith("The shared Brain CLI refresh failed, so no Brain was upgraded")
        assert "disk full" in result.error.message
        assert seen == [] and _version(first) == "0.76.0"


def test_a_brain_that_rolls_back_leaves_the_refreshed_cli_and_the_others_upgrade(tmp_path, monkeypatch, fake_home):
    """Through the real Core and a real CLI install: one Brain's failed commit rolls back only that Brain."""
    import _distribution

    first = _real_brain(tmp_path, "first", "0.76.0")
    below = _real_brain(tmp_path, "below", "0.75.0")
    third = _real_brain(tmp_path, "third", "0.76.2")
    _registry_rows(monkeypatch, tmp_path, ("below", below), ("first", first), ("third", third))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    real_probe = _distribution.probe_cli
    # A CLI from before floor enforcement: this refresh raises the floor over "below", which is in the run.
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    before = _core_bytes(below)
    real_commit = _distribution.distribution_cutover_commit

    def commit(installed):
        if commit.failing:
            commit.failing = False
            raise _distribution.DistributionInstallError("commit step failed: injected", rollback_verified=True)
        return real_commit(installed)

    commit.failing = True  # Brains run in registry order, so "below" commits first.
    monkeypatch.setattr(_distribution, "distribution_cutover_commit", commit)
    invocation = _invocation(tmp_path)
    binary = invocation._context.cli_binary

    result = invocation.invoke(BrainUpgradeRequest(scope=ALL, **QUIET))

    assert result.status == "partial", result
    progress = result.error.details.progress
    outcomes = _brains(progress)
    assert {name: step.message.split(" ", 1)[0] for name, step in outcomes.items()} == {
        "below": "failed", "first": "upgraded", "third": "upgraded"}
    assert outcomes["below"].status is LifecycleStatus.NOOP, "a failed Brain changed nothing"
    assert result.error.details.brains == (
        BrainRunRecord("below", BrainRunOutcome.FAILED, True), BrainRunRecord("first", BrainRunOutcome.UPGRADED),
        BrainRunRecord("third", BrainRunOutcome.UPGRADED))
    assert _core_bytes(below) == before, "the failed Brain rolled back"
    assert _version(first) == _version(third) == CORE_VERSION
    # The refresh stays: the installed CLI is the source distribution.
    report = subprocess.run([str(binary), "version", "--json"], capture_output=True, text=True, timeout=60)
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout)["result"]["distributed_with_core_version"] == CORE_VERSION
    assert f"file:{binary}" in [effect.subject for effect in result.committed_effects]
    # The failed Brain is named recovery-only with its retry command, in the result and its message.
    retries = _retries(progress)
    assert set(retries) == {"below"}, "only the Brain that did not upgrade names a retry"
    failed = retries["below"]
    assert failed.reason == "recovery_only" and "injected" in failed.message
    assert "It is recovery-only until upgraded." in failed.message
    retry_text = shlex.join(failed.command)
    assert failed.command == ("brain", "upgrade", "--brain", "below", "--request-json", json.dumps(
        {"definition_sync": "disable", "dependency_sync": "disable", "source_root": str(REPO_ROOT)},
        separators=(",", ":"), sort_keys=True))
    assert outcomes["below"].message.endswith(f"Retry with: {retry_text}")
    assert f"below: {outcomes['below'].message}" in result.error.message

    # The retry, as named, upgrades that Brain alone with no acknowledgement: the refreshed CLI now answers
    # the probe itself, current and enforcing the floor.
    monkeypatch.setattr(_distribution, "probe_cli", real_probe)
    argv = list(failed.command)
    assert argv[:4] == ["brain", "upgrade", "--brain", "below"]
    fields = json.loads(argv[argv.index("--request-json") + 1])
    retried = _invocation(tmp_path, vault=below).invoke(BrainUpgradeRequest(
        source_root=Path(fields.pop("source_root")),
        **{name: UpgradePolicy(value) for name, value in fields.items()}))

    assert retried.status == "ok", retried
    assert _version(below) == CORE_VERSION
    assert retried.result.post_commit_reconciliation[-1].message == "The shared Brain CLI is current and was preserved."


def test_below_floor_brains_in_the_run_need_no_acknowledgement_but_one_outside_it_still_does(tmp_path, monkeypatch):
    selected = _brain(tmp_path, "selected", "0.76.0")
    old = _brain(tmp_path, "old", "0.75.0")
    _registry_rows(monkeypatch, tmp_path, ("old", old), ("selected", selected))
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    seen = _fake_per_vault(monkeypatch, _commits)

    single = _invocation(tmp_path, vault=selected).invoke(BrainUpgradeRequest())

    assert single.status == "error" and single.effects == "none", single
    assert "old (Core 0.75.0): brain upgrade --brain old" in single.error.message
    assert f"every registered Brain below Brain Core {CORE_VERSION} at once with: brain upgrade --all" \
           in single.error.message
    assert "(a CLI that predates --all: brain upgrade --request-json '{\"scope\":\"all\"}')" in single.error.message
    assert calls == [] and _version(selected) == "0.76.0"
    seen.clear()

    every = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert every.status == "ok", every
    assert calls != [] and set(seen) == {old, selected}
    assert every.result.preflight.floor_raised is True
    assert every.result.preflight.affected_brain_ids == (), "no Brain is left below the floor unacknowledged"
    assert _version(old) == _version(selected) == CORE_VERSION


def test_stale_rows_warn_unless_the_refresh_raises_the_floor(tmp_path, monkeypatch):
    first = _brain(tmp_path, "first", "0.76.0")
    gone = (tmp_path / "gone").resolve()
    _registry_rows(monkeypatch, tmp_path, ("first", first), ("gone", gone))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _fake_per_vault(monkeypatch, _commits)

    # The installed CLI enforces this floor already: the stale row is a warning naming its fix.
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    warned = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert warned.status == "ok", warned
    assert any(warning.message.startswith("Registry entry gone:") and "remove-stale" in warning.message
               for warning in warned.warnings)
    assert _version(first) == CORE_VERSION

    # A floor-raising refresh refuses before any change until the row is excluded.
    (first / ".brain-core" / "VERSION").write_text("0.76.0\n")
    calls.clear()
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    refused = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert refused.status == "error" and refused.effects == "none", refused
    assert "require explicit exclusion" in refused.error.message and "gone" in refused.error.message
    assert calls == [] and _version(first) == "0.76.0"

    excluded = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL, excluded_stale_brain_ids=("gone",)))

    assert excluded.status == "ok", excluded
    assert len(calls) == 1 and _version(first) == CORE_VERSION


def test_a_dry_run_plans_the_refresh_and_every_brain_and_changes_nothing(tmp_path, monkeypatch, fake_home):
    first = _real_brain(tmp_path, "first", "0.76.0")
    second = _real_brain(tmp_path, "second", "0.75.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first), ("second", second))
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)
    before = {vault: _core_bytes(vault) for vault in (first, second)}

    result = _invocation(tmp_path, dry_run=True).invoke(BrainUpgradeRequest(scope=ALL, **QUIET))

    assert result.status == "ok", result
    assert calls == [] and result.committed_effects == ()
    assert {vault: _core_bytes(vault) for vault in (first, second)} == before
    payload = result.result
    assert payload.status is LifecycleStatus.PLANNED
    assert {name: step.status for name, step in _brains(payload).items()} == {
        "first": LifecycleStatus.PLANNED, "second": LifecycleStatus.PLANNED}
    assert payload.post_commit_reconciliation[0] == lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.PLANNED, "Would refresh the shared Brain CLI, which bundles an older Brain Core.")
    # Each Brain is previewed beside the refreshed CLI, which no longer changes: only the run reports it.
    assert [step.name for step in payload.post_commit_reconciliation].count("shared_cli") == 1
    assert not any(step.name.endswith(":shared_cli") for step in payload.post_commit_reconciliation)


def test_a_kept_cli_leaves_a_newer_brain_out_of_the_run_but_a_refresh_refuses_over_it(tmp_path, monkeypatch):
    first = _brain(tmp_path, "first", "0.76.0")
    newer = _brain(tmp_path, "newer", "9.0.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first), ("newer", newer))
    calls = _record_cli_install(monkeypatch, tmp_path)
    seen = _fake_per_vault(monkeypatch, _commits)

    _probe_reports(monkeypatch, _installed_cli(CORE_VERSION))
    kept = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert kept.status == "ok", kept
    assert list(_brains(kept.result)) == ["first"] and seen == [first]
    assert kept.result.preflight.registry_complete is True
    assert kept.result.post_commit_reconciliation[0].message == "The shared Brain CLI is current and was preserved."
    assert calls == []

    (first / ".brain-core" / "VERSION").write_text("0.76.0\n")
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    refused = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert refused.status == "error" and refused.effects == "none", refused
    assert "newer than this CLI distribution" in refused.error.message
    assert calls == [] and _version(first) == "0.76.0"


def test_a_skipped_cli_still_finds_the_run_and_reports_what_it_leaves(tmp_path, monkeypatch):
    first = _brain(tmp_path, "first", "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)
    _fake_per_vault(monkeypatch, _commits)

    result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL, skip_cli=True))

    assert result.status == "ok", result
    assert calls == [] and _version(first) == CORE_VERSION
    assert any("was not refreshed" in warning.message for warning in result.warnings)
    assert _brains(result.result)["first"].status is LifecycleStatus.CHANGED


def test_a_brain_whose_upgrade_raises_makes_the_run_unknown_and_every_known_part_keeps_its_receipt(
    tmp_path, monkeypatch,
):
    first = _brain(tmp_path, "first", "0.76.0")
    second = _brain(tmp_path, "second", "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first), ("second", second))
    _probe_reports(monkeypatch, _installed_cli("0.76.0"))
    calls = _record_cli_install(monkeypatch, tmp_path)

    def result_for(vault, kwargs):
        if vault == first:
            raise RuntimeError("upgrader crashed")
        return _commits(vault, kwargs)

    _fake_per_vault(monkeypatch, result_for)
    receipts = _Receipts()

    result = _invocation(tmp_path, receipts=receipts).invoke(BrainUpgradeRequest(scope=ALL))

    # Another Brain and the refresh committed, yet one Brain may have changed: the run's outcome is unknown.
    assert result.status == "error" and result.effects == "unknown", result
    assert result.error.code is ErrorCode.COMMAND_OUTCOME_UNKNOWN
    assert len(calls) == 1 and _version(second) == CORE_VERSION
    recorded = {receipt.reference.invocation_id: receipt for receipt in receipts.values}
    assert recorded["inv-lifecycle"].state is ReceiptState.UNKNOWN
    refresh = recorded["inv-lifecycle-cli-refresh"]
    assert refresh.state is ReceiptState.COMMITTED and refresh.committed_effects[0].subject.startswith("file:")
    states = {identity: receipt.state for identity, receipt in recorded.items()
              if identity.startswith("inv-lifecycle-upgrade-")}
    assert sorted(state.value for state in states.values()) == ["committed", "unknown"]
    (unknown,) = [identity for identity, state in states.items() if state is ReceiptState.UNKNOWN]
    message = result.error.message
    assert "unknown: first" in message and "upgraded: second" in message
    assert "refresh committed (receipt: invocation inv-lifecycle-cli-refresh)" in message
    assert f"Inspect its recorded outcome (invocation {unknown}) first." in message
    assert f"first: invocation {unknown}" in message


def test_every_brain_failing_with_no_effect_is_a_no_effect_conflict_listing_each(tmp_path, monkeypatch):
    first = _brain(tmp_path, "first", "0.76.0")
    second = _brain(tmp_path, "second", "0.75.0")
    _registry_rows(monkeypatch, tmp_path, ("first", first), ("second", second))
    _probe_reports(monkeypatch, _installed_cli(CORE_VERSION))
    _fake_per_vault(monkeypatch, lambda vault, kwargs: {
        "status": "error", "rollback_verified": True, "message": f"Brain upgrade was rolled back: {vault.name}"})

    result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert result.status == "error" and result.effects == "none", result
    assert result.error.code is ErrorCode.CONFLICT
    assert result.error.details.brains == (BrainRunRecord("first", BrainRunOutcome.FAILED),
                                           BrainRunRecord("second", BrainRunOutcome.FAILED, True))
    assert set(_retries(result.error.details.progress)) == {"first", "second"}
    assert result.error.message.startswith("0 of 2 Brains below Brain Core")


def test_a_brain_committed_with_reconciliation_left_names_its_next_step_not_a_reupgrade(tmp_path, monkeypatch):
    """A Brain named brain cannot collide with the run's own keys."""
    brain = _brain(tmp_path, "brain", "0.76.0")
    other = _brain(tmp_path, "other", "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("brain", brain), ("other", other))
    _probe_reports(monkeypatch, _installed_cli(CORE_VERSION))

    def result_for(vault, kwargs):
        if vault == brain:
            committed = _commits(vault, kwargs)
            return {**committed, "status": "partial",
                    "router_compile": {"outcome": "error", "message": "router compile failed"}}
        return _commits(vault, kwargs)

    _fake_per_vault(monkeypatch, result_for)

    result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert result.status == "partial", result
    progress = result.error.details.progress
    assert result.error.details.brains == (BrainRunRecord("brain", BrainRunOutcome.PARTIAL),
                                           BrainRunRecord("other", BrainRunOutcome.UPGRADED))
    assert set(_brains(progress)) == {"brain", "other"}
    assert _retries(progress) == {}, "a committed Brain is not upgraded again"
    (reconcile,) = [item for item in progress.followups if item.id == "reconcile_upgrade:brain"]
    assert reconcile.reason == "needs_reconciliation"
    assert reconcile.command == ("brain", "runtime", "refresh-router", "--brain", "brain")
    assert "Next: brain runtime refresh-router --brain brain" in result.error.message
    assert "recovery-only" not in reconcile.message


def test_brain_upgrade_describe_fits_the_discovery_budget(monkeypatch, capsys):
    from _local_cli import main

    monkeypatch.setenv("BRAIN_CLI_BUNDLE", str(REPO_ROOT))
    monkeypatch.setenv("BRAIN_CLI_BINARY", str(REPO_ROOT / "cli" / "brain"))
    monkeypatch.setenv("BRAIN_CLI_DISTRIBUTION_ROOT", str(REPO_ROOT))
    measured = []
    bound = main._bound_discovery

    def measure(payload, *args):
        measured.append(main._discovery_fits(payload))
        return bound(payload, *args)

    monkeypatch.setattr(main, "_bound_discovery", measure)

    assert main.run(["command", "describe", "brain.upgrade", "--owner", "launcher", "--json"]) == 0
    described = json.loads(capsys.readouterr().out)
    assert measured == [True], "the description fits before any bounding"
    assert described["payload"]["summary"] == "Upgrade one Brain, or every registered Brain below the target."


def test_a_run_with_no_brain_below_the_target_upgrades_none(tmp_path, monkeypatch):
    current = _brain(tmp_path, "current", CORE_VERSION)
    _registry_rows(monkeypatch, tmp_path, ("current", current))
    _probe_reports(monkeypatch, _installed_cli(CORE_VERSION))
    seen = _fake_per_vault(monkeypatch, _commits)

    result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert result.status == "ok", result
    assert result.result.status is LifecycleStatus.NOOP and seen == [] and _brains(result.result) == {}
    assert result.result.post_commit_reconciliation == (lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.NOOP, "The shared Brain CLI is current and was preserved."),)


def test_a_run_with_no_brain_below_the_target_reports_the_refresh_it_did_not_install(tmp_path, monkeypatch):
    current = _brain(tmp_path, "current", CORE_VERSION)
    gone = (tmp_path / "gone").resolve()
    _registry_rows(monkeypatch, tmp_path, ("current", current), ("gone", gone))
    # A CLI behind the target whose refresh would raise the floor: nothing refuses, since nothing is upgraded.
    _probe_reports(monkeypatch, _installed_cli("0.76.0", floor=None))
    calls = _record_cli_install(monkeypatch, tmp_path)

    result = _invocation(tmp_path).invoke(BrainUpgradeRequest(scope=ALL))

    assert result.status == "ok", result
    assert calls == [] and result.committed_effects == ()
    assert result.result.post_commit_reconciliation == (lifecycle.LifecycleStep(
        "shared_cli", LifecycleStatus.NOOP, "Brain Core is already current, so the shared Brain CLI was not refreshed."),)
    messages = [warning.message for warning in result.warnings]
    assert any(message.startswith("Registry entry gone:") for message in messages)
    (fix,) = [message for message in messages if "needs a refresh" in message]
    assert "brain upgrade --brain current --request-json" in fix and '"force":true' in fix


def test_the_approval_transition_covers_every_brain_the_run_moves(tmp_path):
    from dataclasses import replace

    from _launcher.approval_lifecycle import _future

    below = _brain(tmp_path, "below", "0.75.0")
    current = _brain(tmp_path, "current", CORE_VERSION)
    newer = _brain(tmp_path, "newer", "9.0.0")
    context = replace(_invocation(tmp_path)._context, current_vault=None)

    roots, overrides = _future(context, BrainUpgradeRequest(scope=ALL), "version", (below, current, newer))

    assert roots == tuple(sorted((below, current, newer), key=str))
    assert overrides == {below: REPO_ROOT.resolve() / "src/brain-core"}
    with pytest.raises(ValueError, match="checked install/upgrade distribution"):
        _future(context, BrainUpgradeRequest(), "version", (below,))


def test_the_scope_is_closed_and_a_run_has_no_single_vault():
    with pytest.raises(ValueError, match="selected or all"):
        BrainUpgradeRequest(scope="all")
    from _launcher.projection import request_schema, resolve_request, result_schema

    assert request_schema(BrainUpgradeRequest)["properties"]["scope"]["enum"] == ["selected", "all"]
    assert resolve_request(BrainUpgradeRequest, {"scope": "all"}).scope is ALL
    schema = result_schema(lifecycle.BrainUpgradePayload)
    assert schema["properties"]["vault_root"]["type"] == ["string", "null"]


def test_a_dry_run_names_each_brains_previewed_follow_up_without_failing_its_turn(tmp_path, monkeypatch):
    """The real run would commit that Brain and leave follow-up, so its preview is planned, not failed."""
    from _local_cli.main import _parse_common

    blocked = _brain(tmp_path, "blocked", "0.76.0")
    other = _brain(tmp_path, "other", "0.76.0")
    _registry_rows(monkeypatch, tmp_path, ("blocked", blocked), ("other", other))
    _probe_reports(monkeypatch, _installed_cli(CORE_VERSION))
    refused = {"path": "/folder", "guidance": "hub_missing: create the workspace hub", "reason": "hub_missing",
               "command": "brain workspace create --brain blocked --request-json '{\"key\":\"shared\"}'"}

    def result_for(vault, kwargs):
        planned = _commits(vault, kwargs)
        if vault == blocked:
            planned["workspace_upgrade"] = {"outcome": "partial", "message": "follow-up",
                                            "refused": [refused], "refused_count": 1, "coverage": []}
        return planned

    _fake_per_vault(monkeypatch, result_for)

    result = _invocation(tmp_path, dry_run=True).invoke(BrainUpgradeRequest(scope=ALL, **QUIET))

    assert result.status == "ok", result
    payload = result.result
    assert {name: step.status for name, step in _brains(payload).items()} == {
        "blocked": LifecycleStatus.PLANNED, "other": LifecycleStatus.PLANNED}
    followups = {item.id: item for item in payload.followups}
    assert followups["blocked:workspace_folder:1"].message == "blocked: /folder: hub_missing: create the workspace hub"
    rerun = followups["blocked:rerun_upgrade_preview"].command
    assert shlex.split(shlex.join(rerun)) == list(rerun)
    common, words = _parse_common(list(rerun[1:]))
    assert (words, common.dry_run, common.brain_id) == (["upgrade"], True, "blocked")
    assert json.loads(common.request_json) == {"source_root": str(REPO_ROOT), "definition_sync": "disable",
                                               "dependency_sync": "disable"}
    assert not any(item.id.startswith("other:") for item in payload.followups)
    assert any(item.message.startswith("blocked: Upgrade preview") for item in result.warnings)
