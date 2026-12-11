"""The one renderer of runnable ``brain`` recovery commands; launcher-safe.

Every command a binding refusal names is built here, so selection, option
order, request encoding and platform quoting cannot drift between surfaces.
"""

from __future__ import annotations

import json
from pathlib import Path

from _common._shell import join_argv


def brain_command(*words: str, brain: str | None = None, vault: str | Path | None = None,
                  workspace: str | Path | None = None, request: dict | None = None) -> str:
    """Render ``brain <words> [--brain ID | --vault PATH] [--workspace PATH] [--request-json JSON]``.

    A command selects its Brain by ID or by path, never both. Options follow
    the command words, the form both the launcher and application commands
    accept. Request keys are sorted, so one request always renders one way.
    """
    return join_argv(brain_argv(*words, brain=brain, vault=vault, workspace=workspace, request=request))


def refresh_with_core_command(selector: dict, source: dict) -> str:
    """The run that re-applies a Brain's current Core from ``source`` and refreshes the shared CLI with it.

    ``selector`` names the Brain (``vault`` or ``brain``); ``source`` selects the
    release (``version``) or source tree (``source_root``) to re-apply.
    """
    return brain_command("upgrade", **selector, request={"force": True, **source})


def brain_argv(*words: str, brain: str | None = None, vault: str | Path | None = None,
               workspace: str | Path | None = None, request: dict | None = None) -> list[str]:
    """The argv ``brain_command`` renders, for a result that carries a command as argv rather than text."""
    if brain is not None and vault is not None:
        raise TypeError("a recovery command selects its Brain by ID or by path, not both")
    argv = ["brain", *words]
    if brain is not None:
        argv += ["--brain", brain]
    if vault is not None:
        argv += ["--vault", str(vault)]
    if workspace is not None:
        argv += ["--workspace", str(workspace)]
    if request is not None:
        argv += ["--request-json", json.dumps(request, separators=(",", ":"), sort_keys=True)]
    return argv
