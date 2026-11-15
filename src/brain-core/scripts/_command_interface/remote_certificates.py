"""Generated per-Brain CA and immutable server-certificate generations.

Private trusted-host primitives, not an activation or installation framework.
Never overwrite an authority or leaf pair. Host configuration selects a fully
validated generation only at a controlled drained restart with fresh consent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import errno
from functools import wraps
import hashlib
import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from _bootstrap import private_files
from _bootstrap.consent_owner import validate_private_parent
from brain_connection import ConnectionProfile
from brain_connection._profile import _endpoint, _resource_id


CA_LIFETIME = timedelta(days=5 * 365)
LEAF_LIFETIME = timedelta(days=90)
RENEW_BEFORE = timedelta(days=30)
_MAX_PEM_BYTES = 16 * 1024
_MAX_CONFIRMED_NAMES = 32
_CA_USAGE = x509.KeyUsage(digital_signature=False, content_commitment=False,
    key_encipherment=False, data_encipherment=False, key_agreement=False,
    key_cert_sign=True, crl_sign=False, encipher_only=False, decipher_only=False)
_LEAF_USAGE = x509.KeyUsage(digital_signature=True, content_commitment=False,
    key_encipherment=False, data_encipherment=False, key_agreement=False,
    key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False)
_CA_EXTENSIONS = {x509.BasicConstraints.oid, x509.KeyUsage.oid,
                  x509.SubjectKeyIdentifier.oid, x509.AuthorityKeyIdentifier.oid}
_LEAF_EXTENSIONS = _CA_EXTENSIONS | {x509.ExtendedKeyUsage.oid, x509.SubjectAlternativeName.oid}


class CertificateError(ValueError):
    """Content-safe refusal; no key, PEM parser detail or private pathname."""

    def __init__(self, code):
        self.code = code
        super().__init__({
            "configuration": "Generated certificate configuration is invalid.",
            "private_state": "Private certificate state could not be verified or written.",
            "exists": "Certificate destination already exists; it will not be overwritten.",
            "material": "Generated certificate material is invalid or does not match its pinned profile.",
            "expired": "The selected server certificate is expired or not yet valid.",
            "ca_replacement_required": "The paired CA is not currently valid or cannot issue a full 90-day leaf; verify the clock and plan explicit CA/profile replacement.",
        }[code])


def _safe_errors(function):
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except CertificateError:
            raise
        except OSError:
            raise CertificateError("private_state") from None
        except (ValueError, TypeError, x509.ExtensionNotFound, x509.DuplicateExtension,
                InvalidSignature, UnsupportedAlgorithm):
            raise CertificateError("material") from None
    return call


def _now(value):
    value = datetime.now(timezone.utc) if value is None else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CertificateError("configuration")
    return value.astimezone(timezone.utc).replace(microsecond=0)


def _generation(value):
    try:
        canonical = isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        canonical = False
    if not canonical:
        raise CertificateError("configuration")
    return value


def _directory(vault_root, directory):
    # Reuse the canonical no-follow, service-private, inode-ancestry rule. It
    # catches normalised traversal/case aliases without another path validator.
    root = Path(vault_root)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise CertificateError("configuration")
    return validate_private_parent(root, Path(directory))


def _create_directory(vault_root, directory):
    requested = Path(directory)
    if not requested.is_absolute():
        raise CertificateError("configuration")
    path = Path(os.path.abspath(requested))
    _directory(vault_root, path.parent)
    try:
        private_files.create_dir(path)
    except private_files.PrivateFileError as error:
        if error.errno == errno.EEXIST:
            raise CertificateError("exists") from None
        raise
    return _directory(vault_root, path)


def _read_private(path):
    descriptor = private_files.open_private_file(path)
    try:
        if os.fstat(descriptor).st_size > _MAX_PEM_BYTES:
            raise CertificateError("material")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(_MAX_PEM_BYTES + 1)
        if len(data) > _MAX_PEM_BYTES:
            raise CertificateError("material")
        return data
    finally:
        os.close(descriptor)


def _pem(data, label):
    begin, end = b"-----BEGIN " + label + b"-----", b"-----END " + label + b"-----"
    value = data.strip()
    if (value.count(begin) != 1 or value.count(end) != 1
            or not value.startswith(begin) or not value.endswith(end)):
        raise CertificateError("material")
    return value + b"\n"


def _certificate(path):
    return x509.load_pem_x509_certificate(_pem(_read_private(path), b"CERTIFICATE"))


def _private_key(path):
    key = serialization.load_pem_private_key(_pem(_read_private(path), b"PRIVATE KEY"), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise CertificateError("material")
    return key


def _name_token(value):
    if not isinstance(value, str) or not value or "%" in value:
        raise CertificateError("configuration")
    try:
        return "ip", ipaddress.ip_address(value).compressed
    except ValueError:
        endpoint = _endpoint("https://" + value)
        parsed = urlsplit(endpoint)
        if parsed.path or parsed.port is not None or value.lower() != parsed.hostname:
            raise CertificateError("configuration")
        return "dns", parsed.hostname


def _confirmed_names(endpoint, names):
    if not isinstance(names, tuple) or not 1 <= len(names) <= _MAX_CONFIRMED_NAMES:
        raise CertificateError("configuration")
    tokens = tuple(_name_token(name) for name in names)
    if len(set(tokens)) != len(tokens):
        raise CertificateError("configuration")
    canonical_endpoint = _endpoint(endpoint)
    if _name_token(urlsplit(canonical_endpoint).hostname) not in tokens:
        raise CertificateError("configuration")
    return canonical_endpoint, frozenset(tokens)


def _san_values(tokens):
    return [x509.DNSName(value) if kind == "dns" else x509.IPAddress(ipaddress.ip_address(value))
            for kind, value in sorted(tokens)]


def _extension(certificate, kind, *, critical):
    extension = certificate.extensions.get_extension_for_class(kind)
    if extension.critical is not critical:
        raise CertificateError("material")
    return extension.value


def _certificate_names(certificate):
    values = _extension(certificate, x509.SubjectAlternativeName, critical=False)
    tokens = []
    for name in values:
        if isinstance(name, x509.DNSName):
            token = _name_token(name.value)
            if token[0] != "dns":
                raise CertificateError("material")
        elif isinstance(name, x509.IPAddress) and isinstance(name.value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            token = "ip", name.value.compressed
        else:
            raise CertificateError("material")
        tokens.append(token)
    if len(tokens) != len(set(tokens)):
        raise CertificateError("material")
    return frozenset(tokens)


def _subject(resource_id, *, ca):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
        "Brain " + resource_id + (" CA" if ca else " service"))])


def _validity(certificate, *, maximum):
    duration = certificate.not_valid_after_utc - certificate.not_valid_before_utc
    if not timedelta(0) < duration <= maximum:
        raise CertificateError("material")


def _public_key(certificate):
    key = certificate.public_key()
    if not isinstance(key, Ed25519PublicKey):
        raise CertificateError("material")
    return key


def _key_identifiers(certificate, issuer_public):
    if (_extension(certificate, x509.SubjectKeyIdentifier, critical=False)
            != x509.SubjectKeyIdentifier.from_public_key(_public_key(certificate))
            or _extension(certificate, x509.AuthorityKeyIdentifier, critical=False)
            != x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_public)):
        raise CertificateError("material")


def _validate_ca(certificate, resource_id, now):
    public = _public_key(certificate)
    _validity(certificate, maximum=CA_LIFETIME)
    if (certificate.subject != _subject(resource_id, ca=True)
            or {extension.oid for extension in certificate.extensions} != _CA_EXTENSIONS
            or _extension(certificate, x509.BasicConstraints, critical=True) != x509.BasicConstraints(ca=True, path_length=0)
            or _extension(certificate, x509.KeyUsage, critical=True) != _CA_USAGE):
        raise CertificateError("material")
    certificate.verify_directly_issued_by(certificate)
    _key_identifiers(certificate, public)
    if not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc:
        raise CertificateError("ca_replacement_required")


def _validate_leaf(certificate, key, ca, resource_id, names, now):
    public, ca_public = _public_key(certificate), _public_key(ca)
    _validity(certificate, maximum=LEAF_LIFETIME)
    if (certificate.subject != _subject(resource_id, ca=False)
            or {extension.oid for extension in certificate.extensions} != _LEAF_EXTENSIONS
            or _extension(certificate, x509.BasicConstraints, critical=True) != x509.BasicConstraints(ca=False, path_length=None)
            or _extension(certificate, x509.KeyUsage, critical=True) != _LEAF_USAGE
            or tuple(_extension(certificate, x509.ExtendedKeyUsage, critical=False)) != (ExtendedKeyUsageOID.SERVER_AUTH,)
            or public.public_bytes_raw() != key.public_key().public_bytes_raw()
            or public.public_bytes_raw() == ca_public.public_bytes_raw()
            or certificate.not_valid_before_utc < ca.not_valid_before_utc
            or certificate.not_valid_after_utc > ca.not_valid_after_utc
            or _certificate_names(certificate) != names):
        raise CertificateError("material")
    certificate.verify_directly_issued_by(ca)
    _key_identifiers(certificate, ca_public)
    if now < certificate.not_valid_before_utc:
        raise CertificateError("expired")


@dataclass(frozen=True, slots=True)
class CertificateHealth:
    checked_at: datetime
    leaf_not_before: datetime
    leaf_expires_at: datetime
    ca_expires_at: datetime

    @property
    def renew_after(self):
        return self.leaf_expires_at - RENEW_BEFORE

    @property
    def renewal_due(self):
        return self.checked_at >= self.renew_after

    @property
    def ca_replacement_due(self):
        return self.ca_expires_at < self.checked_at + LEAF_LIFETIME


@dataclass(frozen=True, slots=True)
class ValidatedTLSMaterial:
    authority_directory: Path = field(repr=False)
    generation_id: str
    certificate_path: Path = field(repr=False)
    private_key_path: Path = field(repr=False)
    profile: ConnectionProfile
    health: CertificateHealth


def _profile_for_ca(resource_id, endpoint, ca):
    pem = ca.public_bytes(serialization.Encoding.PEM).decode("ascii")
    fingerprint = "sha256:" + hashlib.sha256(ca.public_bytes(serialization.Encoding.DER)).hexdigest()
    return ConnectionProfile(resource_id, endpoint, "generated-ca", pem, fingerprint)


def _load_generation(authority_directory, generation_id, *, vault_root, expected_profile, confirmed_names, now):
    if not isinstance(expected_profile, ConnectionProfile) or expected_profile.method != "generated-ca":
        raise CertificateError("configuration")
    endpoint, names = _confirmed_names(expected_profile.endpoint, confirmed_names)
    authority = _directory(vault_root, authority_directory)
    directory = _directory(vault_root, authority / _generation(generation_id))
    ca = _certificate(authority / "ca.pem")
    _validate_ca(ca, expected_profile.resource_id, now)
    profile = _profile_for_ca(expected_profile.resource_id, endpoint, ca)
    if profile != expected_profile:
        raise CertificateError("material")
    certificate_path, private_key_path = directory / "server.pem", directory / "server.key"
    leaf, key = _certificate(certificate_path), _private_key(private_key_path)
    _validate_leaf(leaf, key, ca, profile.resource_id, names, now)
    health = CertificateHealth(now, leaf.not_valid_before_utc, leaf.not_valid_after_utc, ca.not_valid_after_utc)
    return ValidatedTLSMaterial(authority, generation_id, certificate_path, private_key_path, profile, health), ca


def _write_key(path, key):
    private_files.create_secret(path, key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def _issue_leaf(authority, ca, ca_key, *, vault_root, resource_id, names, now):
    if ca.not_valid_after_utc < now + LEAF_LIFETIME:
        raise CertificateError("ca_replacement_required")
    key = Ed25519PrivateKey.generate()
    leaf = (x509.CertificateBuilder().subject_name(_subject(resource_id, ca=False))
        .issuer_name(ca.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now).not_valid_after(now + LEAF_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_LEAF_USAGE, critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(_san_values(names)), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, algorithm=None))
    generation_id = str(uuid4())
    directory = _create_directory(vault_root, authority / generation_id)
    _write_key(directory / "server.key", key)
    private_files.create_secret(directory / "server.pem", leaf.public_bytes(serialization.Encoding.PEM))
    return generation_id


@_safe_errors
def create_generated_authority(authority_directory, *, vault_root, resource_id, endpoint,
                               confirmed_names: tuple[str, ...], now=None) -> ValidatedTLSMaterial:
    """Create fresh private authority state; existing destinations always refuse.

    Failed staging can leave private incomplete state, never an active selection.
    The host owns explicit retention/cleanup; this helper does not scan or delete.
    """
    now = _now(now)
    _resource_id(resource_id)
    endpoint, names = _confirmed_names(endpoint, confirmed_names)
    authority = _create_directory(vault_root, authority_directory)
    key = Ed25519PrivateKey.generate()
    subject = _subject(resource_id, ca=True)
    ca = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + CA_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_CA_USAGE, critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, algorithm=None))
    _write_key(authority / "ca.key", key)
    private_files.create_secret(authority / "ca.pem", ca.public_bytes(serialization.Encoding.PEM))
    generation = _issue_leaf(authority, ca, key, vault_root=vault_root, resource_id=resource_id, names=names, now=now)
    profile = _profile_for_ca(resource_id, endpoint, ca)
    return load_generated_generation(authority, generation, vault_root=vault_root,
        expected_profile=profile, confirmed_names=confirmed_names, now=now)


@_safe_errors
def load_generated_generation(authority_directory, generation_id, *, vault_root,
                              expected_profile: ConnectionProfile,
                              confirmed_names: tuple[str, ...], now=None) -> ValidatedTLSMaterial:
    """Validate one immutable selected pair without reading the CA private key."""
    material, _ca = _load_generation(authority_directory, generation_id, vault_root=vault_root,
        expected_profile=expected_profile, confirmed_names=confirmed_names, now=_now(now))
    if material.health.checked_at >= material.health.leaf_expires_at:
        raise CertificateError("expired")
    return material


@_safe_errors
def renew_generated_leaf(authority_directory, generation_id, *, vault_root,
                         expected_profile: ConnectionProfile,
                         confirmed_names: tuple[str, ...], now=None) -> ValidatedTLSMaterial:
    """Stage another 90-day pair under the SAME pinned CA; do not activate it.

    An expired, otherwise-valid selected leaf can be repaired while the matched
    CA is valid. No public loader can activate that expired old leaf.
    """
    now = _now(now)
    material, ca = _load_generation(authority_directory, generation_id, vault_root=vault_root,
        expected_profile=expected_profile, confirmed_names=confirmed_names, now=now)
    key = _private_key(material.authority_directory / "ca.key")
    if key.public_key().public_bytes_raw() != _public_key(ca).public_bytes_raw():
        raise CertificateError("material")
    _endpoint_value, names = _confirmed_names(expected_profile.endpoint, confirmed_names)
    generation = _issue_leaf(material.authority_directory, ca, key, vault_root=vault_root,
        resource_id=expected_profile.resource_id, names=names, now=now)
    return load_generated_generation(material.authority_directory, generation, vault_root=vault_root,
        expected_profile=expected_profile, confirmed_names=confirmed_names, now=now)
