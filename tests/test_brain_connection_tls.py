"""Real HTTPS trust, credential isolation and lost-response behaviour."""

import asyncio
import json
import secrets
import socket
import ssl

import pytest

from brain_connection import (ConnectionFailure, ConnectionOperation,
    ConnectionProfile, EndpointConnection, EntrySurface, RemoteCredential)
from connection_test_support import TestAuthority, TLSBrainPeer

OWNER_ID = "tls-owner"
OWNER_PROOF = secrets.token_urlsafe(32)
RECOVERY_PROOF = secrets.token_urlsafe(32)


def credential_for(peer):
    return RemoteCredential.generate(peer.resource_id, EntrySurface.MCP)


def test_scoped_tls_and_fixed_prefix_deliver_only_intended_credentials(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf"), prefix="/brains/one") as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))
        credential = credential_for(peer)

        async def run():
            async with EndpointConnection(profile, credential) as connection:
                assert await connection.request(ConnectionOperation.OPEN_OWNER, {"surface": "mcp"}) == {"ok": True}
                assert await connection.request(ConnectionOperation.STATUS, {"invocation_id": "one"},
                    owner_id=OWNER_ID, owner_proof=OWNER_PROOF) == {"ok": True}

        asyncio.run(run())
        assert [(r.method, r.path) for r in peer.requests] == [
            ("GET", "/brains/one/v1/resource"),
            ("POST", "/brains/one/v1/owners"),
            ("POST", "/brains/one/v1/status")]
        assert not peer.requests[0].has_private_headers
        assert peer.requests[1].carries(credential)
        assert peer.requests[2].carries(credential)
        assert peer.requests[2].headers.get("brain-owner-proof") == OWNER_PROOF
        assert peer.requests[1].headers.get("brain-resource-id") == peer.resource_id


@pytest.mark.parametrize("failure", ["wrong-ca", "wrong-hostname", "expired"])
def test_certificate_failures_refuse_before_http_and_private_headers(tmp_path, failure):
    ca, other = TestAuthority.create(), TestAuthority.create()
    leaf = ca.issue(tmp_path / "leaf", host="unrelated.invalid" if failure == "wrong-hostname" else "127.0.0.1",
        expired=failure == "expired")
    with TLSBrainPeer(leaf) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(other if failure == "wrong-ca" else ca))

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.OPEN_OWNER, {"surface": "mcp"})
                assert caught.value.code == "tls"
                assert caught.value.tls_reason == {"wrong-ca": "trust", "wrong-hostname": "hostname", "expired": "expired"}[failure]
                assert not caught.value.outcome_unknown

        asyncio.run(run())
        assert peer.requests == []


def test_same_ca_leaf_renewal_works_but_changed_ca_requires_new_profile(tmp_path):
    ca = TestAuthority.create()
    replacement_ca = TestAuthority.create()  # Deliberately the same subject, different authority key.
    first = ca.issue(tmp_path / "first")
    renewed = ca.issue(tmp_path / "renewed")
    replaced = replacement_ca.issue(tmp_path / "replaced")
    with TLSBrainPeer(first) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))
        credential = credential_for(peer)

        async def run():
            async with EndpointConnection(profile, credential) as old:
                assert await old.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                peer.replace_certificate(renewed)
                assert await old.request(ConnectionOperation.CATALOGUE, owner_id=OWNER_ID, owner_proof=OWNER_PROOF) == {"ok": True}
                before = len(peer.requests)
                peer.replace_certificate(replaced)
                with pytest.raises(ConnectionFailure) as caught:
                    await old.request(ConnectionOperation.CATALOGUE, owner_id=OWNER_ID, owner_proof=OWNER_PROOF)
                assert caught.value.code == "tls"
                assert len(peer.requests) == before
                new_profile = ConnectionProfile.from_json(peer.profile_json(replacement_ca))
                async with EndpointConnection(new_profile, credential) as repaired:
                    assert await repaired.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                with pytest.raises(ConnectionFailure) as caught:
                    await old.request(ConnectionOperation.CATALOGUE, owner_id=OWNER_ID, owner_proof=OWNER_PROOF)
                assert caught.value.code == "tls"

        asyncio.run(run())


def test_two_connections_isolate_trust_and_headers_without_global_tls_change(tmp_path):
    ca_a, ca_b = TestAuthority.create(), TestAuthority.create()
    with TLSBrainPeer(ca_a.issue(tmp_path / "a")) as a, TLSBrainPeer(ca_b.issue(tmp_path / "b")) as b:
        profile_a = ConnectionProfile.from_json(a.profile_json(ca_a))
        profile_b = ConnectionProfile.from_json(b.profile_json(ca_b))
        key_a, key_b = credential_for(a), credential_for(b)

        async def run():
            async with EndpointConnection(profile_a, key_a) as first, EndpointConnection(profile_b, key_b) as second:
                assert await first.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                assert await second.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                swapped = json.loads(a.profile_json(ca_b))
                async with EndpointConnection(ConnectionProfile.from_json(json.dumps(swapped)), key_a) as wrong:
                    with pytest.raises(ConnectionFailure) as caught:
                        await wrong.request(ConnectionOperation.RESOURCE)
                    assert caught.value.code == "tls"
                assert await second.request(ConnectionOperation.CATALOGUE, owner_id=OWNER_ID, owner_proof=OWNER_PROOF) == {"ok": True}

        asyncio.run(run())
        assert all(not r.has_private_headers or r.carries(key_a) for r in a.requests)
        assert all(not r.has_private_headers or r.carries(key_b) for r in b.requests)
        context = ssl.create_default_context()
        with socket.create_connection(("127.0.0.1", a._server.server_port), timeout=3) as raw:
            with pytest.raises(ssl.SSLCertVerificationError):
                context.wrap_socket(raw, server_hostname="127.0.0.1")


def test_ambient_proxy_and_ca_environment_cannot_broaden_scoped_trust(tmp_path, monkeypatch):
    ca, foreign = TestAuthority.create(), TestAuthority.create()
    ca_file = tmp_path / "ambient.pem"
    ca_file.write_text(foreign.pem)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    with TLSBrainPeer(ca.issue(tmp_path / "a")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                assert await connection.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                peer.replace_certificate(foreign.issue(tmp_path / "foreign"))
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.CATALOGUE, owner_id=OWNER_ID, owner_proof=OWNER_PROOF)
                assert caught.value.code == "tls"

        asyncio.run(run())


def test_redirect_refuses_without_forwarding_private_headers(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "a")) as a, TLSBrainPeer(ca.issue(tmp_path / "b")) as b:
        a.redirects["/v1/owners"] = b.endpoint + "/v1/owners"
        profile = ConnectionProfile.from_json(a.profile_json(ca))

        async def run():
            async with EndpointConnection(profile, credential_for(a)) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.OPEN_OWNER, {})
                assert caught.value.code == "redirect"

        asyncio.run(run())
        assert b.requests == []


def test_system_trust_does_not_import_private_ca_from_environment(tmp_path, monkeypatch):
    ca = TestAuthority.create()
    ca_file = tmp_path / "ambient.pem"
    ca_file.write_text(ca.pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        exported = json.loads(peer.profile_json(ca))
        exported["method"] = "operator-https"
        exported["trust"] = {"kind": "system"}
        profile = ConnectionProfile.from_json(json.dumps(exported))

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.OPEN_OWNER, {})
                assert caught.value.code == "tls"

        asyncio.run(run())
        assert peer.requests == []


def test_wrong_resource_is_refused_before_credentials_are_sent(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        exported = json.loads(peer.profile_json(ca))
        original_id = exported["resource_id"]
        peer.resource_id = "cab509a7-773d-40e7-a19c-03bb9606d2d4"
        profile = ConnectionProfile.from_json(json.dumps(exported))
        credential = RemoteCredential.generate(original_id, EntrySurface.MCP)

        async def run():
            async with EndpointConnection(profile, credential) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.OPEN_OWNER, {})
                assert caught.value.code == "resource_mismatch"
                assert not caught.value.outcome_unknown

        asyncio.run(run())
        assert len(peer.requests) == 1
        assert not peer.requests[0].has_private_headers


def test_detected_resource_change_permanently_invalidates_existing_connection(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                assert await connection.request(ConnectionOperation.OPEN_OWNER, {}) == {"ok": True}
                peer.resource_id = "cab509a7-773d-40e7-a19c-03bb9606d2d4"
                before = len(peer.requests)
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.RESOURCE)
                assert caught.value.code == "resource_mismatch"
                assert all(not request.has_private_headers for request in peer.requests[before:])
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.OPEN_OWNER, {})
                assert caught.value.code == "closed"
                assert len(peer.requests) == before + 1

        asyncio.run(run())


def test_lost_invocation_response_is_unknown_and_not_replayed(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))
        peer.drop_invocation_response = True

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(ConnectionOperation.INVOKE,
                        {"command_id": "document.write-body", "sequence": 1}, owner_id=OWNER_ID, owner_proof=OWNER_PROOF)
                assert caught.value.code == "transport"
                assert caught.value.outcome_unknown
                assert await connection.request(ConnectionOperation.STATUS,
                    {"sequence": 1, "recovery_owner_id": "old-tls-owner"},
                    owner_id=OWNER_ID, owner_proof=OWNER_PROOF, recovery_proof=RECOVERY_PROOF) == {"ok": True}

        asyncio.run(run())
        assert sum(r.path == "/v1/invocations" for r in peer.requests) == 1


def test_closed_connection_does_not_reopen_or_contact_peer(tmp_path):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))

        async def run():
            connection = EndpointConnection(profile, credential_for(peer))
            async with connection:
                assert await connection.request(ConnectionOperation.RESOURCE) == {
                    "protocol": 1, "resource_id": peer.resource_id}
            before = len(peer.requests)
            with pytest.raises(ConnectionFailure) as caught:
                await connection.request(ConnectionOperation.RESOURCE)
            assert caught.value.code == "closed"
            assert len(peer.requests) == before

        asyncio.run(run())


@pytest.mark.parametrize("operation,payload,proof,code", [
    ("https://foreign.invalid/", None, None, "invalid_request"),
    (ConnectionOperation.INVOKE, {"not-json": object()}, None, "invalid_request"),
    (ConnectionOperation.INVOKE, {"oversize": "x" * (1024 * 1024)}, None, "capacity"),
    (ConnectionOperation.INVOKE, {"invalid": float("nan")}, None, "invalid_request"),
    (ConnectionOperation.INVOKE, {}, "unsafe\r\nheader", "invalid_request"),
    (ConnectionOperation.RESOURCE, {}, None, "invalid_request"),
])
def test_invalid_request_refused_before_any_network_io(tmp_path, operation, payload, proof, code):
    ca = TestAuthority.create()
    with TLSBrainPeer(ca.issue(tmp_path / "leaf")) as peer:
        profile = ConnectionProfile.from_json(peer.profile_json(ca))

        async def run():
            async with EndpointConnection(profile, credential_for(peer)) as connection:
                with pytest.raises(ConnectionFailure) as caught:
                    await connection.request(operation, payload,
                        **({"owner_id": OWNER_ID, "owner_proof": proof} if proof is not None else {}))
                assert caught.value.code == code
                assert not caught.value.outcome_unknown

        asyncio.run(run())
        assert peer.requests == []
