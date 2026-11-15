"""Configuration inspection reports effective access sources without credential material."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from types import SimpleNamespace
import warnings

from _application.access_contracts import (
    AccessConfiguration, AccessConfigurationDiagnostic, InitialAuthorisationOverride,
)
from _application._response_budget import encoded_result_size
from _application.projection import canonical_result_envelope
from _application.vault.read_config import execute, VaultReadConfigRequest


def configuration():
    return AccessConfiguration(initial_mode='read-only', initial_commands=None,
        initial_source='local', overrides=(InitialAuthorisationOverride('artefact.create', True),),
        overrides_source='shared', request_policy='allowed', effective_request_policy='migration_required', request_policy_source='template',
        diagnostics=(AccessConfigurationDiagnostic('control_conflict', 'defaults.access.overrides',
            'shared', 'access.request is a control; remove its ordinary initial override'),),
        revision='sha256:' + 'a' * 64)


def context(tmp_path, monkeypatch, value):
    import config
    monkeypatch.setattr(config, 'load_config_with_diagnostics', lambda root: ({
        'vault': {'profiles': {'operator': {'allow': []}},
                  'operators': [{'id': 'private-registration', 'auth': {'hash': 'private-key-hash'}}]},
        'defaults': {'default_profile': 'operator', 'exclude': {'artefact_sync': []}},
    }, ('config: owned diagnostic',)))
    return SimpleNamespace(selected_brain=SimpleNamespace(vault_root=tmp_path),
                           access=SimpleNamespace(configuration=lambda: value))


def test_effective_setting_sources_and_actionable_conflicts_are_public(tmp_path, monkeypatch):
    value = configuration()
    result = execute(context(tmp_path, monkeypatch, value), VaultReadConfigRequest())
    assert result.result.access == value
    assert result.result.warnings == ('config: owned diagnostic',)
    envelope = canonical_result_envelope(result)
    assert envelope['result']['access']['initial_source'] == 'local'
    assert envelope['result']['access']['request_policy'] == 'allowed'
    assert envelope['result']['access']['request_policy_source'] == 'template'
    assert envelope['result']['access']['effective_request_policy'] == 'migration_required'
    assert envelope['result']['access']['diagnostics'][0]['source'] == 'shared'
    encoded = json.dumps(envelope)
    assert 'private-registration' not in encoded
    assert 'private-key-hash' not in encoded
    assert encoded_result_size(result) < 16000


def test_large_configuration_inspection_returns_complete_redacted_snapshot(tmp_path, monkeypatch):
    value = replace(configuration(), diagnostics=(AccessConfigurationDiagnostic(
        'control_conflict', 'vault.profiles', 'shared', 'Large configuration "é\\' * 2500),))
    ctx = context(tmp_path, monkeypatch, value)
    result = execute(ctx, VaultReadConfigRequest())
    assert result.status == 'ok'
    assert result.result.access == value
    envelope = canonical_result_envelope(result)
    assert envelope['result']['access']['diagnostics'][0]['message'] == value.diagnostics[0].message
    assert 'private-registration' not in json.dumps(envelope)
    assert 'private-key-hash' not in json.dumps(envelope)
    assert not hasattr(result.result, 'range')


def test_configuration_refresh_returns_new_complete_snapshot(tmp_path, monkeypatch):
    value = configuration()
    first = execute(context(tmp_path, monkeypatch, value), VaultReadConfigRequest())
    changed = replace(value, effective_request_policy='allowed', revision='sha256:' + 'b' * 64)
    result = execute(context(tmp_path, monkeypatch, changed), VaultReadConfigRequest())
    assert result.status == 'ok'
    assert first.result.access == value
    assert result.result.access == changed


def test_actual_config_inspection_does_not_capture_another_operations_warning(tmp_path, monkeypatch):
    import config

    local = tmp_path / '.brain/local'
    local.mkdir(parents=True)
    (local / 'config.yaml').write_text('vault:\n  ignored_local_key: true\n')
    ctx = SimpleNamespace(selected_brain=SimpleNamespace(vault_root=tmp_path),
        access=SimpleNamespace(configuration=configuration))
    entered, release = Event(), Event()
    validate = config._validate_config

    def paused(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError('test did not release configuration validation')
        return validate(*args, **kwargs)

    monkeypatch.setattr(config, '_validate_config', paused)
    # Establish the ambient sink before the worker so a nested host capture
    # cannot hide the process-global warning theft this test must detect.
    with warnings.catch_warnings(record=True) as ambient:
        warnings.simplefilter('always')
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(execute, ctx, VaultReadConfigRequest())
            try:
                assert entered.wait(3)
                warnings.warn('private message from another operation')
            finally:
                release.set()
            result = pending.result(timeout=3)

    assert result.status == 'ok'
    assert result.result.warnings == (
        "config: local config contains 'vault' keys which are ignored. The vault zone is shared-authoritative.",
    )
    assert tuple(str(item.message) for item in ambient) == ('private message from another operation',)
