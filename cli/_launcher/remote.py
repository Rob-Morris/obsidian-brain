"""typed local remote administration; private secrets stay in files."""
from __future__ import annotations
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import ClassVar, Literal
from .context import LauncherContext
from .contracts import Partial, CommandError, CommittedEffect, Error, ErrorCode, Ok, OutcomeReference, OutcomeUnknownDetails, InstructionNextAction


@dataclass(frozen=True, slots=True)
class RemoteAdministrativePayload:
    kind: str
    revision: str | None
    facts: dict[str, object]

    def __post_init__(self):
        if self.kind not in {'preview', 'result', 'stopped', 'unit-plan', 'unit-generation-check', 'privileged-action-required'}:
            raise ValueError('invalid administrative result kind')
        if self.revision is not None and (not isinstance(self.revision, str) or not self.revision):
            raise ValueError('invalid administrative preview revision')
        if not isinstance(self.facts, dict):
            raise ValueError('administrative facts must be an object')
        encoded = json.dumps(self.facts, allow_nan=False, ensure_ascii=True).encode('ascii')
        if len(encoded) > 1024 * 1024:
            raise ValueError('administrative result exceeds its byte bound')


def _absolute(value):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('an explicit absolute private path is required')


@dataclass(frozen=True, slots=True)
class RemoteSetupRequest:
    COMMAND_ID: ClassVar[str] = 'remote.setup'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    mode: Literal['bootstrap', 'new', 'renew', 'select', 'reconcile', 'readiness', 'unit', 'unit-preview'] = field(metadata={'example': 'renew'})
    operator_key_file: str | None = field(default=None, metadata={'example': '/private/operator.key'})
    state_directory: str | None = field(default=None, metadata={'example': '/private/brain-state'})
    expected_revision: str | None = None
    operator_id: str | None = None
    key_output: str | None = None
    service_account: str | None = None
    executable: str | None = None
    endpoint: str | None = None
    bind_address: str | None = None
    port: int | None = None
    confirmed_names: tuple[str, ...] | None = None
    resource_id: str | None = None
    connection_id: str | None = None
    candidate_generation: str | None = None
    generation: str | None = None
    unit_action: Literal['install', 'enable', 'start', 'stop', 'remove'] | None = None
    system_distribution: str | None = None

    def __post_init__(self):
        if self.mode not in {'bootstrap', 'new', 'renew', 'select', 'reconcile', 'readiness', 'unit', 'unit-preview'}:
            raise ValueError('choose an explicit supported remote setup mode')
        if self.mode == 'bootstrap':
            _absolute(self.key_output)
            if not isinstance(self.operator_id, str) or not self.operator_id:
                raise ValueError('bootstrap requires operator_id')
        else:
            _absolute(self.operator_key_file)
            _absolute(self.state_directory)
        if self.mode == 'readiness':
            from _bootstrap.connection_reference import ConnectionReference
            ConnectionReference(self.connection_id)
        if self.system_distribution is not None:
            _absolute(self.system_distribution)
        if self.expected_revision is not None and (not isinstance(self.expected_revision, str) or not self.expected_revision):
            raise ValueError('expected_revision must be nonempty when supplied')


@dataclass(frozen=True, slots=True)
class RemoteRemoveRequest:
    COMMAND_ID: ClassVar[str] = 'remote.remove'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    operator_key_file: str = field(metadata={'example': '/private/operator.key'})
    state_directory: str = field(metadata={'example': '/private/brain-state'})
    system_distribution: str | None = None
    expected_revision: str | None = None
    def __post_init__(self):
        _absolute(self.operator_key_file)
        _absolute(self.state_directory)
        if self.system_distribution is not None:
            _absolute(self.system_distribution)


@dataclass(frozen=True, slots=True)
class RemoteCheckRequest:
    COMMAND_ID: ClassVar[str] = 'remote.check'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    operator_key_file: str = field(metadata={'example': '/private/operator.key'})
    state_directory: str = field(metadata={'example': '/private/brain-state'})
    def __post_init__(self):
        _absolute(self.operator_key_file); _absolute(self.state_directory)


@dataclass(frozen=True, slots=True)
class RemoteServeRequest:
    COMMAND_ID: ClassVar[str] = 'remote.serve'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    state_directory: str = field(metadata={'example': '/private/brain-state'})
    def __post_init__(self):
        _absolute(self.state_directory)


@dataclass(frozen=True, slots=True)
class RemoteCredentialIssueRequest:
    COMMAND_ID: ClassVar[str] = 'remote-credential.issue'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    operator_key_file: str = field(metadata={'example': '/private/operator.key'})
    state_directory: str = field(metadata={'example': '/private/brain-state'})
    operator_id: str
    surface: Literal['cli', 'mcp']
    output_path: str = field(metadata={'example': '/private/remote-credential.json'})
    expires_at: str | None = None
    expected_revision: str | None = None
    def __post_init__(self):
        for value in (self.operator_key_file, self.state_directory, self.output_path):
            _absolute(value)
        if self.surface not in {'cli', 'mcp'} or not isinstance(self.operator_id, str) or not self.operator_id:
            raise ValueError('credential issue requires one operator and cli/mcp surface')


@dataclass(frozen=True, slots=True)
class RemoteCredentialRevokeRequest:
    COMMAND_ID: ClassVar[str] = 'remote-credential.revoke'
    COMMAND_VERSION: ClassVar[int] = 1
    RESULT_TYPE: ClassVar[type] = RemoteAdministrativePayload
    operator_key_file: str = field(metadata={'example': '/private/operator.key'})
    state_directory: str = field(metadata={'example': '/private/brain-state'})
    credential_id: str
    expected_revision: str | None = None
    def __post_init__(self):
        _absolute(self.operator_key_file); _absolute(self.state_directory)
        if not isinstance(self.credential_id, str) or not self.credential_id:
            raise ValueError('credential revoke requires credential_id')


def _error(request, code, message):
    return Error(request.COMMAND_ID, request.COMMAND_VERSION, CommandError(code, message))


def execute(context: LauncherContext, request):
    if context.current_vault is None or context.operator_key is not None:
        return _error(request, ErrorCode.INVALID_REQUEST, 'Select a local Brain and use a private operator-key file in the request.')
    if isinstance(request, RemoteServeRequest):
        return serve(context, request)
    if isinstance(request, RemoteRemoveRequest) or isinstance(request, RemoteSetupRequest) and request.mode == 'unit':
        from .remote_unit import prepare_unit
        return prepare_unit(context, request, action='remove' if isinstance(request, RemoteRemoveRequest) else request.unit_action)
    if request.COMMAND_ID != 'remote.check' and not context.dry_run and request.expected_revision is None:
        return _error(request, ErrorCode.INVALID_REQUEST, 'Apply requires the exact current native dry-run revision.')
    helper = context.current_vault / '.brain-core/scripts/remote_admin.py'
    if helper.is_symlink() or not helper.is_file() or context.launcher_python is None:
        return _error(request, ErrorCode.CAPABILITY_UNAVAILABLE, 'Upgrade the selected Brain and repair its managed runtime before remote administration.')
    from _bootstrap.remote_host_runtime import host_environment
    from _common._venv import run_managed
    packet = {name: value for name, value in asdict(request).items() if value is not None}
    encoded = json.dumps(packet, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
    if len(encoded.encode('ascii')) > 32768:
        return _error(request, ErrorCode.INVALID_REQUEST, 'Administrative request exceeds its private packet bound.')
    argv = [str(context.launcher_python), '-I', '-B', str(helper), '--vault', str(context.current_vault), '--command', request.COMMAND_ID]
    if context.dry_run:
        argv.append('--dry-run')
    completed = run_managed(argv, input=encoded, capture_output=True, text=True, check=False, env=host_environment())
    try:
        if len(completed.stdout.encode('utf-8')) > 1024 * 1024 or completed.stderr:
            raise ValueError('helper output exceeded its process contract')
        value = json.loads(completed.stdout)
        if not isinstance(value, dict):
            raise ValueError('helper result is not an object')
        if completed.returncode == 2 and set(value) == {'status', 'code', 'message'} and value['status'] == 'error':
            code = ErrorCode(value['code'])
            if code not in {ErrorCode.AUTHORITY_DENIED, ErrorCode.INVALID_REQUEST, ErrorCode.CAPABILITY_UNAVAILABLE}:
                raise ValueError('unexpected helper refusal code')
            return _error(request, code, value['message'])
        if completed.returncode == 3 and set(value) == {'status', 'phase', 'state_directory', 'output_path', 'credential_id'} and value['status'] == 'unknown':
            paths = tuple(path for path in (value['state_directory'], value['output_path']) if isinstance(path, str) and Path(path).is_absolute())
            reference = OutcomeReference(context.invocation_id)
            return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN, 'Administrative work may have committed; inspect the retained private state before another apply.',
                    OutcomeUnknownDetails(reference, paths), InstructionNextAction('Run remote check and inspect the retained candidate/token metadata before a fresh preview.')),
                effects='unknown', outcome_reference=reference)
        if completed.returncode != 0 or value.get('status') != 'ok' or value.get('kind') not in {'preview', 'result', 'unit-plan', 'unit-generation-check'}:
            raise ValueError('helper did not return its fixed result contract')
        kind = value['kind']
        expected = {'status', 'kind', 'revision', 'plan'} if kind in {'preview', 'unit-plan'} else {'status', 'kind', 'result'}
        if kind == 'unit-generation-check':
            expected = {'status', 'kind', 'revision', 'plan', 'no_undrained_generations'}
            if value.get('no_undrained_generations') is not True:
                raise ValueError('generation inspection lacks its proof result')
        if set(value) != expected:
            raise ValueError('helper result fields differ from fixed contract')
        facts = value.get('plan', value.get('result'))
        result = RemoteAdministrativePayload(kind, value.get('revision'), facts)
    except (ValueError, TypeError, KeyError) as error:
        raise RuntimeError('remote administrative helper returned invalid output') from error
    if isinstance(request, RemoteSetupRequest) and request.mode == 'readiness' and not context.dry_run:
        facts = result.facts
        if facts.get('status') != 'remote-ready':
            error = CommandError(ErrorCode.CAPABILITY_UNAVAILABLE,
                'Remote setup readiness is incomplete. The actual TLS/read/intentional-denial/owner-closure gate did not all pass; inspect this explicit connection with connection check before another readiness attempt.')
            if facts.get('outcome_unknown') is True:
                reference = OutcomeReference(context.invocation_id)
                return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                    CommandError(ErrorCode.COMMAND_OUTCOME_UNKNOWN, error.message, OutcomeUnknownDetails(reference)),
                    effects='unknown', outcome_reference=reference)
            effects = tuple(CommittedEffect('remote.readiness', item) for item in facts.get('completed_effects', ())
                if item in {'remote-check-owner', 'connection-recovery', 'remote-check-authorisation-reduced'})
            return Partial(request.COMMAND_ID, request.COMMAND_VERSION, error, effects) if effects else Error(
                request.COMMAND_ID, request.COMMAND_VERSION, error)
        if (facts.get('tls_resource_verified') is not True or facts.get('read_verified') is not True
                or facts.get('no_grant_denial_verified') is not True or facts.get('close_state') != 'closed'
                or facts.get('authenticated_surface') != 'cli' or facts.get('outcome_unknown') is not False):
            raise RuntimeError('readiness success lacks actual completed gate evidence')
    effects = () if context.dry_run or request.COMMAND_ID == 'remote.check' else (CommittedEffect('remote.administration', request.COMMAND_ID),)
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, result, effects)


def serve(context, request):
    # Public entry is PID-preservingly handed off before launcher invocation.
    import os
    if os.name != 'posix' or os.geteuid() == 0:
        return _error(request, ErrorCode.AUTHORITY_DENIED, 'Run the service as its configured existing non-root Linux account.')
    if context.dry_run:
        return _error(request, ErrorCode.INVALID_REQUEST, 'Use remote check for read-only host inspection.')
    from _bootstrap.remote_host_runtime import in_host_managed_runtime
    if not in_host_managed_runtime(context.current_vault):
        return _error(request, ErrorCode.CAPABILITY_UNAVAILABLE, 'Service startup requires the verified selected Brain managed runtime.')
    import asyncio
    from _command_interface.remote_host import RemoteHost, serve_host, read_host_configuration
    configuration = read_host_configuration(Path(request.state_directory))
    if configuration.vault_root != context.current_vault.resolve(strict=True):
        return _error(request, ErrorCode.INVALID_REQUEST, 'Host state does not bind the selected local Brain.')
    host = RemoteHost.open(Path(request.state_directory), managed_unit=os.environ.get('BRAIN_MANAGED_UNIT'))
    asyncio.run(serve_host(host))
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION, RemoteAdministrativePayload('stopped', None,
        {'resource_id': host.configuration.profile.resource_id, 'drained': True}))


def _owner(request, spelling):
    from .owners import LauncherOwner
    return LauncherOwner(request, RemoteAdministrativePayload, '_launcher.remote:' + spelling, execute)
def setup_owner(): return _owner(RemoteSetupRequest, 'setup')
def check_owner(): return _owner(RemoteCheckRequest, 'check')
def serve_owner(): return _owner(RemoteServeRequest, 'serve')
def credential_issue_owner(): return _owner(RemoteCredentialIssueRequest, 'credential-issue')
def credential_revoke_owner(): return _owner(RemoteCredentialRevokeRequest, 'credential-revoke')

def remove_owner(): return _owner(RemoteRemoveRequest, 'remove')
