"""Owned loopback TLS peers for remote-connection boundary tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import asyncio
import httpx2
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import threading
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


from brain_connection import ConnectionProfile, EntrySurface, RemoteCredential
from brain_connection import _transport

@dataclass(frozen=True)
class CertificatePair:
    certificate: Path
    key: Path


@dataclass(frozen=True)
class TestAuthority:
    __test__ = False
    key: Ed25519PrivateKey = field(repr=False)
    certificate: x509.Certificate

    @classmethod
    def create(cls, subject="Brain connection test CA"):
        key = Ed25519PrivateKey.generate()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
        now = datetime.now(timezone.utc)
        certificate = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                key_cert_sign=True, crl_sign=True, encipher_only=False,
                decipher_only=False), critical=True)
            .sign(key, algorithm=None))
        return cls(key, certificate)

    @property
    def pem(self):
        return self.certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def fingerprint(self):
        der = self.certificate.public_bytes(serialization.Encoding.DER)
        return "sha256:" + hashlib.sha256(der).hexdigest()

    def issue(self, directory: Path, *, host="127.0.0.1", expired=False):
        directory.mkdir()
        key = Ed25519PrivateKey.generate()
        now = datetime.now(timezone.utc)
        try:
            san = x509.IPAddress(ipaddress.ip_address(host))
        except ValueError:
            san = x509.DNSName(host)
        certificate = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(self.certificate.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=2))
            .not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=7))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
            .add_extension(x509.SubjectAlternativeName([san]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(self.key, algorithm=None))
        cert_path, key_path = directory / "server.pem", directory / "server.key"
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        key_path.chmod(0o600)
        return CertificatePair(cert_path, key_path)


@dataclass(frozen=True)
class ReceivedRequest:
    method: str
    path: str
    headers: dict = field(repr=False)
    payload: object = None

    def carries(self, credential):
        return self.headers.get("authorization") == (
            "Bearer " + credential.credential_id + "." + credential.secret)

    @property
    def has_private_headers(self):
        return any(name in self.headers for name in (
            "authorization", "brain-owner-proof", "brain-recovery-proof"))


class _TLSServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        try:
            return self.tls_context.wrap_socket(connection, server_side=True), address
        except BaseException:
            connection.close()
            raise

    def handle_error(self, request, client_address):
        # Test assertions use recorded facts; never print synthetic auth headers.
        self.owner.handler_errors.append("HTTP handler failed")


class TLSBrainPeer:
    """Replace leaf material at one listening origin and retain request facts."""

    def __init__(self, pair: CertificatePair, *, resource_id=None, prefix=""):
        self.resource_id = resource_id or str(uuid4())
        self.prefix = prefix
        self.requests = []
        self.handler_errors = []
        self.redirects = {}
        self.drop_invocation_response = False
        self._server = _TLSServer(("127.0.0.1", 0), self._handler())
        self._server.owner = self
        self.replace_certificate(pair)
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="brain-test-tls", daemon=True)

    @property
    def endpoint(self):
        return "https://127.0.0.1:" + str(self._server.server_port) + self.prefix

    def profile_json(self, authority: TestAuthority):
        return json.dumps({"schema": "brain.connection/1", "resource_id": self.resource_id,
            "endpoint": self.endpoint, "method": "generated-ca", "trust": {
                "kind": "scoped-ca", "certificate": authority.pem,
                "fingerprint": authority.fingerprint}})

    def replace_certificate(self, pair: CertificatePair):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(pair.certificate, pair.key)
        self._server.tls_context = context

    def _serve(self):
        self._started.set()
        self._server.serve_forever(poll_interval=0.02)

    def __enter__(self):
        self._thread.start()
        if not self._started.wait(3):
            raise RuntimeError("TLS fixture did not start")
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise RuntimeError("TLS fixture thread did not stop")
        if self.handler_errors:
            raise RuntimeError("TLS fixture handler failed")

    def _handler(self):
        peer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                self._respond()

            def do_POST(self):
                self._respond()

            def _respond(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length > 1024 * 1024:
                    raise ValueError("Unexpected oversized fixture request")
                body = self.rfile.read(length)
                payload = json.loads(body) if body else None
                peer.requests.append(ReceivedRequest(self.command, self.path,
                    {name.lower(): value for name, value in self.headers.items()}, payload))
                if self.path.endswith("/v1/invocations") and peer.drop_invocation_response:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                redirect = peer.redirects.get(self.path)
                self.send_response(307 if redirect else 200)
                if redirect:
                    self.send_header("Location", redirect)
                result = ({"protocol": 1, "resource_id": peer.resource_id}
                    if self.path == peer.prefix + "/v1/resource" else {"ok": True})
                encoded = json.dumps(result).encode("utf-8")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                # Every next request rechecks the listener's current leaf certificate.
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(encoded)
                self.close_connection = True

        return Handler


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


@asynccontextmanager
async def http_native_tls(tmp_path, app, *, receive_seconds=2, authority=None, app_factory=None):
    import uvicorn
    from _command_interface.remote_http_protocol import BrainH11Protocol, MAX_HTTP_HEAD_BYTES
    authority = TestAuthority.create() if authority is None else authority
    leaf = authority.issue(tmp_path / "http-shell-leaf")
    class Protocol(BrainH11Protocol):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, receive_timeout_seconds=receive_seconds, **kwargs)
    def tls_context(_config, default):
        value = default()
        value.minimum_version = ssl.TLSVersion.TLSv1_2
        return value
    sock = socket.socket()
    server = None
    task = None
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.setblocking(False)
        if app_factory is not None:
            app = app_factory(sock.getsockname()[1])
        config = uvicorn.Config(app, http=Protocol, http2=False, ws="none", interface="asgi3",
            lifespan="off", workers=1, reload=False, proxy_headers=False, forwarded_allow_ips="",
            h11_max_incomplete_event_size=MAX_HTTP_HEAD_BYTES, timeout_keep_alive=1,
            timeout_graceful_shutdown=1, log_config=None, log_level=None, access_log=False,
            ssl_certfile=str(leaf.certificate), ssl_keyfile=str(leaf.key), ssl_context_factory=tls_context)
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        async with asyncio.timeout(3):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(.01)
        context = ssl.create_default_context(cadata=authority.pem)
        yield sock.getsockname()[1], context
    finally:
        if server is not None:
            server.should_exit = True
        try:
            if task is not None:
                await asyncio.wait_for(task, 3)
        finally:
            sock.close()
