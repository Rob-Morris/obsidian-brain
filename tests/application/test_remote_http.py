"""Bounded HTTP reception and actual accepted-worker ownership over TLS."""

from threading import Event
import pytest
from brain_connection import EntrySurface
from brain_connection._protocol import (ConnectionOperation as Operation, decode_response,
    ResultResponse, OperationStateResponse, RefusalCode, decode_refusal, MAX_ENVELOPE_BYTES)
from remote_test_support import hosted, service_host, service_receive, service_wait_accepted

import asyncio
import json
from contextlib import suppress


from brain_connection import ConnectionProfile
from brain_connection._protocol import encode_object, owner_headers
from _command_interface.remote_http import RemoteHTTPApplication
from _command_interface.remote_service import ServiceCall


def http_fixture(service_host, *, wait=1):
    profile = ConnectionProfile(service_host.hosted.resource, "https://127.0.0.1/brain", "operator-https")
    return RemoteHTTPApplication(service_host.service, profile=profile, response_wait_seconds=wait)


def http_headers(fixture, operation, payload, opened=None):
    body = b"" if payload is None else encode_object(payload)
    values = []
    if operation is not Operation.RESOURCE:
        values.extend([(b"authorization", ("Bearer " + fixture.hosted.credentials["one"].bearer).encode()),
            (b"brain-resource-id", fixture.hosted.resource.encode()), (b"brain-credential-surface", b"mcp")])
        values.extend((key.lower().encode(), value.encode()) for key, value in owner_headers(operation,
            owner_id=None if opened is None else opened.owner_id,
            owner_proof=None if opened is None else opened.live_proof, payload=payload).items())
    if payload is not None:
        values.extend([(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())])
    return values, body


async def http_events(app, *, operation=Operation.RESOURCE, headers=(), body=b"", events=None,
                      path=None, method=None, query=b"", deadline=None, sender=None):
    queue = asyncio.Queue()
    if events is None:
        events = [{"type": "http.request", "body": body, "more_body": False}]
    for event in events:
        queue.put_nowait(event)
    headers = list(headers)
    if not any(name.lower() == b"host" for name, _value in headers):
        headers.insert(0, (b"host", b"127.0.0.1"))
    scope = {"type": "http", "http_version": "1.1", "scheme": "https",
        "raw_path": path if path is not None else b"/brain/" + operation.value.encode(),
        "method": method or ("GET" if operation in {Operation.RESOURCE, Operation.CATALOGUE} else "POST"),
        "query_string": query, "headers": list(headers),
        "state": {"brain.http_receive_deadline": asyncio.get_running_loop().time() + 1 if deadline is None else deadline}}
    sent = []
    async def send(event):
        sent.append(event)
        if sender is not None:
            await sender(event)
        if event["type"] == "http.response.body":
            # Native Uvicorn also wakes receive after our own final response.
            queue.put_nowait({"type": "http.disconnect"})
            await asyncio.sleep(0)
    await app(scope, queue.get, send)
    return sent


@pytest.mark.parametrize("path,method,query", [(b"/v1/resource", "GET", b""),
    (b"/brain%2fv1/resource", "GET", b""), (b"/brain/v1/resource", "POST", b""),
    (b"/brain/v1/resource", "GET", b"ignored=1")])
def test_http_fixed_routes_refuse_without_service_admission(service_host, monkeypatch, path, method, query):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("route admitted domain work"))
    sent = asyncio.run(http_events(app, path=path, method=method, query=query))
    assert sent[0]["status"] in (400, 404)
    assert (b"connection", b"close") in sent[0]["headers"]


@pytest.mark.parametrize("headers,body", [
    ([(b"content-length", b"1048577")], b""),
    ([(b"content-length", b"0"), (b"transfer-encoding", b"chunked")], b""),
    ([(b"content-length", b"0"), (b"content-length", b"0")], b""),
    ([(b"content-encoding", b"gzip")], b""),
    ([(b"content-type", b"application/json")], '{}'.encode('utf-16')),
    ([(b"content-type", b"application/json")], b'{"surface":"mcp","surface":"cli"}'),
    ([(b"content-type", b"application/json")], b'{"surface":"mcp","extra":"\\ud800"}'),
])
def test_http_invalid_complete_input_never_submits(service_host, monkeypatch, headers, body):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("invalid input admitted work"))
    sent = asyncio.run(http_events(app, operation=Operation.OPEN_OWNER, headers=headers, body=body))
    assert sent[0]["status"] in (400, 429)
    assert service_host.service._calls == set()


def test_http_chunked_cumulative_body_limit_refuses_before_submission(service_host, monkeypatch):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("oversize body admitted work"))
    chunk = b"x" * (MAX_ENVELOPE_BYTES // 2)
    events = [{"type": "http.request", "body": chunk, "more_body": True},
              {"type": "http.request", "body": chunk, "more_body": True},
              {"type": "http.request", "body": b"x", "more_body": False}]
    sent = asyncio.run(http_events(app, operation=Operation.OPEN_OWNER,
        headers=[(b"transfer-encoding", b"chunked"), (b"content-type", b"application/json")], events=events))
    assert sent[0]["status"] == 429
    assert (b"connection", b"close") in sent[0]["headers"]
    assert not service_host.service._calls


@pytest.mark.parametrize("stop", [False, True])
def test_http_unmapped_timeout_or_attached_shutdown_prevents_pending_acceptance(service_host, monkeypatch, stop):
    fixture, entered, release = service_host, Event(), Event()
    app = http_fixture(fixture, wait=1 if stop else .03)
    if stop:
        monkeypatch.setattr(ServiceCall, "accepted_reply",
            lambda _: pytest.fail("attached shutdown reached the response-timeout fallback"))
    opened = fixture.hosted.open()
    verify = fixture.hosted.resolver.verify_credential
    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(4)
        return verify(*args, **kwargs)
    monkeypatch.setattr(fixture.hosted.resolver, "verify_credential", pause)
    invocation = fixture.invocation()
    headers, body = http_headers(fixture, Operation.INVOKE, invocation.to_wire(), opened)
    async def run():
        task = asyncio.create_task(http_events(app, operation=Operation.INVOKE, headers=headers, body=body))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0)
            if stop:
                fixture.service.stop()
                release.set()
            sent = await asyncio.wait_for(task, 2)
            assert sent[0]["status"] == 503
            refusal = decode_refusal(Operation.INVOKE, 503, sent[-1]["body"])
            assert refusal.code is RefusalCode.UNAVAILABLE
            if not stop:
                assert fixture.service._used["normal"] == 1  # Real verification is still running.
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with asyncio.timeout(2):
            while fixture.service._calls:
                await asyncio.sleep(0)
    asyncio.run(run())
    with fixture.journal._transaction(write=False) as connection:
        assert connection.execute("SELECT COUNT(*) FROM invocations").fetchone()[0] == 0
    assert "exactly-once" not in fixture.note.read_text()


def test_http_original_receive_deadline_and_peer_disconnect_never_submit(service_host, monkeypatch):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("incomplete input admitted work"))
    async def run():
        sent = await http_events(app, operation=Operation.OPEN_OWNER, events=[],
            deadline=asyncio.get_running_loop().time() + .02)
        assert sent[0]["status"] == 400
        assert await http_events(app, events=[{"type": "http.disconnect"}]) == []
    asyncio.run(run())


def test_http_real_effect_final_response_releases_receiver_and_roundtrips(service_host, monkeypatch):
    observations = []
    native_sent, native_detach = ServiceCall.sent, ServiceCall.detach
    def sent(call):
        observations.append("sent")
        native_sent(call)
    def detach(call):
        observations.append("detach")
        native_detach(call)
    monkeypatch.setattr(ServiceCall, "sent", sent)
    monkeypatch.setattr(ServiceCall, "detach", detach)
    app = http_fixture(service_host)
    opened = service_host.hosted.open()
    invocation = service_host.invocation()
    headers, body = http_headers(service_host, Operation.INVOKE, invocation.to_wire(), opened)
    sent = asyncio.run(http_events(app, operation=Operation.INVOKE, headers=headers, body=body))
    result = decode_response(Operation.INVOKE, sent[-1]["body"])
    assert isinstance(result, ResultResponse) and not result.is_error
    assert service_host.note.read_text().count("exactly-once") == 1
    assert not service_host.service._calls
    assert observations == ["sent"]


@pytest.mark.parametrize("cancel", [False, True])
def test_http_send_failure_or_cancellation_detaches_without_replaying_effect(service_host, monkeypatch, cancel):
    observations = []
    native_sent, native_detach = ServiceCall.sent, ServiceCall.detach
    def sent(call):
        observations.append("sent")
        native_sent(call)
    def detach(call):
        observations.append("detach")
        native_detach(call)
    monkeypatch.setattr(ServiceCall, "sent", sent)
    monkeypatch.setattr(ServiceCall, "detach", detach)
    app = http_fixture(service_host)
    opened = service_host.hosted.open()
    invocation = service_host.invocation()
    headers, body = http_headers(service_host, Operation.INVOKE, invocation.to_wire(), opened)
    async def sender(event):
        if event["type"] == "http.response.body":
            if cancel:
                raise asyncio.CancelledError()
            raise OSError("closed fixture socket")
    async def run():
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await http_events(app, operation=Operation.INVOKE, headers=headers, body=body, sender=sender)
        else:
            await http_events(app, operation=Operation.INVOKE, headers=headers, body=body, sender=sender)
    asyncio.run(run())
    assert service_host.note.read_text().count("exactly-once") == 1
    assert not service_host.service._calls
    assert observations == ["detach"]


from connection_test_support import http_native_tls


async def http_native_reply(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
    lines = head[:-4].split(b"\r\n")
    fields = dict(line.lower().split(b":", 1) for line in lines[1:])
    body = await asyncio.wait_for(reader.readexactly(int(fields[b"content-length"])), 2)
    return int(lines[0].split()[1]), body


async def http_native_connect(address):
    port, context = address
    return await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port,
        ssl=context, server_hostname="127.0.0.1"), 2)


def test_http_native_tls_valid_resource_and_incomplete_body_cannot_dispatch(service_host, tmp_path, monkeypatch):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("incomplete request admitted work"))
    async def run():
        async with http_native_tls(tmp_path, app, receive_seconds=.2) as address:
            reader, writer = await http_native_connect(address)
            try:
                writer.write(b"GET /brain/v1/resource HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                await writer.drain()
                status, body = await http_native_reply(reader)
                assert status == 200 and json.loads(body)["resource_id"] == service_host.hosted.resource
                writer.write(b"POST /brain/v1/owners HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: 1\r\n\r\n")
                await writer.drain()
                assert (await http_native_reply(reader))[0] == 400
                assert await asyncio.wait_for(reader.read(), 2) == b""
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
    asyncio.run(run())


def test_http_native_disconnect_after_accept_keeps_real_worker_until_finalisation(service_host, tmp_path, monkeypatch):
    fixture, entered, release = service_host, Event(), Event()
    app = http_fixture(fixture)
    opened = fixture.hosted.open()
    composer = fixture.hosted.manager._owners[opened.owner_id].composer
    native = composer.compose
    def pause(*args, **kwargs):
        if kwargs["command_id"] == "document.write-body":
            entered.set()
            assert release.wait(5)
        return native(*args, **kwargs)
    monkeypatch.setattr(composer, "compose", pause)
    invocation = fixture.invocation()
    headers, body = http_headers(fixture, Operation.INVOKE, invocation.to_wire(), opened)
    async def run():
        async with http_native_tls(tmp_path, app) as address:
            _reader, writer = await http_native_connect(address)
            try:
                head = b"POST /brain/v1/invocations HTTP/1.1\r\nHost: 127.0.0.1\r\n" + b"".join(
                    name + b": " + value + b"\r\n" for name, value in headers) + b"\r\n"
                writer.write(head + body)
                await writer.drain()
                async with asyncio.timeout(2):
                    while not entered.is_set():
                        await asyncio.sleep(0)
                writer.close()
                await writer.wait_closed()
                async with asyncio.timeout(2):
                    while True:
                        with fixture.service._lock:
                            calls = tuple(fixture.service._calls)
                            detached = calls and all(call._receiver_done for call in calls)
                        if detached:
                            break
                        await asyncio.sleep(0)
                assert len(calls) == 1 and not calls[0]._worker_done
                assert fixture.hosted.manager.close(owner_id=opened.owner_id, live_proof=opened.live_proof,
                    bearer=fixture.hosted.credentials["one"].bearer, surface=EntrySurface.MCP).state == "draining"
            finally:
                release.set()
                writer.close()
            async with asyncio.timeout(2):
                while fixture.service._calls:
                    await asyncio.sleep(0)
        assert fixture.note.read_text().count("exactly-once") == 1
    asyncio.run(run())


def test_http_accepted_response_does_not_release_active_worker(service_host, monkeypatch):
    fixture, entered, release = service_host, Event(), Event()
    app = http_fixture(fixture, wait=1)
    opened = fixture.hosted.open()
    composer = fixture.hosted.manager._owners[opened.owner_id].composer
    native = composer.compose
    def pause(*args, **kwargs):
        if kwargs["command_id"] == "document.write-body":
            entered.set()
            assert release.wait(5)
        return native(*args, **kwargs)
    monkeypatch.setattr(composer, "compose", pause)
    invocation = fixture.invocation()
    headers, body = http_headers(fixture, Operation.INVOKE, invocation.to_wire(), opened)
    async def run():
        task = asyncio.create_task(http_events(app, operation=Operation.INVOKE, headers=headers, body=body))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0)
            assert not task.done()
            sent = await asyncio.wait_for(task, 2)
            assert sent[0]["status"] == 202
            frame = decode_response(Operation.INVOKE, sent[-1]["body"])
            assert isinstance(frame, OperationStateResponse) and frame.state == "pending"
            assert (frame.sequence, frame.request_digest) == (1, invocation.request_digest)
            with fixture.service._lock:
                calls = tuple(fixture.service._calls)
                assert len(calls) == 1 and calls[0]._receiver_done and not calls[0]._worker_done
                assert fixture.service._used["normal"] == 1
        finally:
            release.set()
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        async with asyncio.timeout(2):
            while fixture.service._calls:
                await asyncio.sleep(0)
    asyncio.run(run())
    assert fixture.note.read_text().count("exactly-once") == 1


def test_http_excessive_declaration_refuses_before_reading_any_body(service_host, monkeypatch):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("oversize head admitted work"))
    async def run():
        scope = {"type": "http", "raw_path": b"/brain/v1/owners", "method": "POST",
            "query_string": b"", "headers": [(b"host", b"127.0.0.1"), (b"content-length", b"1048577")],
            "state": {"brain.http_receive_deadline": asyncio.get_running_loop().time() + 1}}
        async def receive():
            pytest.fail("oversize declaration read body before refusal")
        messages = []
        async def send(event):
            messages.append(event)
        await app(scope, receive, send)
        assert messages[0]["status"] == 429
        assert (b"connection", b"close") in messages[0]["headers"]
    asyncio.run(run())


@pytest.mark.parametrize("headers", [
    [(b"host", b"other.example")],
    [(b"host", b"127.0.0.1"), (b"host", b"127.0.0.1")],
    [(b"host", b"127.0.0.1:444")],
    [(b"host", b"user@127.0.0.1")],
    [(b"host", b"127.0.0.1/path")],
    [(b"host", b"127.0.0.1"), (b"origin", b"https://other.example")],
    [(b"host", b"127.0.0.1"), (b"origin", b"null")],
    [(b"host", b"127.0.0.1"), (b"origin", b"http://127.0.0.1")],
    [(b"host", b"127.0.0.1"), (b"origin", b"https://127.0.0.1/")],
    [(b"host", b"127.0.0.1"), (b"origin", b"https://127.0.0.1"), (b"origin", b"https://127.0.0.1")],
    [(b"host", b"other.example"), (b"x-forwarded-host", b"127.0.0.1")],
])
def test_http_configured_authority_and_origin_refuse_before_body_or_domain(service_host, monkeypatch, headers):
    app = http_fixture(service_host)
    monkeypatch.setattr(service_host.service, "submit", lambda *_: pytest.fail("bad authority admitted domain work"))
    async def run():
        scope = {"type": "http", "raw_path": b"/brain/v1/owners", "method": "POST",
            "query_string": b"", "headers": headers,
            "state": {"brain.http_receive_deadline": asyncio.get_running_loop().time() + 1}}
        async def receive():
            pytest.fail("bad authority began body receive")
        messages = []
        async def send(event):
            messages.append(event)
        await app(scope, receive, send)
        assert messages[0]["status"] == 400
        assert (b"connection", b"close") in messages[0]["headers"]
    asyncio.run(run())


@pytest.mark.parametrize("headers", [
    [(b"host", b"127.0.0.1")],
    [(b"host", b"127.0.0.1:443")],
    [(b"host", b"127.0.0.1"), (b"origin", b"https://127.0.0.1")],
    [(b"host", b"127.0.0.1:443"), (b"origin", b"https://127.0.0.1:443")],
    [(b"host", b"127.0.0.1"), (b"x-forwarded-host", b"other.example"), (b"x-forwarded-proto", b"http")],
])
def test_http_authority_uses_configured_https_origin_not_forwarded_identity(service_host, headers):
    sent = asyncio.run(http_events(http_fixture(service_host), headers=headers))
    assert sent[0]["status"] == 200
    assert json.loads(sent[-1]["body"])["resource_id"] == service_host.hosted.resource


def test_http_missing_host_refuses_before_resource_disclosure(service_host):
    async def run():
        app = http_fixture(service_host)
        scope = {"type": "http", "raw_path": b"/brain/v1/resource", "method": "GET",
            "headers": [], "query_string": b"",
            "state": {"brain.http_receive_deadline": asyncio.get_running_loop().time() + 1}}
        async def receive():
            pytest.fail("missing Host began body receive")
        messages = []
        async def send(event):
            messages.append(event)
        await app(scope, receive, send)
        assert messages[0]["status"] == 400
        assert service_host.hosted.resource.encode() not in messages[-1]["body"]
    asyncio.run(run())


def test_native_tls_fixture_closes_socket_if_application_factory_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import connection_test_support as support
    sockets = []
    native_socket = support.socket.socket
    def allocated():
        selected = native_socket()
        sockets.append(selected)
        return selected
    monkeypatch.setattr(support, "socket", SimpleNamespace(socket=allocated))
    def failed_factory(_port):
        raise RuntimeError("controlled application factory failure")
    async def run():
        with pytest.raises(RuntimeError, match="controlled application"):
            async with support.http_native_tls(tmp_path, None, app_factory=failed_factory):
                pytest.fail("failed factory yielded a server")
    asyncio.run(run())
    assert len(sockets) == 1 and sockets[0].fileno() == -1
