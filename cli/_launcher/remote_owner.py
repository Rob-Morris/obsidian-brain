"""ownerless remote lifecycle commands using the installed client helper."""
from dataclasses import dataclass, field
from typing import ClassVar, Literal
from uuid import UUID


@dataclass(frozen=True, slots=True)
class RemoteOwnerSummary:
    owner_id: str
    owner_kind: str
    state: str
    active_operations: int
    effectful: bool


@dataclass(frozen=True, slots=True)
class RemoteOwnerListPayload:
    connection_id: str = field(metadata={'example': '00000000-0000-4000-8000-000000000001'})
    resource_id: str
    scope: Literal['own', 'all']
    owners: tuple[RemoteOwnerSummary, ...]
    opening_count: int


@dataclass(frozen=True, slots=True)
class RemoteOwnerRevokePayload:
    connection_id: str = field(metadata={'example': '00000000-0000-4000-8000-000000000001'})
    resource_id: str
    owner_id: str
    scope: Literal['own', 'all']
    state: Literal['planned', 'closed', 'draining', 'cleanup_required']
    revision: str


def _identity(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('connection_id must be a canonical UUID')


@dataclass(frozen=True, slots=True)
class RemoteOwnerListRequest:
    COMMAND_ID: ClassVar[str] = 'remote-owner.list'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteOwnerListPayload
    connection_id: str = field(metadata={'example': '00000000-0000-4000-8000-000000000001'})
    scope: Literal['own', 'all'] = 'own'
    def __post_init__(self):
        _identity(self.connection_id)
        if self.scope not in {'own', 'all'}:
            raise ValueError('owner scope must be own or all')


@dataclass(frozen=True, slots=True)
class RemoteOwnerRevokeRequest:
    COMMAND_ID: ClassVar[str] = 'remote-owner.revoke'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteOwnerRevokePayload
    connection_id: str = field(metadata={'example': '00000000-0000-4000-8000-000000000001'})
    owner_id: str
    scope: Literal['own', 'all'] = 'own'
    expected_revision: str | None = None
    def __post_init__(self):
        _identity(self.connection_id)
        from brain_connection._protocol import ReclaimOwnerRequest, OwnerScope
        ReclaimOwnerRequest(self.owner_id, OwnerScope(self.scope))
        if self.expected_revision is not None and (not isinstance(self.expected_revision, str) or not self.expected_revision):
            raise ValueError('expected_revision must be nonempty')


def execute(context, request):
    from .connection import execute as execute_connection
    if context.operator_key is not None:
        from .contracts import ErrorCode, no_effect_error
        return no_effect_error(type(request), ErrorCode.INVALID_REQUEST,
            'Remote owner commands use the installed CLI credential; local operator keys are not accepted.')
    if isinstance(request, RemoteOwnerRevokeRequest) and not context.dry_run and request.expected_revision is None:
        from .contracts import ErrorCode, no_effect_error
        return no_effect_error(type(request), ErrorCode.INVALID_REQUEST,
            'Owner revocation requires the exact native dry-run revision.')
    return execute_connection(context, request)


def list_owner():
    from .owners import LauncherOwner
    return LauncherOwner(RemoteOwnerListRequest, RemoteOwnerListPayload, '_launcher.remote_owner:list', execute)


def revoke_owner():
    from .owners import LauncherOwner
    return LauncherOwner(RemoteOwnerRevokeRequest, RemoteOwnerRevokePayload, '_launcher.remote_owner:revoke', execute)
