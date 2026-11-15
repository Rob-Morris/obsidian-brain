"""Immutable public profiles and explicit trust-import staging."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

PROFILE_SCHEMA = "brain.connection/1"
MAX_PROFILE_BYTES = 32 * 1024
_SEGMENT = re.compile(r"[A-Za-z0-9_~.-]+\Z")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}\Z")


class ProfileError(ValueError):
    """The public profile cannot establish an unambiguous connection boundary."""


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ProfileError("Duplicate connection fields are not supported.")
        value[key] = item
    return value


def _json(data: str | bytes):
    if not isinstance(data, (str, bytes)):
        raise ProfileError("Connection data must be UTF-8 JSON.")
    if len(data) > MAX_PROFILE_BYTES:
        raise ProfileError("Connection data exceeds its size limit.")
    try:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        text = data if isinstance(data, str) else raw.decode("utf-8")
    except UnicodeError:
        raise ProfileError("Connection data must be UTF-8 JSON.") from None
    if len(raw) > MAX_PROFILE_BYTES:
        raise ProfileError("Connection data exceeds its size limit.")
    try:
        return json.loads(text, object_pairs_hook=_object)
    except (ValueError, UnicodeError, RecursionError):
        raise ProfileError("Connection data is not an unambiguous JSON object.") from None


def _resource_id(value: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("Service resource identity must be a canonical UUID.")
    try:
        valid = str(UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise ProfileError("Service resource identity must be a canonical UUID.")
    return value


def _endpoint(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ProfileError("An HTTPS endpoint is required.")
    if any(ord(c) <= 32 or ord(c) >= 127 for c in value) or "\\" in value:
        raise ProfileError("Endpoint contains unsupported characters.")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ProfileError("Endpoint authority is invalid.") from None
    if (parts.scheme != "https" or not host or parts.username is not None
            or parts.password is not None or "?" in value or "#" in value):
        raise ProfileError("Endpoint must be HTTPS without credentials, query or fragment.")
    try:
        address = ipaddress.ip_address(host)
        host = f"[{address.compressed}]" if address.version == 6 else str(address)
    except ValueError:
        if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
            raise ProfileError("Endpoint hostname is invalid.") from None
    if port is not None and not 1 <= port <= 65535:
        raise ProfileError("Endpoint port is invalid.")
    path = parts.path
    if path.endswith("/"):
        path = path[:-1]
    if path and (not path.startswith("/") or any(
            segment in {".", ".."} or not _SEGMENT.fullmatch(segment)
            for segment in path[1:].split("/"))):
        raise ProfileError("Endpoint path must contain only literal canonical segments.")
    authority = host if port in {None, 443} else f"{host}:{port}"
    return urlunsplit(("https", authority, path, "", ""))


@dataclass(frozen=True, slots=True)
class ConnectionProfile:
    """An endpoint and its trust identity; no executable configuration or secrets."""

    resource_id: str
    endpoint: str
    method: str
    certificate: str | None = None
    ca_fingerprint: str | None = None

    def __post_init__(self):
        _resource_id(self.resource_id)
        object.__setattr__(self, "endpoint", _endpoint(self.endpoint))
        if not isinstance(self.method, str):
            raise ProfileError("Unsupported connection method.")
        if self.method == "generated-ca":
            if not isinstance(self.certificate, str) or not isinstance(self.ca_fingerprint, str):
                raise ProfileError("Generated-CA profiles require a certificate and fingerprint.")
            pem = self.certificate.strip()
            if (pem.count("-----BEGIN CERTIFICATE-----") != 1
                    or not pem.startswith("-----BEGIN CERTIFICATE-----")
                    or not pem.endswith("-----END CERTIFICATE-----")
                    or len(pem) > 16 * 1024):
                raise ProfileError("Profile must contain exactly one public CA certificate.")
            try:
                from cryptography import x509
                from cryptography.hazmat.primitives.serialization import Encoding
                ca = x509.load_pem_x509_certificate(pem.encode("ascii"))
                if not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
                    raise ValueError("not a CA")
                if not ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign:
                    raise ValueError("CA cannot sign certificates")
                der = ca.public_bytes(Encoding.DER)
            except (ValueError, UnicodeError, x509.ExtensionNotFound):
                raise ProfileError("Profile CA certificate is invalid.") from None
            fingerprint = "sha256:" + hashlib.sha256(der).hexdigest()
            if self.ca_fingerprint != fingerprint:
                raise ProfileError("Profile CA fingerprint does not match its certificate.")
            object.__setattr__(self, "certificate", pem + "\n")
        elif self.method in {"operator-https", "tailscale-https"}:
            if self.certificate is not None or self.ca_fingerprint is not None:
                raise ProfileError("System-trust profiles cannot carry private CA trust.")
        else:
            raise ProfileError("Unsupported connection method.")

    @classmethod
    def from_json(cls, data: str | bytes) -> ConnectionProfile:
        """Reject unknown/duplicate fields rather than silently ignoring authority data."""
        value = _json(data)
        if not isinstance(value, dict) or set(value) != {"schema", "resource_id", "endpoint", "method", "trust"}:
            raise ProfileError("Connection profile fields are invalid.")
        if value["schema"] != PROFILE_SCHEMA or not isinstance(value["trust"], dict):
            raise ProfileError("Unsupported connection profile schema or trust.")
        trust = value["trust"]
        if value["method"] == "generated-ca":
            if set(trust) != {"kind", "certificate", "fingerprint"} or trust["kind"] != "scoped-ca":
                raise ProfileError("Generated-CA profiles require scoped CA trust.")
            return cls(value["resource_id"], value["endpoint"], value["method"],
                       trust["certificate"], trust["fingerprint"])
        if trust != {"kind": "system"}:
            raise ProfileError("This connection method requires system trust.")
        return cls(value["resource_id"], value["endpoint"], value["method"])

    def to_json(self) -> str:
        """Canonical public export used for complete-profile fingerprinting."""
        trust = ({"kind": "scoped-ca", "certificate": self.certificate,
                  "fingerprint": self.ca_fingerprint} if self.method == "generated-ca"
                 else {"kind": "system"})
        return json.dumps({"schema": PROFILE_SCHEMA, "resource_id": self.resource_id,
                           "endpoint": self.endpoint, "method": self.method, "trust": trust},
                          sort_keys=True, separators=(",", ":"))

    @property
    def fingerprint(self) -> str:
        return "sha256:" + hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class StagedProfile:
    """Staged public data, still requiring an explicit installation decision."""

    profile: ConnectionProfile
    independently_verified: bool


def stage_profile(data: str | bytes, *, expected_fingerprint: str | None = None) -> StagedProfile:
    """Check an independent fingerprint without treating first contact as pairing."""
    profile = ConnectionProfile.from_json(data)
    if expected_fingerprint is not None:
        if not isinstance(expected_fingerprint, str) or not _FINGERPRINT.fullmatch(expected_fingerprint):
            raise ProfileError("Expected profile fingerprint is invalid.")
        if profile.fingerprint != expected_fingerprint:
            raise ProfileError("Connection profile does not match the expected fingerprint.")
    return StagedProfile(profile, expected_fingerprint is not None)
