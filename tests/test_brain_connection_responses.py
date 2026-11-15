"""Controlled HTTP-stream failure cases alongside the real TLS integration suite."""

import asyncio
import json
from uuid import uuid4

import httpx2
import pytest

from brain_connection import (ConnectionFailure, ConnectionOperation, ConnectionProfile,
                              EndpointConnection, EntrySurface, RemoteCredential)
from brain_connection import _transport
from brain_connection._secrets import generate_secret


OWNER_ID, OWNER_PROOF = "controlled-owner", generate_secret()


class ControlledBody(httpx2.AsyncByteStream):
    def __init__(self, data, *, stall=False):
        self.data, self.stall = data, stall
        self.closed = False

    async def __aiter__(self):
        yield self.data
        if self.stall:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


def fixture_connection(monkeypatch, response_handler):
    profile = ConnectionProfile(str(uuid4()), "https://brain.example", "operator-https")
    credential = RemoteCredential.generate(profile.resource_id, EntrySurface.MCP)
    real_client = httpx2.AsyncClient
    pool_limits = []

    def make_client(**kwargs):
        # Assert the pinned library actually received the bound on its owned pool.
        pool = kwargs["transport"]._pool
        pool_limits.append((pool._max_connections, pool._max_keepalive_connections))
        return real_client(transport=httpx2.MockTransport(response_handler), trust_env=False)

    monkeypatch.setattr(_transport, "AsyncClient", make_client)
    return profile, credential, pool_limits


@pytest.mark.parametrize("case,body,headers,code", [
    ("malformed", b"{", {}, "protocol"),
    ("non-object", b"[]", {}, "protocol"),
    ("duplicate", b'{"outcome":1,"outcome":2}', {}, "protocol"),
    ("non-finite", b'{"outcome":NaN}', {}, "protocol"),
    ("utf16", '{"outcome":1}'.encode('utf-16'), {}, "protocol"),
    ("surrogate", b'{"outcome":"\\ud800"}', {}, "protocol"),
    ("compression", b"ignored", {"content-encoding": "gzip"}, "protocol"),
    ("oversize", b"generated in stream", {}, "capacity"),
    ("deadline", b"{", {}, "transport"),
], ids=["malformed", "non-object", "duplicate", "non-finite", "utf16", "surrogate", "compression", "oversize", "deadline"])
def test_invalid_or_incomplete_response_keeps_uncertainty_closes_stream_and_never_replays(
        monkeypatch, case, body, headers, code):
    requests, streams = [], []

    async def handler(request):
        requests.append(request.url.path)
        if request.url.path == "/v1/resource":
            return httpx2.Response(200, stream=ControlledBody(json.dumps(
                {"protocol": 1, "resource_id": profile.resource_id}).encode()))
        stream = ControlledBody(b"x" * (1024 * 1024 + 1) if case == "oversize" else body,
                                stall=case == "deadline")
        streams.append(stream)
        return httpx2.Response(200, headers=headers, stream=stream)

    profile, credential, limits = fixture_connection(monkeypatch, handler)
    monkeypatch.setattr(_transport, "RESPONSE_DEADLINE_SECONDS", 0.05)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            with pytest.raises(ConnectionFailure) as caught:
                await connection.request(ConnectionOperation.INVOKE, {"sequence": 1},
                    owner_id=OWNER_ID, owner_proof=OWNER_PROOF)
            assert caught.value.code == code
            assert caught.value.outcome_unknown
            assert credential.secret not in str(caught.value)

    asyncio.run(run())
    assert requests == ["/v1/resource", "/v1/invocations"]
    assert len(streams) == 1 and streams[0].closed
    assert limits == [(4, 4)]


def test_verification_lock_wait_is_bounded_without_sending_invocation(monkeypatch):
    requests = []

    async def handler(request):
        requests.append(request)
        pytest.fail("Held verification lock must time out before HTTP")

    profile, credential, _limits = fixture_connection(monkeypatch, handler)
    monkeypatch.setattr(_transport, "RESPONSE_DEADLINE_SECONDS", 0.02)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            await connection._verify_lock.acquire()
            try:
                with pytest.raises(ConnectionFailure) as caught:
                    # Outer wait is a hang guard, not the behaviour assertion.
                    await asyncio.wait_for(connection.request(ConnectionOperation.INVOKE, {},
                        owner_id=OWNER_ID, owner_proof=OWNER_PROOF), 1)
                assert caught.value.code == "transport"
                assert not caught.value.outcome_unknown
            finally:
                connection._verify_lock.release()

    asyncio.run(run())
    assert requests == []


@pytest.mark.parametrize("proof", ["A" * 42, "A" * 42 + "B", "A" * 42 + "+", "é" * 43])
@pytest.mark.parametrize("field", ["owner_proof", "recovery_proof"])
def test_noncanonical_proof_refused_before_service_or_credential_exchange(monkeypatch, proof, field):
    requests = []

    async def handler(request):
        requests.append(request)
        pytest.fail("Invalid private proof reached HTTP")

    profile, credential, _limits = fixture_connection(monkeypatch, handler)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            authority = {"owner_id": OWNER_ID, "owner_proof": OWNER_PROOF, field: proof}
            payload = {"sequence": 1}
            if field == "recovery_proof":
                payload["recovery_owner_id"] = "old-owner"
            with pytest.raises(ConnectionFailure) as caught:
                await connection.request(ConnectionOperation.STATUS, payload, **authority)
            assert caught.value.code == "invalid_request"
            assert not caught.value.outcome_unknown
            assert proof not in str(caught.value)

    asyncio.run(run())
    assert requests == []
