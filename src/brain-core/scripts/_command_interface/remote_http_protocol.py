"""Bound raw HTTP heads and hand the original receive deadline to native body reception."""

from __future__ import annotations

import asyncio
import math

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

from brain_connection._protocol import _SINGLETONS, MAX_HEADERS_BYTES, RECEIVE_DEADLINE_SECONDS


MAX_HTTP_HEAD_BYTES = MAX_HEADERS_BYTES
HTTP_RECEIVE_SECONDS = RECEIVE_DEADLINE_SECONDS
_DEADLINE_KEY = "brain.http_receive_deadline"


def receive_deadline(scope: dict) -> float:
    """Read trusted protocol scope state; never start a fresh body timeout."""
    value = scope.get("state", {}).get(_DEADLINE_KEY)
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("The trusted HTTP receive deadline is unavailable.")
    return float(value)


def _raw_head_is_unambiguous(head: bytes) -> bool:
    # h11 folds obsolete continuation lines and collapses identical Content-Length
    # fields/list values. Reject those raw forms before that evidence is erased.
    # h11 still owns all header grammar, framing semantics and body parsing.
    seen = set()
    for line in head.split(b"\r\n")[1:-2]:
        if line.startswith((b" ", b"\t")):
            return False
        name, separator, value = line.partition(b":")
        if not separator:
            continue  # Native h11 owns malformed-field refusal.
        name = name.lower()
        if name in _SINGLETONS:
            if name in seen:
                return False
            seen.add(name)
        if name == b"content-length" and b"," in value:
            return False
    return True


class BrainH11Protocol(H11Protocol):
    """Bound CRLF head collection and preserve native HTTP body ownership.

    Uvicorn 0.53.0 coupling is deliberately local: app, cycle, conn, transport,
    on_response_complete and its keep-alive helper. No private h11 buffer access
    or native request-loop copy is used. The timeout keyword is trusted runner/
    fixture construction only; no request field can select it.
    """

    def __init__(self, config, server_state, app_state, _loop=None, *,
                 receive_timeout_seconds: float = HTTP_RECEIVE_SECONDS):
        if (type(receive_timeout_seconds) not in (int, float)
                or not math.isfinite(receive_timeout_seconds)
                or not 0 < receive_timeout_seconds <= HTTP_RECEIVE_SECONDS):
            raise ValueError("HTTP receive timeout must be positive and at most 30 seconds.")
        super().__init__(config, server_state, app_state, _loop)
        self._receive_seconds = float(receive_timeout_seconds)
        self._head = bytearray()
        self._phase = "closed"
        self._receive_until: float | None = None
        self._header_timer: asyncio.TimerHandle | None = None
        self._application = self.app
        self.app = self._with_receive_deadline

    async def _with_receive_deadline(self, scope, receive, send):
        # A protocol handles only one uncompleted response. Capture this request's
        # deadline before calling the application; a subsequent keep-alive reset
        # cannot change this scope's value. This also works with eager task start.
        if self._receive_until is None:
            raise RuntimeError("HTTP receive deadline was not established.")
        scope.setdefault("state", {})[_DEADLINE_KEY] = self._receive_until
        await self._application(scope, receive, send)

    def _cancel_header_timer(self):
        if self._header_timer is not None:
            self._header_timer.cancel()
            self._header_timer = None

    def _begin_head(self):
        self._cancel_header_timer()
        self._head.clear()
        self._phase = "head"
        self._receive_until = self.loop.time() + self._receive_seconds
        self._header_timer = self.loop.call_at(self._receive_until, self._header_expired)

    def _header_expired(self):
        self._header_timer = None
        if self._phase == "head":
            self._close_transport()

    def _close_transport(self):
        # Fixed transport refusal only: never include header bytes or secrets in
        # a log/error. Closing transport does not close a logical Brain owner.
        self._cancel_header_timer()
        self._head.clear()
        self._phase = "closed"
        if self.transport is not None and not self.transport.is_closing():
            self.transport.close()

    def connection_made(self, transport):
        """Start the HTTP receive clock after the native TLS connection is established."""
        super().connection_made(transport)
        if not self.transport.is_closing():
            self._begin_head()

    def data_received(self, data: bytes):
        """Bound the raw request head before forwarding untouched body bytes to h11."""
        if self._phase == "closed" or self.transport.is_closing() or not data:
            return
        if self._phase == "waiting-response":
            self._close_transport()  # Any next request here would be pipelined.
            return
        if self._phase != "head":
            self._forward_current(data)
            return
        if self.loop.time() >= self._receive_until:
            self._close_transport()
            return
        # Native idle keep-alive must not replace the absolute head deadline.
        # Cancel it on incoming bytes even though h11 has not received them yet.
        self._unset_keepalive_if_required()
        old_length = len(self._head)
        consumed = min(len(data), MAX_HTTP_HEAD_BYTES - old_length)
        self._head.extend(data[:consumed])
        delimiter = self._head.find(b"\r\n\r\n", max(0, old_length - 3))
        if delimiter < 0:
            if len(self._head) == MAX_HTTP_HEAD_BYTES or consumed < len(data):
                self._close_transport()
            return
        # The only lexical policy beyond finding the delimiter: CRLF only.
        # h11 still validates the actual HTTP request line/field grammar.
        head_end = delimiter + 4
        line_content = bytes(self._head[:head_end]).replace(b"\r\n", b"")
        if (b"\r" in line_content or b"\n" in line_content
                or not _raw_head_is_unambiguous(bytes(self._head[:head_end]))):
            self._close_transport()
            return
        prefix = bytes(self._head)  # At most 16 KiB, including any body prefix.
        self._head.clear()
        self._phase = "request"
        self._cancel_header_timer()
        self._forward_current(prefix)
        if consumed < len(data) and self._phase != "closed":
            # The cap was established before touching this coalesced remainder.
            self._forward_current(data[consumed:])

    def _forward_current(self, data: bytes):
        if self._phase == "waiting-response":
            self._close_transport()
            return
        super().data_received(data)
        if self.transport.is_closing():
            self._close_transport()
            return
        if self.conn.their_state in (h11.DONE, h11.MUST_CLOSE):
            # Only h11 can establish where this body/trailer ends. Public
            # trailing_data here is unprocessed data after the current message.
            if self.conn.trailing_data[0]:
                self._close_transport()
            else:
                self._phase = "waiting-response"
                if self.conn.their_state is h11.DONE:
                    # Native PAUSED normally stops reads until the response. We
                    # must observe (and reject) next-request bytes during that
                    # interval instead of hiding them in the OS receive buffer.
                    # The completed body is never parsed or buffered here.
                    self.flow.resume_reading()

    def on_response_complete(self):
        """Reset only a fully consumed, unpipelined request; close early body responses."""
        if self.transport.is_closing():
            self._close_transport()
        elif (self.conn.our_state is not h11.DONE or self.conn.their_state is not h11.DONE
              or self.conn.trailing_data[0]):
            # Never let native EndOfMessage's early-response auto-advance create
            # a second unguarded scope after an unread/rejected body.
            self._close_transport()
        else:
            self._begin_head()
        # Count the response and reuse the native clean-cycle transition. If we
        # closed above, the native implementation returns before advancing.
        super().on_response_complete()

    def connection_lost(self, exc):
        """Discard this connection's timers and head bytes without ending Brain owners."""
        self._cancel_header_timer()
        self._head.clear()
        self._phase = "closed"
        self._unset_keepalive_if_required()
        super().connection_lost(exc)

    def shutdown(self):
        """Stop head reception while native shutdown preserves its current response policy."""
        self._cancel_header_timer()
        self._head.clear()
        super().shutdown()
        if self.transport.is_closing():
            self._phase = "closed"
