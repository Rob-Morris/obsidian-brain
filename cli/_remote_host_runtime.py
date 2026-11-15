"""PID-preserving CLI entry into a selected Brain's verified host runtime."""
from pathlib import Path
import os
import sys


def handoff_remote_serve(selected, request, *, argv, distribution_root):
    """Validate a typed request before optional imports or service creation.

    Exec, rather than a subprocess, keeps systemd MainPID equal to the actual
    host process recorded for conservative stopped-host reconciliation.
    """
    from _launcher.remote import RemoteServeRequest
    from _bootstrap.remote_host_runtime import host_managed_python, in_host_managed_runtime, host_environment
    from _common._venv import managed_command, ROLE_CLI
    if not isinstance(request, RemoteServeRequest):
        raise ValueError('remote serve needs its canonical typed request')
    root = Path(selected.vault_root).resolve(strict=True)
    expected = os.environ.get('BRAIN_REMOTE_SERVE_ROOT')
    if expected is not None and expected != str(root):
        raise ValueError('Selected Brain changed during managed service handoff')
    if expected is not None and in_host_managed_runtime(root):
        return
    python = host_managed_python(root)
    scripts = root / '.brain-core/scripts'
    cli = Path(distribution_root) / 'cli'
    if not scripts.is_dir() or not cli.is_dir():
        raise ValueError('Selected Core or trusted CLI distribution is unavailable')
    # Fixed program; only validated paths and original arguments are JSON data.
    program = ('import sys;sys.path[:0]=[sys.argv.pop(1),sys.argv.pop(1)];'
               'from _local_cli.main import main;main()')
    environment = host_environment()
    environment['BRAIN_REMOTE_SERVE_ROOT'] = str(root)
    managed_command([str(python), '-I', '-B', '-c', program, str(scripts), str(cli), *argv],
        role=ROLE_CLI, env=environment).exec()
