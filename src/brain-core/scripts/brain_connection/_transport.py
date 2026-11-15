"""Fixed-endpoint HTTPS transport; domain dispatch remains on the service."""

from __future__ import annotations

import asyncio
from enum import StrEnum
import json
import os
import ssl
import sys

import httpx2
from httpx2 import AsyncClient, AsyncHTTPTransport

from ._credentials import RemoteCredential
from ._profile import ConnectionProfile, _object
from ._secrets import validate_secret

MAX_ENVELOPE_BYTES = 1024 * 1024
RESPONSE_DEADLINE_SECONDS = 30


class ConnectionOperation(StrEnum):
    RESOURCE = "v1/resource"
    OPEN_OWNER = "v1/owners"
    CATALOGUE = "v1/catalogue"
    INVOKE = "v1/invocations"
    STATUS = "v1/status"
    CLOSE_OWNER = "v1/owners/close"


class ConnectionFailure(RuntimeError):
    """Safe transport facts; uncertainty never implies permission to replay."""

    def __init__(self, code: str, message: str, *, outcome_unknown: bool = False):
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown


def _tls_context(profile):
    if profile.method != "generated-ca" and sys.platform in {"darwin", "win32"}:
        import truststore
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if profile.method == "generated-ca":
            try:
                context.load_verify_locations(cadata=profile.certificate)
            except ssl.SSLError:
                raise ConnectionFailure("tls", "The paired CA certificate cannot establish trust.") from None
        else:
            # OpenSSL's compiled locations are independent of SSL_CERT_FILE/DIR.
            defaults = ssl.get_default_verify_paths()
            cafile = defaults.openssl_cafile if os.path.isfile(defaults.openssl_cafile) else None
            capath = defaults.openssl_capath if os.path.isdir(defaults.openssl_capath) else None
            if cafile is None and capath is None:
                raise ConnectionFailure("tls", "System certificate trust is unavailable.")
            context.load_verify_locations(cafile=cafile, capath=capath)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _tls_error(error):
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ssl.SSLError):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def _invalid_constant(_value):
    raise ValueError("Non-finite JSON values are not supported.")


class EndpointConnection:
    """Own one immutable profile, scoped TLS context and non-retrying HTTP pool.

    Credential installation or trust changes require a different instance.
    Logical consent ownership is layered above this transport; closing a TCP
    connection alone never establishes or ends that authority.
    """

    def __init__(self, profile: ConnectionProfile, credential: RemoteCredential):
        if not isinstance(profile, ConnectionProfile) or not isinstance(credential, RemoteCredential):
            raise TypeError("A connection requires a validated profile and credential.")
        if profile.resource_id != credential.resource_id:
            raise ConnectionFailure("resource_mismatch", "Credential belongs to a different service.")
        self._profile, self._credential = profile, credential
        self._closed = False
        self._verified = False
        self._verify_lock = asyncio.Lock()
        context = _tls_context(profile)
        self._client = AsyncClient(
            transport=AsyncHTTPTransport(verify=context, trust_env=False, retries=0,
                limits=httpx2.Limits(max_connections=4, max_keepalive_connections=4)),
            trust_env=False, follow_redirects=False,
            timeout=httpx2.Timeout(30, connect=10, pool=10),
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )

    @property
    def profile(self) -> ConnectionProfile:
        return self._profile

    async def __aenter__(self):
        if self._closed:
            raise ConnectionFailure("closed", "Connection is closed.")
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()

    async def aclose(self):
        """Dispose this pool without changing another profile's trust or state."""
        self._closed = True
        await self._client.aclose()

    async def request(self, operation: ConnectionOperation, payload: dict | None = None,
                      *, owner_proof: str | None = None, recovery_proof: str | None = None) -> dict:
        """Send only named protocol operations to the fixed endpoint, never replaying.

        Failures after an invocation may have been sent carry outcome_unknown.
        Callers must use status/receipt recovery, not infer non-execution.
        """
        if self._closed:
            raise ConnectionFailure("closed", "Connection is closed.")
        if not isinstance(operation, ConnectionOperation):
            raise ConnectionFailure("invalid_request", "A named connection operation is required.")
        if payload is not None and not isinstance(payload, dict):
            raise ConnectionFailure("invalid_request", "Connection payload must be an object.")
        if operation in {ConnectionOperation.RESOURCE, ConnectionOperation.CATALOGUE} and payload is not None:
            raise ConnectionFailure("invalid_request", "This connection operation does not accept a payload.")
        data = None
        if payload is not None:
            try:
                data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
            except (TypeError, ValueError, RecursionError):
                raise ConnectionFailure("invalid_request", "Connection payload is not valid JSON.") from None
            if len(data) > MAX_ENVELOPE_BYTES:
                raise ConnectionFailure("capacity", "Connection payload exceeds the envelope limit.")
        headers = {}
        for name, proof in (("Brain-Owner-Proof", owner_proof), ("Brain-Recovery-Proof", recovery_proof)):
            if proof is not None:
                try:
                    validate_secret(proof)
                except ValueError:
                    raise ConnectionFailure("invalid_request", "Owner or recovery proof is invalid.") from None
                headers[name] = proof
        if owner_proof is not None and recovery_proof is not None:
            raise ConnectionFailure("invalid_request", "Select live-owner or recovery authority.")
        # Serialise only the initial identity check, not independent commands.
        try:
            async with asyncio.timeout(RESPONSE_DEADLINE_SECONDS), self._verify_lock:
                if self._closed:
                    raise ConnectionFailure("closed", "Connection is closed.")
                if operation == ConnectionOperation.RESOURCE or not self._verified:
                    resource = await self._resource()
        except TimeoutError:
            raise ConnectionFailure("transport", "Service identity verification timed out.") from None
        if operation == ConnectionOperation.RESOURCE:
            return resource
        headers.update({"Authorization": "Bearer " + self._credential.bearer,
                        "Brain-Resource-ID": self.profile.resource_id})
        return await self._exchange(operation, data, headers)

    async def _resource(self):
        self._verified = False
        value = await self._exchange(ConnectionOperation.RESOURCE, None, {})
        if value.get("resource_id") != self.profile.resource_id:
            await self.aclose()
            raise ConnectionFailure("resource_mismatch", "Endpoint serves a different resource.")
        if type(value.get("protocol")) is not int or value["protocol"] != 1:
            await self.aclose()
            raise ConnectionFailure("protocol", "Endpoint connection protocol is unsupported.")
        self._verified = True
        return value

    async def _exchange(self, operation, data, headers):
        method = "GET" if operation in {ConnectionOperation.RESOURCE, ConnectionOperation.CATALOGUE} else "POST"
        if data is not None:
            headers["Content-Type"] = "application/json"
        uncertain = operation == ConnectionOperation.INVOKE
        try:
            async with asyncio.timeout(RESPONSE_DEADLINE_SECONDS), self._client.stream(
                    method, self.profile.endpoint + "/" + operation.value, content=data, headers=headers) as response:
                if 300 <= response.status_code < 400:
                    raise ConnectionFailure("redirect", "Connection redirects are refused.", outcome_unknown=uncertain)
                if not 200 <= response.status_code < 300:
                    raise ConnectionFailure("http", f"Connection returned HTTP {response.status_code}.",
                                            outcome_unknown=uncertain)
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise ConnectionFailure("protocol", "Compressed connection responses are refused.",
                                            outcome_unknown=uncertain)
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > MAX_ENVELOPE_BYTES:
                        raise ConnectionFailure("capacity", "Connection response exceeds the envelope limit.",
                                                outcome_unknown=uncertain)
                    body.extend(chunk)
        except (httpx2.TransportError, TimeoutError) as error:
            self._verified = False
            code = "tls" if _tls_error(error) else "transport"
            raise ConnectionFailure(code, "TLS verification failed." if code == "tls" else "Connection interrupted.",
                                    outcome_unknown=uncertain) from None
        try:
            value = json.loads(body, object_pairs_hook=_object, parse_constant=_invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise ConnectionFailure("protocol", "Connection response is not JSON.", outcome_unknown=uncertain) from None
        if not isinstance(value, dict):
            raise ConnectionFailure("protocol", "Connection response must be an object.", outcome_unknown=uncertain)
        return value
