"""Installed isolated remote MCP entry; private selection never consumes MCP stdin."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys


HANDOFF_ENV = "BRAIN_REMOTE_MCP_HANDOFF"
_HANDOFF_SCHEMA = "brain.remote-mcp-handoff/1"
_MAX_HANDOFF_BYTES = 8192
_FIELDS = {"schema", "connection_id", "configuration_root", "private_state_root", "profile_fingerprint"}


def decode_handoff(raw):
    """Decode only public installed locators, never executable or network selection."""
    from _bootstrap.connection_reference import ConnectionReference
    from brain_connection._profile import _object

    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > _MAX_HANDOFF_BYTES:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=_object)
        if not isinstance(value, dict) or set(value) != _FIELDS or value["schema"] != _HANDOFF_SCHEMA:
            raise ValueError()
        for key in ("configuration_root", "private_state_root"):
            text = value[key]
            if (not isinstance(text, str) or not Path(text).is_absolute()
                    or str(Path(text).resolve()) != text):
                raise ValueError()
        fingerprint = value["profile_fingerprint"]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint):
            raise ValueError()
        reference = ConnectionReference(value["connection_id"],
            Path(value["configuration_root"]), Path(value["private_state_root"]))
        return reference, fingerprint
    except (ValueError, TypeError, UnicodeError, RecursionError, OSError):
        raise ValueError("Remote MCP installed selection is missing, changed or invalid.") from None


def encode_handoff(reference, fingerprint):
    value = {"schema": _HANDOFF_SCHEMA, "connection_id": reference.connection_id,
        "configuration_root": str(reference.configuration_root),
        "private_state_root": str(reference.private_state_root), "profile_fingerprint": fingerprint}
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    decode_handoff(raw)
    return raw


def main():
    if sys.argv[1:]:
        print("brain: remote MCP entry accepts no command arguments", file=sys.stderr)
        return 2
    distribution = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(distribution / "cli"), str(distribution / "src/brain-core/scripts")]
    try:
        from _distribution import verify_distribution
        verify_distribution(distribution)
        reference, fingerprint = decode_handoff(os.environ.pop(HANDOFF_ENV, None))
        sys.path.insert(0, str(distribution / "src/brain-core"))
        from brain_mcp.remote_stdio import run_selected_remote_stdio
        return run_selected_remote_stdio(reference, expected_profile_fingerprint=fingerprint)
    except (OSError, RuntimeError, ValueError, ImportError):
        print("brain: remote MCP installed handoff failed; inspect this connection and installed client runtime.", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
