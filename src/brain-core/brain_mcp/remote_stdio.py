"""Direct upstream stdio owner for an installed remote Brain.

The installed launcher pins profile trust before private credential use. The
SDK lifespan owns the live connection through actual publication and cleanup.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
import json
import sys

import anyio
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from _application.projection import canonical_wire_value
from _application.registry import current_application_catalogue, current_request_resolver
from _application.resolver import RequestResolutionError
from _bootstrap.application_envelope import validate_application_envelope
from _bootstrap.async_ownership import join_owned
from _command_interface.remote_contracts import command_contract
from brain_connection import EntrySurface, read_credential
from brain_connection._client import ClientFailure, RemoteClient
from brain_connection._protocol import InvocationTransport, ResultResponse, OperationStateResponse, WireError
from brain_connection._recovery_records import RecoveryRecords, RecoveryRecordError
from brain_connection._transport import ConnectionFailure

from ._command_adapter import register_upstream_application_tools, _tool_result
from ._result_content import guard_tool_result, tool_result_fits


@dataclass(frozen=True, slots=True)
class _WireProjection:
    """Expose the actual wire projection through the canonical MCP presentation contract."""

    response: ResultResponse = field(repr=False)

    @property
    def structured_content(self):
        """Detach business output; the MCP owner decorates holder issuance separately."""
        return self.response.envelope

    @property
    def concise_text(self):
        """Preserve disclosure warnings rather than infer them from source status."""
        return self.response.concise_text

    @property
    def is_error(self):
        """Keep the requested navigation outcome separate from its retained source."""
        return self.response.is_error

    @property
    def result_session_credential(self):
        """Forward ordinary once-issued holder metadata, never connection credentials."""
        return self.response.result_session


class _RemoteExecution:
    """One current live owner and actual forwarder, without local consent composition."""

    def __init__(self, client, catalogue, resolver):
        self._client, self._catalogue, self._resolver = client, catalogue, resolver
        self._ready = False
        self._active = None
        self.close_state = "unconfirmed"
        self._status_entry = next(entry for entry in catalogue.entries if entry.command_id == "invocation.read")

    @staticmethod
    def infrastructure_error(message):
        """A transport/local-input refusal is not a fabricated application result."""
        return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)

    async def start(self):
        """Publish a fresh owner before tools become ready, without a bootstrap grant."""
        opening = asyncio.create_task(self._client.open())
        with anyio.CancelScope(shield=True):
            try:
                await asyncio.shield(opening)
            except asyncio.CancelledError:
                # The client retains OPEN internally. Join its publication
                # before lifespan cleanup can explicitly close the known owner.
                await join_owned(opening)
                raise
        self._ready = True

    async def finish(self):
        """End admission and keep actual finalisation owned through cancellation."""
        self._ready = False
        finalising = asyncio.create_task(self._finish())
        with anyio.CancelScope(shield=True):
            await join_owned(finalising)

    async def _finish(self):
        active = self._active
        if active is not None:
            await asyncio.gather(asyncio.shield(active), return_exceptions=True)
        try:
            closed = await self._client.close_owner()
            self.close_state = closed.state
        except (ClientFailure, ConnectionFailure, RecoveryRecordError, WireError, OSError):
            self.close_state = "unconfirmed"
        finally:
            await self._client.aclose()
        if self.close_state != "closed":
            print("brain: remote MCP owner closure is " + self.close_state +
                "; remote work or cleanup may remain owned. Recovery records remain; do not replay uncertain work.",
                file=sys.stderr)

    async def invoke(self, entry, payload, *, result_session=None, operation_id=None):
        """Forward an installed typed command once and preserve acceptance/outcome truth."""
        if not self._ready:
            return self.infrastructure_error("Remote MCP connection is not ready; no new application call was sent.")
        self._active = asyncio.current_task()
        try:
            # This is one read-only current-authority STATUS. Regardless of its
            # observation, this request sends NO new business invocation while
            # reconciling an earlier uncertain attempt. It never replays it.
            if self._client.unresolved_intent is not None:
                return await self._reconcile_previous()
            try:
                request = self._resolver.resolve(entry.command_id, payload)
                arguments = canonical_wire_value(request)
            except (RequestResolutionError, TypeError, ValueError):
                return self.infrastructure_error("Invalid MCP command request; use this installed tool's schema. No application call was sent.")
            try:
                response = await self._client.invoke(command_contract(entry), arguments,
                    transport=InvocationTransport(result_session, operation_id))
            except (ClientFailure, ConnectionFailure, RecoveryRecordError, WireError, OSError):
                return self.infrastructure_error("Remote invocation did not deliver a verified result. Its acceptance or outcome may be unknown. Do not repeat this tool call to recover output; use permitted outcome/output recovery or operator help.")
            if isinstance(response, OperationStateResponse):
                if response.request_digest is None:
                    return self.infrastructure_error("Remote invocation acceptance remains unresolved. Unknown status does not prove nonexecution; do not repeat the original call.")
                locator = json.dumps(response.invocation_id, ensure_ascii=True)
                return self.infrastructure_error(
                    "Remote invocation acceptance is recorded as " + locator + ". Its outcome is " + response.state +
                    "; use permitted invocation_read or known-holder result_read recovery. Do not repeat the original call.")
            try:
                validate_application_envelope(response.envelope, entry.command_id, response.exit_code,
                    command_version=entry.command_version, is_error=response.is_error,
                    result_id=arguments.get("result_id"), invocation_id=arguments.get("invocation_id"))
            except (RuntimeError, ValueError, TypeError):
                return self.infrastructure_error("Remote result identity, origin or status could not be verified. Execution outcome is unchanged; do not repeat the original call.")
            projected = _tool_result(_WireProjection(response))
            # The local route has a proxy writer. This direct route reuses that
            # same final guard after once-issued holder decoration instead.
            wire = guard_tool_result(projected.model_dump(by_alias=True, mode="json", exclude_none=True))
            if not tool_result_fits(wire):
                return self.infrastructure_error("Verified remote execution output could not fit the delivery budget. Use permitted retained-output recovery; do not repeat the original call.")
            return CallToolResult.model_validate(wire)
        finally:
            self._active = None

    async def _reconcile_previous(self):
        try:
            observed = await self._client.status(command_contract(self._status_entry))
        except (ClientFailure, ConnectionFailure, RecoveryRecordError, WireError, OSError):
            return self.infrastructure_error("Earlier invocation acceptance remains unresolved or current STATUS permission is unavailable. This new call was not sent. Use operator/CLI recovery; do not repeat the original call.")
        if observed.request_digest is None:
            return self.infrastructure_error("Earlier invocation acceptance remains unresolved. This new call was not sent. Unknown status does not prove the original call was unexecuted.")
        locator = json.dumps(observed.invocation_id, ensure_ascii=True)
        return self.infrastructure_error("Earlier invocation acceptance is recorded as " + locator +
            ". This new call was not sent. Inspect its permitted original outcome or retained output before deciding on any further work.")


def create_remote_mcp(client: RemoteClient, *, catalogue=None, resolver=None, _startup_stack=None):
    """Bind canonical granular tools and one fresh MCP-scoped live-client lifespan."""
    if not isinstance(client, RemoteClient) or client.entry_surface is not EntrySurface.MCP:
        raise ValueError("Upstream MCP requires a selected MCP-scoped RemoteClient.")
    catalogue = current_application_catalogue() if catalogue is None else catalogue
    resolver = current_request_resolver() if resolver is None else resolver
    execution = _RemoteExecution(client, catalogue, resolver)

    @asynccontextmanager
    async def lifespan(_server):
        try:
            await execution.start()
            if _startup_stack is not None:
                _startup_stack.close()
            yield execution
        finally:
            try:
                await execution.finish()
            finally:
                if _startup_stack is not None:
                    _startup_stack.close()

    server = MCPServer(name="brain", lifespan=lifespan)
    register_upstream_application_tools(server, catalogue=catalogue, executor=execution)
    return server


async def serve_selected_remote_stdio(reference, *, expected_profile_fingerprint):
    """Use a pinned installed selection; never reread a mutable Brain default.

    Local removal shares this bounded startup lock through actual OPEN/private
    publication. It is released before normal stdio admission, not held for the
    remote session's lifetime. Failed startup keeps it through explicit cleanup.
    """
    from _bootstrap.connection_installation import load_installed_profile
    from _bootstrap.connection_lifetime import connection_lifecycle_lock

    startup = ExitStack()
    client = None
    try:
        startup.enter_context(connection_lifecycle_lock(reference))
        profile = load_installed_profile(reference, expected_fingerprint=expected_profile_fingerprint)
        credential = read_credential(reference.credential_path(EntrySurface.MCP),
            resource_id=profile.resource_id, surface=EntrySurface.MCP)
        records = RecoveryRecords(reference.recovery_directory)
        client = RemoteClient(profile, credential, records)
        server = create_remote_mcp(client, _startup_stack=startup)
        await server.run_stdio_async()
    finally:
        try:
            # Registration may fail before the SDK enters its lifespan.
            if client is not None:
                disposing = asyncio.create_task(client.aclose())
                with anyio.CancelScope(shield=True):
                    await join_owned(disposing)
        finally:
            startup.close()


def run_selected_remote_stdio(reference, *, expected_profile_fingerprint):
    """Synchronous managed entry; protocol output belongs exclusively to the SDK."""
    from _bootstrap.connection_installation import ConnectionInstallationError
    from _bootstrap.file_lock import MutationLockError

    try:
        anyio.run(lambda: serve_selected_remote_stdio(reference,
            expected_profile_fingerprint=expected_profile_fingerprint))
    except (ClientFailure, ConnectionFailure, RecoveryRecordError, WireError,
            ConnectionInstallationError, MutationLockError, OSError, ValueError):
        print("brain: remote MCP startup or transport cleanup failed; inspect the selected connection and use permitted recovery. Do not replay uncertain work.", file=sys.stderr)
        return 4
    return 0
