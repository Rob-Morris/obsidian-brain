"""Shared actual TLS/resource/read/no-grant-denial evidence for explicit setup/check."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
from contextlib import contextmanager, ExitStack

from _application.projection import canonical_wire_value
from _application.registry import current_application_catalogue, current_request_resolver
from _bootstrap.application_envelope import validate_application_envelope
from _bootstrap.async_ownership import join_owned
from brain_connection import RemoteClient
from brain_connection._client import ClientFailure
from brain_connection._protocol import ResultResponse
from brain_connection._transport import ConnectionFailure
from .remote_contracts import command_contract


class ReadinessFailure(RuntimeError):
    """Closed facts only; a failed check cannot manufacture readiness or no effects."""
    def __init__(self, code, *, unknown=False, close_state='unconfirmed'):
        self.code, self.unknown, self.close_state = code, unknown, close_state
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ReadinessObservation:
    tls_resource_verified: bool
    authenticated_surface: str
    read_verified: bool
    no_grant_denial_verified: bool
    close_state: str


def connection_failure_code(failure):
    if failure.code == 'tls' and failure.tls_reason in {'trust', 'hostname', 'expired', 'not_yet_valid'}:
        return 'tls_' + failure.tls_reason
    return failure.code if failure.code in {
        'tls', 'resource_mismatch', 'authentication', 'permission', 'protocol'} else 'transport'


def _prepared(command_id, arguments):
    catalogue = current_application_catalogue()
    request = current_request_resolver().resolve(command_id, arguments)
    return command_contract(catalogue.resolve(request)), canonical_wire_value(request)


def _checked(response, contract):
    if not isinstance(response, ResultResponse):
        raise ReadinessFailure('transport', unknown=True)
    try:
        validate_application_envelope(response.envelope, contract.command_id, response.exit_code,
            command_version=contract.command_version, is_error=response.is_error)
    except RuntimeError:
        raise ReadinessFailure('protocol', unknown=True) from None
    return response.envelope


async def verify_readiness(profile, credential, records, *, verify_no_grant_denial=True,
                           on_open=None, effects=None):
    """Verify with one fresh disposable owner and current credential authority.

    The 180-second admission deadline stops further check calls. Real client
    HTTP operations retain their own deadlines and ownership; cleanup joins
    those operations and may outlast this deadline. No service worker/process
    is cancelled or killed, and incomplete cleanup never reports readiness.
    """
    if type(verify_no_grant_denial) is not bool:
        raise TypeError('Choose whether the actual no-grant denial is required')
    effects = [] if effects is None else effects
    task = asyncio.create_task(_verify(profile, credential, records,
        verify_no_grant_denial=verify_no_grant_denial, on_open=on_open, effects=effects))
    return await join_owned(task)


async def _verify(profile, credential, records, *, verify_no_grant_denial, on_open, effects):
    client = RemoteClient(profile, credential, records)
    opened, failure, close_state = False, None, 'not_open'
    read_verified = denial_verified = False
    deadline = asyncio.get_running_loop().time() + 180
    async def call_before_deadline(factory):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        actual = asyncio.create_task(factory())
        try:
            async with asyncio.timeout_at(deadline):
                return await asyncio.shield(actual)
        except (TimeoutError, asyncio.CancelledError):
            # Finish this actual client operation before CLOSE. In particular,
            # a late OPEN must publish its known owner before cleanup tries it.
            await join_owned(actual)
            raise
    try:
        read_contract, read_args = _prepared('vault.read-config', {})
        opened = True
        await call_before_deadline(client.open)
        effects.extend(('remote-check-owner', 'connection-recovery'))
        if on_open is not None:
            on_open()
        envelope = _checked(await call_before_deadline(lambda: client.invoke(read_contract, read_args)), read_contract)
        if envelope['status'] != 'ok':
            raise ReadinessFailure('read_denied')
        read_verified = True
        if verify_no_grant_denial:
            reduce_contract, reduce_args = _prepared('access.reduce', {'reduction': {
                'kind': 'commands', 'commands': ['vault.read-config']}})
            reduced = _checked(await call_before_deadline(lambda: client.invoke(reduce_contract, reduce_args)), reduce_contract)
            if reduced['status'] != 'ok':
                raise ReadinessFailure('denial_unverified')
            effects.append('remote-check-authorisation-reduced')
            denied = _checked(await call_before_deadline(lambda: client.invoke(read_contract, read_args)), read_contract)
            if (denied['status'] != 'error' or denied.get('error', {}).get('code') not in {
                    'authorisation_required', 'authority_denied'}):
                raise ReadinessFailure('denial_unverified')
            details = denied['error'].get('details')
            if not isinstance(details, dict) or details.get('boundary') not in {'authorisation', 'policy'}:
                raise ReadinessFailure('denial_unverified')
            denial_verified = True
    except BaseException as error:
        failure = error
        if (isinstance(error, ConnectionFailure) and not error.outcome_unknown
                and error.code in {'authentication', 'permission', 'resource_mismatch'}
                and client.owner_record is None):
            # This verified refusal preceded an accepted OPEN/business operation.
            # Lost responses still require the conservative OPEN cleanup path.
            opened = False
    finally:
        async def finish():
            nonlocal close_state
            try:
                if opened:
                    try:
                        close_state = (await client.close_owner()).state
                    except (ClientFailure, ConnectionFailure):
                        close_state = 'unconfirmed'
            finally:
                await client.aclose()
        await join_owned(asyncio.create_task(finish()))
    if failure is not None:
        if isinstance(failure, ReadinessFailure):
            raise ReadinessFailure(failure.code, unknown=failure.unknown, close_state=close_state) from None
        if isinstance(failure, ConnectionFailure):
            raise ReadinessFailure(connection_failure_code(failure),
                unknown=failure.outcome_unknown or (opened and not client.owner_record), close_state=close_state) from None
        if isinstance(failure, ClientFailure):
            raise ReadinessFailure('transport', unknown=failure.outcome_unknown or not client.owner_record,
                close_state=close_state) from None
        if isinstance(failure, TimeoutError):
            raise ReadinessFailure('readiness_timeout', unknown=opened, close_state=close_state) from None
        raise failure
    if close_state != 'closed':
        raise ReadinessFailure('close_unconfirmed', close_state=close_state)
    return ReadinessObservation(True, credential.surface.value, read_verified, denial_verified, close_state)


class InstalledConnectionStartup:
    """Admitted private inputs; release coordination only after real OPEN publication."""
    def __init__(self, profile, credential, records, release):
        self.profile, self.credential, self.records = profile, credential, records
        self._release = release

    def opened(self):
        self._release()


@contextmanager
def installed_connection_startup(reference, surface, *, expected_fingerprint=None):
    """Share startup custody for installed-client and local-host readiness checks.

    Optional trust/private-record imports occur only in this managed call, never
    during bare bootstrap import. A failed OPEN retains exclusion through the
    caller's real cleanup; a successful one releases before business requests.
    """
    from _bootstrap.connection_lifetime import connection_lifecycle_lock
    from _bootstrap.connection_installation import load_installed_profile
    from brain_connection import read_credential
    from brain_connection._recovery_records import RecoveryRecords
    with ExitStack() as startup:
        startup.enter_context(connection_lifecycle_lock(reference))
        profile = load_installed_profile(reference, expected_fingerprint=expected_fingerprint)
        credential = read_credential(reference.credential_path(surface),
            resource_id=profile.resource_id, surface=surface)
        records = RecoveryRecords(reference.recovery_directory)
        yield InstalledConnectionStartup(profile, credential, records, startup.close)
