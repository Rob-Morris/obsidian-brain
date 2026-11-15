#!/usr/bin/env python3
"""DRAFT real stdio fixture using the selected managed entry, no fake local context."""

from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[2]
for selected in (ROOT / "src/brain-core", ROOT / "src/brain-core/scripts"):
    sys.path.insert(0, str(selected))

from _bootstrap.connection_reference import ConnectionReference
from _bootstrap.connection_installation import installed_profile_fingerprint
from brain_mcp.remote_stdio import run_selected_remote_stdio


if __name__ == "__main__":
    # Only a public local reference ID enters this isolated fixture environment.
    # Profile/credential material stays in its actual installed/private files.
    reference = ConnectionReference(os.environ["REMOTE_STDIO_TEST_CONNECTION_ID"])
    raise SystemExit(run_selected_remote_stdio(reference,
        expected_profile_fingerprint=installed_profile_fingerprint(reference)))
