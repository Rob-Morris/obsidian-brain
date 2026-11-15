"""Fixed-route HTTP reception; actual work remains owned by service workers."""

from __future__ import annotations

import asyncio
import math
from urllib.parse import urlsplit

from brain_connection import ConnectionProfile
from brain_connection._profile import _endpoint
from brain_connection._protocol import (
    ConnectionOperation, MAX_ENVELOPE_BYTES, Refusal, RefusalCode, WireError,
    decode_request, decode_response, encode_refusal, request_body_length,
)
from _command_interface.remote_http_protocol import receive_deadline
from _command_interface.remote_service import ServiceRefused, WireReply


class _Disconnected(Exception):
    pass


def _refusal(code):
    value = Refusal(code)
    return WireReply(value.http_status, encode_refusal(value))


def _https_origin(value):
    parts = urlsplit(value)
    if parts.path or parts.query or parts.fragment:
        raise ValueError("An HTTPS origin cannot contain a path, query or fragment.")
    return _endpoint(value)


def _endpoint_headers_match(pairs, expected_origin):
    hosts = [value for name, value in pairs if name.lower() == b"host"]
    origins = [value for name, value in pairs if name.lower() == b"origin"]
    if len(hosts) != 1 or len(origins) > 1:
        return False
    try:
        return (_https_origin("https://" + hosts[0].decode("ascii")) == expected_origin
            and (not origins or _https_origin(origins[0].decode("ascii")) == expected_origin))
    except ValueError:
        return False


class RemoteHTTPApplication:
    """One exact endpoint prefix, complete input, one bounded receiver per call.

    submit performs bounded memory-only admission; it never resolves credentials,
    reads files or runs application work. Do not replace it with an unbounded
    asyncio.to_thread submission queue. RemoteService owns those actual workers.
    """

    def __init__(self, service, *, profile: ConnectionProfile,
                 response_wait_seconds: float = 25.0, send_timeout_seconds: float = 10.0):
        if not isinstance(profile, ConnectionProfile):
            raise ValueError("The receiver requires a validated endpoint profile.")
        for value in (response_wait_seconds, send_timeout_seconds):
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 30:
                raise ValueError("Receiver waits must be positive and at most 30 seconds.")
        resource = service.resource()
        if decode_response(ConnectionOperation.RESOURCE, resource.body).resource_id != profile.resource_id:
            raise ValueError("HTTP profile and service must name the same Brain resource.")
        self._service = service
        self._resource = profile.resource_id
        endpoint = urlsplit(profile.endpoint)
        self._origin = "https://" + endpoint.netloc
        prefix = endpoint.path.encode("ascii")
        self._routes = {prefix + b"/" + operation.value.encode("ascii"): operation
                        for operation in ConnectionOperation}
        self._response_wait = float(response_wait_seconds)
        self._send_timeout = float(send_timeout_seconds)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            raise RuntimeError("The fixed Brain receiver supports HTTP requests only.")
        call = None
        response = None
        disconnected = None
        sent = False
        try:
            # Trusted protocol deadline is mandatory even for an early refusal.
            deadline = receive_deadline(scope)
            if not _endpoint_headers_match(scope["headers"], self._origin):
                await self._send(send, _refusal(RefusalCode.INVALID_REQUEST), close=True)
                return
            operation = self._routes.get(scope.get("raw_path"))
            if operation is None:
                await self._send(send, _refusal(RefusalCode.UNSUPPORTED_REMOTE), close=True)
                return
            if scope.get("method") != operation.http_method or scope.get("query_string", b""):
                await self._send(send, _refusal(RefusalCode.INVALID_REQUEST), close=True)
                return
            try:
                # Shared framing rules reject invalid/oversize declarations before
                # asking the peer for its body. Native guard checks raw duplicates
                # that h11 would erase before this scope exists.
                request_body_length(scope["headers"])
                body = bytearray()
                async with asyncio.timeout_at(deadline):
                    while True:
                        event = await receive()
                        if event["type"] == "http.disconnect":
                            raise _Disconnected()
                        if event["type"] != "http.request":
                            raise WireError()
                        chunk = event.get("body", b"")
                        if not isinstance(chunk, bytes):
                            raise WireError()
                        if len(body) + len(chunk) > MAX_ENVELOPE_BYTES:
                            raise WireError("capacity")
                        body.extend(chunk)
                        if not event.get("more_body", False):
                            break
                request = decode_request(operation, scope["headers"], bytes(body),
                                         expected_resource_id=self._resource)
            except WireError as error:
                code = {"capacity": RefusalCode.CAPACITY,
                        "resource_mismatch": RefusalCode.RESOURCE_MISMATCH}.get(error.code, RefusalCode.INVALID_REQUEST)
                await self._send(send, _refusal(code), close=True)
                return
            except TimeoutError:
                # Input was incomplete: no ServiceCall or domain work exists.
                await self._send(send, _refusal(RefusalCode.INVALID_REQUEST), close=True)
                return
            if operation is ConnectionOperation.RESOURCE:
                await self._send(send, self._service.resource())
                return
            disconnected = asyncio.create_task(self._disconnected(receive))
            try:
                # This method only admits/submits. All authority/I/O and canonical
                # execution occur on the service's bounded real worker lanes.
                call = self._service.submit(request)
            except ServiceRefused as error:
                await self._send(send, error.reply(), disconnected=disconnected)
                return
            response = asyncio.create_task(call.response())
            done, _pending = await asyncio.wait((response, disconnected),
                timeout=self._response_wait, return_when=asyncio.FIRST_COMPLETED)
            if disconnected in done:
                raise _Disconnected()
            if response in done:
                reply = response.result()
            else:
                # Only committed acceptance can produce a correlated 202. A
                # no-mapping refusal remains uncertain to an INVOKE client.
                reply = call.accepted_reply()
                if reply is None:
                    call.cancel_before_acceptance()
                    reply = _refusal(RefusalCode.UNAVAILABLE)
            await self._send(send, reply, disconnected=disconnected)
            call.sent()
            sent = True
        except (_Disconnected, OSError, TimeoutError):
            # No user/backend exception text is emitted. Cancellation propagates
            # through finally; neither it nor a failed send cancels real workers.
            return
        finally:
            if call is not None and not sent:
                call.detach()
            auxiliary = [task for task in (response, disconnected) if task is not None]
            for task in auxiliary:
                task.cancel()
            # These receiver-owned tasks lost the race or were already consumed.
            # Their cleanup must not mask the selected response/disconnect or
            # primary cancellation. The real worker is not in this collection.
            if auxiliary:
                await asyncio.gather(*auxiliary, return_exceptions=True)

    @staticmethod
    async def _disconnected(receive):
        # Native Uvicorn's post-EndOfMessage receive blocks until disconnect (or
        # response completion). Any unexpected extra event also fails closed.
        try:
            await receive()
        except OSError:
            return

    async def _send(self, send, reply, *, close=False, disconnected=None):
        if disconnected is not None and disconnected.done():
            raise _Disconnected()
        headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(reply.body)).encode("ascii")),
                   (b"cache-control", b"no-store")]
        if close:
            headers.append((b"connection", b"close"))
        async with asyncio.timeout(self._send_timeout):
            await send({"type": "http.response.start", "status": reply.status, "headers": headers})
            if disconnected is not None and disconnected.done():
                raise _Disconnected()
            # The pinned SDK wakes receive with http.disconnect upon our own
            # response completion too. Successful final ASGI send is completion,
            # not proof that the peer acknowledged receiving the frame.
            await send({"type": "http.response.body", "body": reply.body, "more_body": False})
