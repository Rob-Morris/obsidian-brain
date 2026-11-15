"""Catalogue-derived granular MCPServer adapter registration."""

from __future__ import annotations

from dataclasses import MISSING, fields
import asyncio
from functools import partial
import inspect
import time
from typing import Annotated, Callable, get_type_hints

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field, PrivateAttr

from _application.adapter import (
    project_delivery_failure,
    AdapterRequestError,
    ApplicationAdapter,
    project_adapter_result,
)
from _application._schema_compaction import compact_mcp_annotations
from _application.catalogue import ApplicationCatalogue, ApplicationEntry
from _application.context import InvocationContext
from _application.delivery_failure import DeliveryFailure
from _application.projection import (
    canonical_wire_value,
    project_identity,
    request_schema,
)
from _application.resolver import RequestResolver
from _application.results import CommandError, Error, ErrorCode
from _application.types import EffectClass, InitialAuthorisationClass, Projection, RetryClass
from _common import _operational_log
from _command_interface.direct import InvalidResultSession, WorkspaceCompatibilityError

from ._interface_protocol import (
    CommandInterfaceHeader,
    InterfaceTool,
    command_interface_header,
)
from ._result_content import result_text_content


ContextFactory = Callable[..., InvocationContext]
InvocationGuard = Callable[[], None]
_RESULT_SESSION_REQUIRED_COMMANDS = frozenset({"result.read", "result.search", "result.clear"})


def application_interface_header(
    catalogue: ApplicationCatalogue,
    *,
    allowed_tools: frozenset[str] | None = None,
) -> CommandInterfaceHeader:
    """Project the authoritative MCP mapping into the proxy handshake contract."""

    tools = {
        project_identity(entry.command_id).mcp_tool: InterfaceTool(
            command_id=entry.command_id,
            command_version=entry.command_version,
            mutation_class=entry.effect_class.value,
        )
        for entry in catalogue.entries
        if Projection.MCP in entry.eligible_projections
        and (allowed_tools is None or entry.command_id in allowed_tools)
    }
    return command_interface_header(
        interface_epoch=catalogue.interface_epoch,
        catalogue_schema=catalogue.schema,
        result_schema=catalogue.result_schema,
        catalogue_fingerprint=catalogue.fingerprint,
        tools=tools,
    )


class _CanonicalInvocationMetadata(FuncMetadata):
    """Route raw MCP arguments through the canonical application resolver."""

    _limiter: anyio.CapacityLimiter = PrivateAttr()
    _async_task: asyncio.Task | None = PrivateAttr(default=None)

    async def call_fn_with_arg_validation(
        self,
        fn,
        fn_is_async,
        arguments_to_validate,
        arguments_to_pass_directly,
        pre_validated=None,
    ):
        arguments = dict(arguments_to_validate)
        arguments.update(arguments_to_pass_directly or {})
        if fn_is_async:
            # The SDK cancels its request awaiter. Hold the shared serial slot
            # until the ACTUAL forwarding/validation task ends, even for direct
            # asyncio cancellation. One limiter token bounds this owned task.
            borrower = object()
            await self._limiter.acquire_on_behalf_of(borrower)
            try:
                task = asyncio.create_task(fn(**arguments))
            except BaseException:
                self._limiter.release_on_behalf_of(borrower)
                raise
            self._async_task = task
            def completed(finished):
                self._async_task = None
                self._limiter.release_on_behalf_of(borrower)
                if not finished.cancelled():
                    finished.exception()
            task.add_done_callback(completed)
            return await asyncio.shield(task)
        # Keep command execution serial while the transport delivers completed
        # replies. AnyIO keeps a started worker shielded through finalisation.
        return await anyio.to_thread.run_sync(
            partial(fn, **arguments), limiter=self._limiter, abandon_on_cancel=False,
        )


def register_application_tools(
    mcp: MCPServer,
    *,
    catalogue: ApplicationCatalogue,
    resolver: RequestResolver,
    context_factory: ContextFactory,
    invocation_guard: InvocationGuard,
    allowed_tools: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Register every MCP-eligible application command exactly once."""

    adapter = ApplicationAdapter(catalogue, resolver)
    return _register_application_handlers(mcp, catalogue=catalogue,
        handler_for_entry=lambda entry: _handler(entry, catalogue, adapter, context_factory, invocation_guard),
        allowed_tools=allowed_tools)


def register_upstream_application_tools(
    mcp: MCPServer,
    *,
    catalogue: ApplicationCatalogue,
    executor,
) -> tuple[str, ...]:
    """Use the same installed granular declaration with a concrete upstream executor."""
    return _register_application_handlers(mcp, catalogue=catalogue,
        handler_for_entry=lambda entry: _upstream_handler(entry, executor))


def _register_application_handlers(mcp, *, catalogue, handler_for_entry, allowed_tools=None):
    limiter = anyio.CapacityLimiter(1)
    names = []
    for entry in catalogue.entries:
        if Projection.MCP not in entry.eligible_projections:
            continue
        name = project_identity(entry.command_id).mcp_tool
        if allowed_tools is not None and entry.command_id not in allowed_tools:
            continue
        handler = handler_for_entry(entry)
        handler.__name__ = name
        handler.__doc__ = entry.summary
        handler.__signature__ = _signature(entry)
        mcp.add_tool(
            handler,
            name=name,
            description=entry.summary,
            annotations=_annotations(entry),
            structured_output=False,
        )
        tool = mcp._tool_manager.get_tool(name)
        if tool is None:
            raise RuntimeError(f"MCPServer did not retain registered tool: {name}")
        generated = tool.fn_metadata
        tool.fn_metadata = _CanonicalInvocationMetadata(
            arg_model=generated.arg_model,
            output_schema=generated.output_schema,
            output_model=generated.output_model,
            wrap_output=generated.wrap_output,
        )
        tool.fn_metadata._limiter = limiter
        tool.parameters = compact_mcp_annotations(request_schema(entry.request_type))
        if entry.initial_class is not InitialAuthorisationClass.CONTROL:
            tool.parameters["properties"]["brain_operation"] = {
                "type": ["string", "null"], "minLength": 1, "maxLength": 128,
                "description": "Consent operation ID.",
            }
        tool.parameters["properties"]["brain_session"] = {
            "type": "string", "minLength": 1, "maxLength": 512,
            "description": "Private session credential.",
        }
        if entry.command_id in _RESULT_SESSION_REQUIRED_COMMANDS:
            tool.parameters.setdefault("required", []).append("brain_session")
        names.append(name)
    if names != sorted(names) or len(names) != len(set(names)):
        raise RuntimeError("granular MCP registration must be sorted and collision-free")
    return tuple(names)



def _valid_result_session(value: object, command_id: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        return len(value.encode("utf-8")) <= 512 and (value != "new" or command_id == "session.start")
    except UnicodeError:
        return False


def _annotations(entry: ApplicationEntry) -> ToolAnnotations:
    read_only = entry.effect_class is EffectClass.NONE
    destructive = entry.effect_class in {
        EffectClass.SELECTED_BRAIN_MUTATION,
        EffectClass.CALLER_LOCAL_MUTATION,
        EffectClass.MACHINE_MUTATION,
    }
    return ToolAnnotations(
        readOnlyHint=read_only,
        destructiveHint=destructive,
        idempotentHint=entry.retry_class is RetryClass.SAFE,
        openWorldHint=entry.open_world,
    )


def _handler(
    entry: ApplicationEntry,
    catalogue: ApplicationCatalogue,
    adapter: ApplicationAdapter,
    context_factory: ContextFactory,
    invocation_guard: InvocationGuard,
):
    def invoke(*, mcp_context: Context, **arguments) -> CallToolResult:
        # This pre-effect boundary deliberately sits outside the recoverable
        # adapter error path. The server guard exits with code 10 so the proxy
        # can replace stale command code and consult its owned outcome.
        invocation_guard()
        try:
            arguments, result_session, operation_id = _invocation_arguments(entry, arguments)
        except _InvalidInvocationArguments as error:
            return _tool_result(_error_projection(entry, ErrorCode.INVALID_REQUEST, str(error)))
        logger = _operational_log.current_logger()
        started = time.monotonic()
        try:
            context = context_factory(
                command_id=entry.command_id,
                catalogue=catalogue,
                mcp_context=mcp_context,
                **({"result_session": result_session} if result_session is not None else {}),
                **({"operation_id": operation_id} if operation_id is not None else {}),
            )
        except WorkspaceCompatibilityError as exc:
            projection = project_adapter_result(exc.result(entry))
        except DeliveryFailure as exc:
            projection = project_delivery_failure(entry.command_id, entry.command_version, exc)
        except InvalidResultSession:
            projection = _error_projection(entry, ErrorCode.INVALID_REQUEST,
                "Invalid result session. Select its owning credential, or open a fresh namespace with session.start (brain_session=new).")
        except Exception as exc:
            # Unpaired tool.handled: the invocation identity never composed.
            if logger is not None:
                logger.record(
                    "tool.handled",
                    command_id=entry.command_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    outcome="error",
                    error_class=_operational_log.classify_error(exc),
                )
            projection = _error_projection(
                entry,
                ErrorCode.INTERNAL_ERROR,
                "The MCP invocation context could not be composed.",
            )
        else:
            if logger is not None:
                logger.record(
                    "tool.started",
                    command_id=entry.command_id,
                    invocation_id=context.invocation_id,
                )
            try:
                projection = adapter.invoke(
                    context,
                    entry.command_id,
                    canonical_wire_value(arguments),
                )
                if not projection.is_error and context.derived_snapshots is not None:
                    invalidated = {
                        "runtime.refresh-router": ("router",),
                        "retrieval.refresh-lexical": ("lexical",),
                    }.get(entry.command_id)
                    if invalidated is not None:
                        context.derived_snapshots.invalidate(*invalidated)
            except AdapterRequestError as exc:
                projection = _error_projection(
                    entry,
                    ErrorCode.INVALID_REQUEST,
                    str(exc),
                )
            if logger is not None:
                logger.record(
                    "tool.handled",
                    command_id=entry.command_id,
                    invocation_id=context.invocation_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    outcome="error" if projection.is_error else "ok",
                )
        return _tool_result(projection)

    return invoke


class _InvalidInvocationArguments(ValueError):
    pass


def _invocation_arguments(entry, arguments):
    """Share reserved metadata validation without composing any execution context."""
    arguments = dict(arguments)
    if "brain_operation" in arguments and entry.initial_class is InitialAuthorisationClass.CONTROL:
        raise _InvalidInvocationArguments("Session controls cannot select a prepared operation.")
    session_present = "brain_session" in arguments
    result_session = arguments.pop("brain_session", None)
    if not session_present and entry.command_id in _RESULT_SESSION_REQUIRED_COMMANDS:
        raise _InvalidInvocationArguments("Select the owning brain_session credential for result navigation; open a namespace with session.start first.")
    if session_present and not _valid_result_session(result_session, entry.command_id):
        raise _InvalidInvocationArguments("Invalid result-session context.")
    operation_id = arguments.pop("brain_operation", None)
    if operation_id is not None:
        try:
            valid = isinstance(operation_id, str) and bool(operation_id.strip()) and len(operation_id.encode("utf-8")) <= 128
        except UnicodeError:
            valid = False
        if not valid:
            raise _InvalidInvocationArguments("brain_operation must be a non-empty operation ID of at most 128 UTF-8 bytes.")
    return arguments, result_session, operation_id


def _upstream_handler(entry, executor):
    async def invoke(*, mcp_context: Context, **arguments) -> CallToolResult:
        del mcp_context  # SDK context is not a remote Brain InvocationContext.
        try:
            arguments, result_session, operation_id = _invocation_arguments(entry, arguments)
        except _InvalidInvocationArguments as error:
            return executor.infrastructure_error(str(error))
        return await executor.invoke(entry, arguments,
            result_session=result_session, operation_id=operation_id)
    return invoke


def _signature(entry: ApplicationEntry) -> inspect.Signature:
    schema = request_schema(entry.request_type)
    properties = schema["properties"]
    hints = get_type_hints(entry.request_type)
    parameters = [
        inspect.Parameter(
            "mcp_context",
            inspect.Parameter.KEYWORD_ONLY,
            annotation=Context,
        )
    ]
    parameters.append(inspect.Parameter("brain_session", inspect.Parameter.KEYWORD_ONLY,
        default=inspect.Parameter.empty if entry.command_id in _RESULT_SESSION_REQUIRED_COMMANDS else None,
        annotation=str if entry.command_id in _RESULT_SESSION_REQUIRED_COMMANDS else str | None))
    if entry.initial_class is not InitialAuthorisationClass.CONTROL:
        parameters.append(inspect.Parameter("brain_operation", inspect.Parameter.KEYWORD_ONLY,
                                            default=None, annotation=str | None))
    for field in fields(entry.request_type):
        if not field.init:
            continue
        default = inspect.Parameter.empty
        if field.default is not MISSING or field.default_factory is not MISSING:
            # Runtime arguments bypass MCPServer's parallel Pydantic coercion and
            # are decoded by the canonical resolver. This default exists only
            # so MCPServer recognises public optionality while constructing the
            # callable metadata that the canonical schema replaces below.
            default = None
        annotation = Annotated[
            hints.get(field.name, field.type),
            Field(description=properties[field.name]["description"]),
        ]
        parameters.append(
            inspect.Parameter(
                field.name,
                inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=annotation,
            )
        )
    return inspect.Signature(parameters, return_annotation=CallToolResult)


def _tool_result(projection) -> CallToolResult:
    """Project one canonical envelope for both structured and text-only clients."""
    envelope = projection.structured_content
    if projection.result_session_credential is not None:
        envelope["result_session"] = {"credential": projection.result_session_credential,
            "instruction": "Keep this private result-session credential for subsequent calls using brain_session; it does not grant consent."}
    return CallToolResult(content=result_text_content(projection.concise_text, envelope),
                          structuredContent=envelope, isError=projection.is_error)


def _error_projection(
    entry: ApplicationEntry,
    code: ErrorCode,
    message: str,
):
    return project_adapter_result(
        Error(
            entry.command_id,
            entry.command_version,
            CommandError(code, message),
        )
    )
