"""unprivileged unit preparation; root work uses the direct isolated entry."""
from dataclasses import replace
import os
from pathlib import Path

from .contracts import Ok, Error, CommandError, ErrorCode


def prepare_unit(context, request, *, action):
    """Return a concrete private packet; never elevate or launch a root worker.

    Ordinary brain launchers can honor user-controlled bundle/environment input.
    Even when invoked as root, that chain cannot establish root code trust after
    the fact. Privileged preview/apply uses the separate fixed isolated entry.
    """
    from .remote import RemoteAdministrativePayload, RemoteSetupRequest, execute
    if os.name == 'posix' and os.geteuid() == 0:
        return Error(request.COMMAND_ID, request.COMMAND_VERSION,
            CommandError(ErrorCode.AUTHORITY_DENIED,
                'Prepare this unit plan as its existing non-root service account. Use the direct isolated protected system entry for root preview/apply; the ordinary brain launcher does not execute privileged unit work.'))
    if action not in {'install', 'enable', 'start', 'stop', 'remove'} or request.expected_revision is not None:
        return Error(request.COMMAND_ID, request.COMMAND_VERSION,
            CommandError(ErrorCode.INVALID_REQUEST,
                'Choose one exact managed-unit action; root apply revisions belong to the direct isolated root entry.'))
    native = RemoteSetupRequest(mode='unit-preview', operator_key_file=request.operator_key_file,
        state_directory=request.state_directory, unit_action=action)
    result = execute(replace(context, dry_run=True), native)
    if not isinstance(result, Ok):
        return replace(result, command_id=request.COMMAND_ID)
    command = None
    if request.system_distribution is not None:
        try:
            from _remote_unit import privileged_unit_command
            command = privileged_unit_command(Path(request.system_distribution))
        except (ImportError, OSError, RuntimeError, ValueError):
            return Error(request.COMMAND_ID, request.COMMAND_VERSION,
                CommandError(ErrorCode.CAPABILITY_UNAVAILABLE,
                    'The explicit system distribution is not a verified protected installation with the fixed isolated root entry; install or repair it explicitly before privileged work.'))
    facts = {'unit_plan': result.result.facts,
        'private_preview_packet': {'mode': 'preview', 'plan': result.result.facts,
            'operator_key_file': request.operator_key_file},
        'privileged_entry_argv': command,
        'system_installation_required': command is None,
        'privileged_apply_requires_root_preview_revision': True,
        'private_host_state_retained': True,
        'required_action': 'Run the fixed isolated root entry directly with this packet on private stdin. Review its native preview, then apply with that exact revision. No automatic elevation, root launch or service start is performed.'}
    return Ok(request.COMMAND_ID, request.COMMAND_VERSION,
        RemoteAdministrativePayload('privileged-action-required', result.result.revision, facts))
