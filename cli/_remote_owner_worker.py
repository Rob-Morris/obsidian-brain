"""managed ownerless LIST/RECLAIM against an installed fixed connection."""
from dataclasses import asdict
from _application.preparation import canonical_json, content_digest
from _bootstrap.connection_installation import load_installed_profile
from brain_connection import EntrySurface, read_credential
from brain_connection._protocol import (ConnectionOperation, OwnerScope, ListOwnersRequest,
    ReclaimOwnerRequest, OwnersListResponse, CloseResponse, decode_response, encode_object)
from brain_connection._transport import EndpointConnection, ConnectionFailure


async def owner_lifecycle(reference, request, *, dry_run, effects):
    from _connection_lifecycle_worker import LifecycleFailure, _connection_failure_code
    # Full installed profile/trust validation precedes the private credential read.
    profile = load_installed_profile(reference)
    credential = read_credential(reference.credential_path(EntrySurface.CLI),
        resource_id=profile.resource_id, surface=EntrySurface.CLI)
    scope = OwnerScope(request.scope)
    try:
        async with EndpointConnection(profile, credential) as connection:
            if request.COMMAND_ID == 'remote-owner.list':
                value = decode_response(ConnectionOperation.LIST_OWNERS, encode_object(
                    await connection.request(ConnectionOperation.LIST_OWNERS, ListOwnersRequest(scope).to_wire())))
                if not isinstance(value, OwnersListResponse) or value.scope is not scope:
                    raise LifecycleFailure('protocol')
                return {'connection_id': reference.connection_id, 'resource_id': profile.resource_id,
                    'scope': scope.value, 'owners': [asdict(owner) for owner in value.owners],
                    'opening_count': value.opening_count}
            if request.COMMAND_ID != 'remote-owner.revoke':
                raise LifecycleFailure('invalid_input')
            revision = content_digest(canonical_json({'schema': 'brain.remote-owner-revocation-plan/1',
                'connection_id': reference.connection_id, 'profile_fingerprint': profile.fingerprint,
                'resource_id': profile.resource_id, 'owner_id': request.owner_id, 'scope': scope.value}))
            if dry_run:
                # Verify current credential/scope without allocating a new consent owner.
                value = decode_response(ConnectionOperation.LIST_OWNERS, encode_object(
                    await connection.request(ConnectionOperation.LIST_OWNERS, ListOwnersRequest(scope).to_wire())))
                if not isinstance(value, OwnersListResponse) or value.scope is not scope:
                    raise LifecycleFailure('protocol')
                state = 'planned'
            else:
                if request.expected_revision != revision:
                    raise LifecycleFailure('invalid_input')
                try:
                    value = decode_response(ConnectionOperation.RECLAIM_OWNER, encode_object(
                        await connection.request(ConnectionOperation.RECLAIM_OWNER,
                            ReclaimOwnerRequest(request.owner_id, scope).to_wire())))
                except ConnectionFailure as error:
                    # Explicit admission refusals are precise. A lost response
                    # cannot prove that owner admission stayed open.
                    raise LifecycleFailure('owner_cleanup_unavailable', unknown=error.code not in {
                        'authentication', 'permission', 'unsupported_remote', 'resource_mismatch'}) from None
                except ValueError:
                    raise LifecycleFailure('protocol', unknown=True) from None
                if not isinstance(value, CloseResponse) or value.owner_id != request.owner_id:
                    raise LifecycleFailure('protocol', unknown=True)
                effects.append('remote-owner-reclamation')
                state = value.state
            return {'connection_id': reference.connection_id, 'resource_id': profile.resource_id,
                'owner_id': request.owner_id, 'scope': scope.value, 'state': state, 'revision': revision}
    except ConnectionFailure as error:
        raise LifecycleFailure(_connection_failure_code(error)) from None
