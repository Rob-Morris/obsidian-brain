"""Canonical SDK projection for local MCP owners."""

from collections.abc import Mapping

from mcp.server import MCPServer

from _application.registry import current_request_resolver
from ._command_adapter import application_interface_header, register_application_tools
from ._proxy_protocol_gate import install_proxy_protocol_gate


def invocation_id_from_metadata(metadata: object) -> str:
    extras = metadata if isinstance(metadata, Mapping) else getattr(metadata, "model_extra", None)
    invocation = extras.get("brainInvocation") if isinstance(extras, Mapping) else None
    invocation_id = invocation.get("invocationId") if isinstance(invocation, Mapping) else None
    if not isinstance(invocation_id, str) or not invocation_id.startswith("mcp-") or len(invocation_id) > 128:
        raise RuntimeError("granular MCP calls require a proxy-owned invocation ID")
    return invocation_id


def compose_mcp_context(composer, *, command_id, catalogue, mcp_context, operation_id=None, result_session=None):
    try:
        metadata = mcp_context.request_context.meta
    except (LookupError, ValueError) as exc:
        raise RuntimeError("granular MCP calls require proxy invocation metadata") from exc
    return composer.compose(
        command_id=command_id,
        invocation_id=invocation_id_from_metadata(metadata),
        operation_id=operation_id,
        **({"result_session": result_session} if result_session is not None else {}),
    )


def build_local_projection(catalogue, context_factory, invocation_guard, *, allowed_tools, environ=None):
    server = MCPServer(name="brain")
    register_application_tools(
        server, catalogue=catalogue, resolver=current_request_resolver(),
        context_factory=context_factory, invocation_guard=invocation_guard, allowed_tools=allowed_tools,
    )
    install_proxy_protocol_gate(server, application_interface_header(catalogue, allowed_tools=allowed_tools),
                                environ=environ)
    return server
