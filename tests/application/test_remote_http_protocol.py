"""Pinned native HTTP framing, receive deadlines and sequential TLS requests."""

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import logging
import socket
import ssl

import pytest
import uvicorn
from uvicorn.server import ServerState

from _command_interface.remote_http_protocol import (
    BrainH11Protocol, MAX_HTTP_HEAD_BYTES, receive_deadline,
)
from connection_test_support import TestAuthority


@pytest.fixture(autouse=True)
def preserve_native_logger_configuration():
    loggers = [logging.getLogger(name) for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")]
    saved = [(logger, logger.level, list(logger.handlers), logger.propagate) for logger in loggers]
    yield
    for logger, level, handlers, propagate in saved:
        logger.setLevel(level)
        logger.handlers = handlers
        logger.propagate = propagate


class ClockHandle:
    def __init__(self, when, callback):
        self.when = when
        self.callback = callback
        self.cancelled = False
        self.called = False

    def cancel(self):
        self.cancelled = True


class ClockLoop:
    """Only the timer surface used before a parsed request exists."""

    def __init__(self):
        self.now = 100.0
        self.handles = []

    def time(self):
        return self.now

    def call_at(self, when, callback):
        handle = ClockHandle(when, callback)
        self.handles.append(handle)
        return handle

    def call_later(self, delay, callback):
        return self.call_at(self.now + delay, callback)

    def advance(self, instant):
        self.now = instant
        for handle in sorted(tuple(self.handles), key=lambda value: value.when):
            if not handle.cancelled and not handle.called and handle.when <= instant:
                handle.called = True
                handle.callback()


class TestTransport:
    __test__ = False

    def __init__(self):
        self.closed = False
        self.writes = []

    def get_extra_info(self, name, default=None):
        return {"sockname": ("127.0.0.1", 1234), "peername": ("127.0.0.1", 5678)}.get(name, default)

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    def write(self, data):
        self.writes.append(data)

    def pause_reading(self):
        pass

    def resume_reading(self):
        pass


async def unused_application(_scope, _receive, _send):
    pytest.fail("incomplete/oversized head reached the application")


def unit_protocol():
    loop = ClockLoop()
    config = uvicorn.Config(unused_application, http=BrainH11Protocol, ws="none", interface="asgi3",
                            lifespan="off", log_config=None, log_level=None, access_log=False)
    protocol = BrainH11Protocol(config, ServerState(), {}, _loop=loop)
    transport = TestTransport()
    protocol.connection_made(transport)
    return protocol, transport, loop


def test_public_config_selects_pinned_protocol_class():
    assert uvicorn.__version__ == "0.53.0", "Review protocol hooks before changing the SDK pin"
    config = uvicorn.Config(unused_application, http=BrainH11Protocol, ws="none", interface="asgi3",
                            lifespan="off", log_config=None, log_level=None, access_log=False)
    config.load()
    assert config.http_protocol_class is BrainH11Protocol


def test_initial_and_dribbled_headers_have_one_absolute_deadline():
    protocol, transport, loop = unit_protocol()
    for instant, part in ((105, b"G"), (115, b"ET /"), (129, b" HTTP/1.1\r\nHost: x\r\n\r")):
        loop.advance(instant)
        protocol.data_received(part)
        assert not transport.closed
        assert protocol._receive_until == 130
        assert len([handle for handle in loop.handles if not handle.cancelled and not handle.called]) == 1
    loop.advance(130)
    assert transport.closed and not protocol._head


def test_large_complete_head_and_no_terminator_never_reach_native_parser(monkeypatch):
    from uvicorn.protocols.http.h11_impl import H11Protocol
    def forbidden(*_args):
        pytest.fail("raw head exceeded guard before native parsing")
    monkeypatch.setattr(H11Protocol, "data_received", forbidden)
    for content in (b"x" * (1024 * 1024),
                    b"GET / HTTP/1.1\r\nX: " + b"x" * MAX_HTTP_HEAD_BYTES + b"\r\n\r\n"):
        protocol, transport, _loop = unit_protocol()
        protocol.data_received(content)
        assert transport.closed and not protocol._head


@pytest.mark.parametrize("finish", ["connection_lost", "shutdown"])
def test_disconnect_and_shutdown_cancel_owned_head_timer(finish):
    protocol, transport, loop = unit_protocol()
    protocol.data_received(b"GET / HTTP/1.1\r\n")
    if finish == "connection_lost":
        protocol.connection_lost(None)
    else:
        protocol.shutdown()
    assert transport.closed and not protocol._head
    assert all(handle.cancelled for handle in loop.handles)
    loop.advance(200)
    assert protocol._header_timer is None


@pytest.mark.parametrize("value", [None, True, float("nan"), "30"])
def test_body_deadline_requires_trusted_finite_scope_state(value):
    with pytest.raises(ValueError):
        receive_deadline({"state": {"brain.http_receive_deadline": value}})


class RecordingApplication:
    def __init__(self, *, release=None, early_reply=False):
        self.scopes = []
        self.bodies = []
        self.deadlines = []
        self.header_seen = asyncio.Event()
        self.body_seen = asyncio.Event()
        self.finished = asyncio.Event()
        self.release = release
        self.early_reply = early_reply

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope["path"])
        deadline = receive_deadline(scope)
        self.deadlines.append(deadline)
        self.header_seen.set()
        if self.early_reply:
            # Deliberately omit Connection: close: the protocol itself must
            # forbid the native unread-body auto-advance path.
            await send({"type": "http.response.start", "status": 400,
                        "headers": [(b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        body = bytearray()
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    chunk = event.get("body", b"")
                    if len(body) + len(chunk) > 1024 * 1024:
                        await send({"type": "http.response.start", "status": 413,
                                    "headers": [(b"content-length", b"0"), (b"connection", b"close")]})
                        await send({"type": "http.response.body", "body": b""})
                        return
                    body.extend(chunk)
                    if not event.get("more_body", False):
                        break
        except TimeoutError:
            await send({"type": "http.response.start", "status": 408,
                        "headers": [(b"content-length", b"0"), (b"connection", b"close")]})
            await send({"type": "http.response.body", "body": b""})
            return
        self.bodies.append(bytes(body))
        self.body_seen.set()
        if self.release is not None:
            await self.release.wait()
        payload = hashlib.sha256(body).hexdigest().encode("ascii")
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-length", str(len(payload)).encode("ascii"))]})
        await send({"type": "http.response.body", "body": payload})
        self.finished.set()


@asynccontextmanager
async def tls_service(tmp_path, app, *, timeout=5.0):
    authority = TestAuthority.create()
    leaf = authority.issue(tmp_path / "leaf")
    initial_deadlines = []
    class FixtureProtocol(BrainH11Protocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, receive_timeout_seconds=timeout, **kwargs)

        def connection_made(self, transport):
            super().connection_made(transport)
            initial_deadlines.append(self._receive_until)

    def tls_context(_config, default):
        context = default()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, http=FixtureProtocol, http2=False, ws="none", interface="asgi3",
        lifespan="off", loop="asyncio", workers=1, reload=False, proxy_headers=False,
        forwarded_allow_ips="", h11_max_incomplete_event_size=MAX_HTTP_HEAD_BYTES,
        timeout_keep_alive=1, timeout_graceful_shutdown=1,
        ssl_certfile=str(leaf.certificate), ssl_keyfile=str(leaf.key), ssl_context_factory=tls_context,
        log_config=None, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(3):
            while not server.started:
                if task.done():
                    task.result()
                    pytest.fail("native TLS fixture stopped before startup")
                await asyncio.sleep(0.01)
        context = ssl.create_default_context(cadata=authority.pem)
        yield SimpleTLSAddress(port, context, initial_deadlines)
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 3)
        finally:
            sock.close()


class SimpleTLSAddress:
    def __init__(self, port, context, deadlines):
        self.port, self.context, self.deadlines = port, context, deadlines


@asynccontextmanager
async def connect(address):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(
        "127.0.0.1", address.port, ssl=address.context, server_hostname="127.0.0.1"), 2)
    try:
        yield reader, writer
    finally:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 1)


async def reply(reader):
    header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    lines = header[:-4].split(b"\r\n")
    fields = dict(line.split(b":", 1) for line in lines[1:])
    length = next(int(value) for name, value in fields.items() if name.lower() == b"content-length")
    body = await asyncio.wait_for(reader.readexactly(length), 2)
    return int(lines[0].split()[1]), body


async def closed(reader):
    try:
        return await asyncio.wait_for(reader.read(), 2)
    except OSError:
        return b""


def test_real_tls_initial_slow_header_and_complete_oversize_are_refused(tmp_path):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app, timeout=0.2) as address:
            async with connect(address) as (reader, _writer):
                assert await closed(reader) == b""
            async with connect(address) as (reader, writer):
                writer.write(b"GET / HTTP/1.1\r\nHost: x\r\nX: " + b"x" * MAX_HTTP_HEAD_BYTES + b"\r\n\r\n")
                await writer.drain()
                assert await closed(reader) == b""
        assert app.scopes == []
    asyncio.run(run())


def test_real_tls_exact_bound_split_delimiter_and_sequential_keepalive(tmp_path):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                prefix = b"GET /one HTTP/1.1\r\nHost: x\r\nX: "
                head = prefix + b"x" * (MAX_HTTP_HEAD_BYTES - len(prefix) - 4) + b"\r\n\r\n"
                assert len(head) == MAX_HTTP_HEAD_BYTES
                for part in (head[:-3], head[-3:-2], head[-2:-1], head[-1:]):
                    writer.write(part)
                    await writer.drain()
                    await asyncio.sleep(0)
                assert (await reply(reader))[0] == 200
                writer.write(b"GET /two HTTP/1.1\r\nHost: x\r\n\r\n")
                await writer.drain()
                assert (await reply(reader))[0] == 200
        assert app.scopes == ["/one", "/two"]
        assert app.deadlines[0] == address.deadlines[0]
        assert app.deadlines[1] > app.deadlines[0]
    asyncio.run(run())


@pytest.mark.parametrize("chunked", [False, True])
def test_real_tls_body_grammar_and_coalesced_data_remain_owned_by_h11(tmp_path, chunked):
    async def run():
        app = RecordingApplication()
        body = b"\r\n\r\nGET /not-a-request HTTP/1.1\r\n" + b"x" * (1024 * 1024 - 64)
        if chunked:
            framing = b"Transfer-Encoding: chunked\r\n"
            encoded = hex(len(body))[2:].encode() + b"\r\n" + body + b"\r\n0\r\nX-Trailer: yes\r\n\r\n"
        else:
            framing = b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            encoded = body
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"POST /body HTTP/1.1\r\nHost: x\r\n" + framing + b"\r\n" + encoded)
                await writer.drain()
                assert await reply(reader) == (200, hashlib.sha256(body).hexdigest().encode())
        assert app.bodies == [body] and app.scopes == ["/body"]
    asyncio.run(run())


def test_real_tls_body_uses_original_header_deadline(tmp_path):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app, timeout=0.2) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"POST /body HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n\r\n")
                await writer.drain()
                await asyncio.wait_for(app.header_seen.wait(), 1)
                assert app.deadlines == [address.deadlines[0]]  # No new body budget.
                assert (await reply(reader))[0] == 408
                assert await closed(reader) == b""
        assert app.bodies == []
    asyncio.run(run())


def test_real_tls_receive_deadline_does_not_cancel_long_application_wait(tmp_path):
    async def run():
        release = asyncio.Event()
        app = RecordingApplication(release=release)
        async with tls_service(tmp_path, app, timeout=0.2) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"GET /long HTTP/1.1\r\nHost: x\r\n\r\n")
                await writer.drain()
                response = asyncio.create_task(reply(reader))
                try:
                    await asyncio.wait_for(app.body_seen.wait(), 1)
                    await asyncio.sleep(0.3)
                    assert not response.done()
                finally:
                    release.set()
                assert (await asyncio.wait_for(response, 2))[0] == 200
                assert app.finished.is_set()
    asyncio.run(run())


def test_real_tls_pipeline_refusal_does_not_cancel_started_first_request(tmp_path):
    async def run():
        release = asyncio.Event()
        app = RecordingApplication(release=release)
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"GET /first HTTP/1.1\r\nHost: x\r\n\r\n")
                await writer.drain()
                try:
                    await asyncio.wait_for(app.body_seen.wait(), 1)
                    writer.write(b"GET /second HTTP/1.1\r\nHost: x\r\n\r\n")
                    await writer.drain()
                    assert await closed(reader) == b""
                finally:
                    release.set()
                await asyncio.wait_for(app.finished.wait(), 1)
        assert app.scopes == ["/first"]
    asyncio.run(run())


def test_real_tls_coalesced_pipeline_never_creates_second_scope(tmp_path):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"GET /first HTTP/1.1\r\nHost: x\r\n\r\n"
                             b"GET /second HTTP/1.1\r\nHost: x\r\n\r\n")
                await writer.drain()
                await closed(reader)
        assert "/second" not in app.scopes and len(app.scopes) <= 1
    asyncio.run(run())


def test_real_tls_early_response_closes_before_native_unread_body_cycle_advance(tmp_path):
    async def run():
        app = RecordingApplication(early_reply=True)
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"POST /early HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n")
                await writer.drain()
                assert (await reply(reader))[0] == 400
                with suppress(OSError):
                    writer.write(b"bodyGET /second HTTP/1.1\r\nHost: x\r\n\r\n")
                    await writer.drain()
                assert await closed(reader) == b""
        assert app.scopes == ["/early"]
    asyncio.run(run())


def test_real_tls_bare_lf_and_native_invalid_grammar_do_not_leak_headers(tmp_path, caplog):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app) as address:
            for head in (b"GET / HTTP/1.1\nHost: x\nAuthorization: Bearer private-marker\r\n\r\n",
                         b"GET / HTTP/1.1\r\nHost: x\r\nBad-Field\r\nAuthorization: Bearer private-marker\r\n\r\n"):
                async with connect(address) as (reader, writer):
                    writer.write(head)
                    await writer.drain()
                    response = await closed(reader)
                    assert b"private-marker" not in response
        assert app.scopes == []
    asyncio.run(run())
    assert "private-marker" not in caplog.text


@pytest.mark.parametrize("fields", [
    b"Content-Length: 0\r\nContent-Length: 0\r\n",
    b"Content-Length: 0, 0\r\n",
    b"Content-Length: 0\r\n , 0\r\n",
    b"Authorization: Bearer private-marker\r\nAuthorization: Bearer private-marker\r\n",
    b"X: one\r\n two\r\n",
])
def test_real_tls_raw_normalization_ambiguities_are_refused_before_asgi(tmp_path, fields, caplog):
    async def run():
        app = RecordingApplication()
        async with tls_service(tmp_path, app) as address:
            async with connect(address) as (reader, writer):
                writer.write(b"POST /raw HTTP/1.1\r\nHost: x\r\n" + fields + b"\r\n")
                await writer.drain()
                assert await closed(reader) == b""
        assert app.scopes == [] and app.bodies == []
    asyncio.run(run())
    assert "private-marker" not in caplog.text
