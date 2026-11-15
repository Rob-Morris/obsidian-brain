"""Fixed installed managed connection entry; control data uses private stdin only."""
from __future__ import annotations

import json
import sys


def main():
    from _launcher.connection import _MAX_PACKET, _REQUESTS
    from _launcher.projection import resolve_request
    from _connection_lifecycle_worker import execute_lifecycle
    from brain_connection._protocol import decode_object
    try:
        raw = sys.stdin.buffer.read(_MAX_PACKET + 1)
        if len(raw) > _MAX_PACKET:
            return 2
        packet = decode_object(raw)
        if (set(packet) != {"schema", "command", "request", "dry_run"}
                or packet["schema"] != "brain.connection-lifecycle/1"
                or packet["command"] not in _REQUESTS or type(packet["dry_run"]) is not bool):
            return 2
        request = resolve_request(_REQUESTS[packet["command"]], packet["request"])
    except (KeyError, TypeError, ValueError):
        return 2
    result = execute_lifecycle(packet["command"], request, dry_run=packet["dry_run"])
    output = json.dumps(result, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(output) > _MAX_PACKET:
        return 2
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    return 0
