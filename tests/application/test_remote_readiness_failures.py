"""Known fresh OPEN refusals stay distinct from missing or untrusted responses."""

import asyncio
from types import SimpleNamespace

import pytest

from _command_interface import remote_readiness as readiness
from brain_connection._client import ClientFailure
from brain_connection._transport import ConnectionFailure


@pytest.mark.parametrize('code,uncertain,expected_unknown,cleanup', [
    ('authentication', False, False, False),
    ('permission', False, False, False),
    ('resource_mismatch', False, False, False),
    ('authentication', True, True, True),
    ('transport', False, True, True),
    ('http', False, True, True),
    ('protocol', False, True, True),
])
def test_fresh_open_failure_keeps_verified_refusal_and_unknown_cleanup_distinct(
        monkeypatch, code, uncertain, expected_unknown, cleanup):
    observations = []

    class Client:
        owner_record = None

        def __init__(self, *_args):
            pass

        async def open(self):
            observations.append('open')
            raise ConnectionFailure(code, 'untrusted diagnostic must not escape', outcome_unknown=uncertain)

        async def close_owner(self):
            observations.append('close')
            raise ClientFailure('closed')

        async def aclose(self):
            observations.append('dispose')

    monkeypatch.setattr(readiness, 'RemoteClient', Client)
    monkeypatch.setattr(readiness, '_prepared', lambda *_args: (None, {}))

    async def run():
        with pytest.raises(readiness.ReadinessFailure) as caught:
            await readiness.verify_readiness(None, SimpleNamespace(surface=None), None)
        assert caught.value.unknown is expected_unknown
        assert caught.value.close_state == ('unconfirmed' if cleanup else 'not_open')
        assert 'untrusted diagnostic' not in str(caught.value)

    asyncio.run(run())
    assert observations == (['open', 'close', 'dispose'] if cleanup else ['open', 'dispose'])


@pytest.mark.parametrize('phase', ['malformed-open', 'publication', 'invocation'])
def test_accepted_or_unconfirmed_open_preserves_uncertainty_even_after_cleanup(monkeypatch, phase):
    observations, effects = [], []

    class Client:
        owner_record = None

        def __init__(self, *_args):
            pass

        async def open(self):
            observations.append('open')
            if phase != 'invocation':
                raise ClientFailure('protocol' if phase == 'malformed-open' else 'persistence')
            self.owner_record = SimpleNamespace()
            return self.owner_record

        async def invoke(self, *_args):
            observations.append('invoke')
            raise ConnectionFailure('authentication', 'private backend data', outcome_unknown=True)

        async def close_owner(self):
            observations.append('close')
            return SimpleNamespace(state='closed')

        async def aclose(self):
            observations.append('dispose')

    monkeypatch.setattr(readiness, 'RemoteClient', Client)
    monkeypatch.setattr(readiness, '_prepared', lambda *_args: (None, {}))

    async def run():
        with pytest.raises(readiness.ReadinessFailure) as caught:
            await readiness.verify_readiness(None, SimpleNamespace(surface=None), None, effects=effects)
        assert caught.value.unknown and caught.value.close_state == 'closed'
        assert caught.value.code == ('authentication' if phase == 'invocation' else 'transport')

    asyncio.run(run())
    assert observations == (['open', 'invoke', 'close', 'dispose'] if phase == 'invocation'
        else ['open', 'close', 'dispose'])
    assert effects == (['remote-check-owner', 'connection-recovery'] if phase == 'invocation' else [])
