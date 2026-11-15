"""Application-owned command contracts from canonical domain schemas."""

from _application.preparation import canonical_json, content_digest
from _application.projection import request_schema, result_payload_schema
from brain_connection._protocol import CommandContract


def command_contract(entry):
    """Bind the installed domain request and successful-payload contracts."""
    return CommandContract(entry.command_id, entry.command_version,
        content_digest(canonical_json(request_schema(entry.request_type))),
        content_digest(canonical_json(result_payload_schema(entry.request_type))))
