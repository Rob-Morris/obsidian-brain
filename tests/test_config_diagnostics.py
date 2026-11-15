"""Invocation-owned configuration diagnostics preserve legacy merge behaviour."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
import warnings

import pytest

import config


def sources():
    return (
        {"branch_guard": {}, "vault": {"profiles": {}}, "defaults": {}},
        {"branch_guard": {}, "vault": {"profiles": {"bad": {"allow": ["draft.unknown"]}},
         "operators": [{"id": "alice", "profile": "missing"}]},
         "defaults": {"default_profile": "missing"}},
        {"vault": {"ignored": True}},
    )


def test_owned_diagnostics_keep_legacy_messages_order_and_merge(monkeypatch):
    with pytest.warns(UserWarning) as emitted:
        legacy = config.merge_config_sources(*sources())
    expected = tuple(str(item.message) for item in emitted)
    assert len(expected) == 6
    assert expected[0].startswith("config: shipped defaults contains 'branch_guard'")
    assert expected[1].startswith("config: .brain/config.yaml contains 'branch_guard'")
    assert expected[2].startswith("config: local config contains 'vault'")
    assert expected[3:] == (
        "config: profile 'bad' references unknown tool 'draft.unknown'",
        "config: operator 'alice' references unknown profile 'missing'",
        "config: default_profile 'missing' does not exist in profiles",
    )
    def forbidden(*_args, **_kwargs):
        pytest.fail("owned diagnostics emitted a process warning")
    monkeypatch.setattr(warnings, "warn", forbidden)
    merged, diagnostics = config.merge_config_sources_with_diagnostics(*sources())
    assert merged == legacy
    assert diagnostics == expected


def diagnostics_during_another_threads_warning(monkeypatch, merge):
    entered, release = Event(), Event()
    validate = config._validate_config
    def paused(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("test did not release validation")
        return validate(*args, **kwargs)
    monkeypatch.setattr(config, "_validate_config", paused)
    # Establish the host sink first. A nested capture around warn() would mask
    # a worker's process-global warning theft on Python 3.12.
    with warnings.catch_warnings(record=True) as ambient:
        warnings.simplefilter("always")
        with ThreadPoolExecutor(max_workers=1) as workers:
            result = workers.submit(merge, *sources())
            try:
                assert entered.wait(3)
                warnings.warn("unrelated private diagnostic")
            finally:
                release.set()
            _merged, diagnostics = result.result(timeout=3)
    return tuple(str(item.message) for item in ambient), diagnostics


def assert_owned_warning_isolation(ambient, diagnostics):
    assert ambient == ("unrelated private diagnostic",)
    assert len(diagnostics) == 6
    assert all("unrelated private diagnostic" not in item for item in diagnostics)


def test_owned_diagnostics_do_not_capture_another_threads_warning(monkeypatch):
    observed = diagnostics_during_another_threads_warning(
        monkeypatch, config.merge_config_sources_with_diagnostics)
    assert_owned_warning_isolation(*observed)


def test_warning_isolation_oracle_rejects_worker_process_capture(monkeypatch):
    owned_merge = config.merge_config_sources_with_diagnostics
    def steals_other_warning(*args, **kwargs):
        with warnings.catch_warnings(record=True) as stolen:
            warnings.simplefilter("always")
            merged, diagnostics = owned_merge(*args, **kwargs)
        return merged, (*diagnostics, *(str(item.message) for item in stolen))
    ambient, diagnostics = diagnostics_during_another_threads_warning(monkeypatch, steals_other_warning)
    assert ambient == ()
    assert len(diagnostics) == 7
    assert diagnostics[-1] == "unrelated private diagnostic"
    with pytest.raises(AssertionError):
        assert_owned_warning_isolation(ambient, diagnostics)


def test_owned_and_legacy_merge_refuse_the_same_malformed_zone():
    for merge in (config.merge_config_sources, config.merge_config_sources_with_diagnostics):
        with pytest.raises(config.ConfigError, match="'vault' must be a mapping"):
            merge({}, {"vault": []}, {})


def test_legacy_warning_error_policy_remains_effective_without_affecting_owned_diagnostics():
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        with pytest.raises(UserWarning, match="config: shipped defaults contains 'branch_guard'"):
            config.merge_config_sources(*sources())
        _merged, diagnostics = config.merge_config_sources_with_diagnostics(*sources())
    assert len(diagnostics) == 6


def test_owned_fixed_paths_reuse_legacy_read_order_and_errors(monkeypatch):
    paths = ("template", "shared", "local")
    documents = dict(zip(paths, sources()))
    read = []
    def load(path):
        read.append(path)
        return documents[path]
    monkeypatch.setattr(config, "_read_yaml", load)
    with pytest.warns(UserWarning):
        legacy = config.load_config_from_paths(paths)
    assert read == list(paths)
    read.clear()
    merged, diagnostics = config.load_config_from_paths_with_diagnostics(paths)
    assert merged == legacy and len(diagnostics) == 6
    assert read == list(paths)
    def malformed(path):
        if path == "shared":
            raise config.ConfigError("malformed source sentinel")
        return {}
    monkeypatch.setattr(config, "_read_yaml", malformed)
    for load in (config.load_config_from_paths, config.load_config_from_paths_with_diagnostics):
        with pytest.raises(config.ConfigError, match="malformed source sentinel"):
            load(paths)
