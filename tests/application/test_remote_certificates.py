"""Generated-CA constraints, private certificate custody and immutable renewal."""

from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import os
from pathlib import Path
import ssl
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.x509.oid import ExtendedKeyUsageOID

from _bootstrap import private_files
from _command_interface import remote_certificates as certificates


NOW = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
NAMES = ("brain.example.test", "127.0.0.1", "::1")


@pytest.fixture
def identity(tmp_path):
    root = tmp_path.resolve()
    vault = root / "vault"
    vault.mkdir()
    state = root / "service-private"
    private_files.create_dir(state)
    resource = str(uuid4())
    def create(name="authority"):
        return certificates.create_generated_authority(state / name, vault_root=vault,
            resource_id=resource, endpoint="https://brain.example.test:7443/brain",
            confirmed_names=NAMES, now=NOW)
    material = create()
    def load(selected=material, *, at=NOW, names=NAMES, expected=None):
        return certificates.load_generated_generation(selected.authority_directory, selected.generation_id,
            vault_root=vault, expected_profile=selected.profile if expected is None else expected,
            confirmed_names=names, now=at)
    def renew(*, selected=material, at=NOW + timedelta(days=60)):
        return certificates.renew_generated_leaf(selected.authority_directory, selected.generation_id,
            vault_root=vault, expected_profile=selected.profile, confirmed_names=NAMES, now=at)
    from types import SimpleNamespace
    return SimpleNamespace(vault=vault, state=state, resource=resource,
                           material=material, create=create, load=load, renew=renew)


def certificate(path):
    return x509.load_pem_x509_certificate(Path(path).read_bytes())


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_generated_identity_has_exact_usage_confirmed_names_and_private_material(identity):
    material = identity.material
    authority = certificate(material.authority_directory / "ca.pem")
    leaf = certificate(material.certificate_path)
    assert isinstance(authority.public_key(), Ed25519PublicKey)
    assert isinstance(leaf.public_key(), Ed25519PublicKey)
    assert authority.not_valid_after_utc - authority.not_valid_before_utc == timedelta(days=1825)
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc == timedelta(days=90)
    authority.verify_directly_issued_by(authority)
    leaf.verify_directly_issued_by(authority)
    assert authority.extensions.get_extension_for_class(x509.BasicConstraints).value == x509.BasicConstraints(True, 0)
    assert authority.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
    assert leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    assert tuple(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == (ExtendedKeyUsageOID.SERVER_AUTH,)
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["brain.example.test"]
    assert set(san.get_values_for_type(x509.IPAddress)) == {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
    assert leaf.public_key().public_bytes_raw() != authority.public_key().public_bytes_raw()
    for path in (material.authority_directory / "ca.key", material.authority_directory / "ca.pem",
                 material.certificate_path, material.private_key_path):
        descriptor = private_files.open_private_file(path)
        os.close(descriptor)
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
    if os.name != "nt":
        assert material.authority_directory.stat().st_mode & 0o777 == 0o700
        assert material.certificate_path.parent.stat().st_mode & 0o777 == 0o700
    public = material.profile.to_json()
    assert "PRIVATE KEY" not in public and str(identity.state) not in public and "server.key" not in public
    assert material.profile.resource_id == identity.resource and material.profile.method == "generated-ca"
    assert material.profile.ca_fingerprint == "sha256:" + hashlib.sha256(authority.public_bytes(serialization.Encoding.DER)).hexdigest()


def test_loader_validates_without_the_signing_key_and_openssl_accepts_the_pair(identity, monkeypatch):
    native = certificates._private_key
    def leaf_only(path):
        assert path.name != "ca.key", "ordinary server startup read its CA signing key"
        return native(path)
    monkeypatch.setattr(certificates, "_private_key", leaf_only)
    loaded = identity.load()
    assert loaded == identity.material
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(loaded.certificate_path, loaded.private_key_path)
    # No sockets/listeners are opened by this certificate-format compatibility check.


def test_same_ca_renewal_stages_new_pair_preserves_old_and_reports_threshold(identity):
    original = identity.material
    paths = (original.authority_directory / "ca.pem", original.authority_directory / "ca.key",
             original.certificate_path, original.private_key_path)
    before = tuple(digest(path) for path in paths)
    assert not identity.load(at=NOW + timedelta(days=59)).health.renewal_due
    due = identity.load(at=NOW + timedelta(days=60))
    assert due.health.renewal_due and due.health.renew_after == NOW + timedelta(days=60)
    renewed = identity.renew()
    assert renewed.generation_id != original.generation_id
    assert renewed.profile == original.profile and renewed.profile.fingerprint == original.profile.fingerprint
    assert renewed.health.leaf_expires_at == NOW + timedelta(days=150)
    assert not renewed.health.renewal_due and not renewed.health.ca_replacement_due
    assert tuple(digest(path) for path in paths) == before
    assert identity.load(at=NOW + timedelta(days=60)).certificate_path == original.certificate_path
    assert certificate(renewed.certificate_path).public_key() != certificate(original.certificate_path).public_key()


def test_failed_staging_does_not_replace_working_selected_files(identity, monkeypatch):
    original = identity.material
    before = digest(original.certificate_path), digest(original.private_key_path)
    native = private_files.create_secret
    def fail_new_certificate(path, data):
        if path.name == "server.pem" and path.parent != original.certificate_path.parent:
            raise OSError("fixture injected private write failure")
        return native(path, data)
    monkeypatch.setattr(private_files, "create_secret", fail_new_certificate)
    with pytest.raises(certificates.CertificateError) as caught:
        identity.renew()
    assert caught.value.code == "private_state"
    assert (digest(original.certificate_path), digest(original.private_key_path)) == before
    assert identity.load(at=NOW + timedelta(days=60)).profile == original.profile
    # A private incomplete candidate may remain; no helper config/pointer selected it.


def test_initial_creation_never_adopts_or_overwrites_existing_authority(identity):
    material = identity.material
    before = digest(material.authority_directory / "ca.key"), digest(material.certificate_path)
    with pytest.raises(certificates.CertificateError) as caught:
        identity.create()
    assert caught.value.code == "exists"
    assert (digest(material.authority_directory / "ca.key"), digest(material.certificate_path)) == before


def test_changed_ca_is_a_new_profile_and_cannot_be_loaded_as_old_trust(identity):
    changed = identity.create("replacement-authority")
    assert changed.profile.ca_fingerprint != identity.material.profile.ca_fingerprint
    assert changed.profile.fingerprint != identity.material.profile.fingerprint
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load(changed, expected=identity.material.profile)
    assert caught.value.code == "material"
    assert identity.load().profile == identity.material.profile


def test_missing_or_wrong_ca_private_key_refuses_renewal_but_does_not_break_selected_leaf(identity):
    path = identity.material.authority_directory / "ca.key"
    wrong = Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path.write_bytes(wrong)
    before = digest(identity.material.certificate_path)
    with pytest.raises(certificates.CertificateError) as caught:
        identity.renew()
    assert caught.value.code == "material"
    assert digest(identity.material.certificate_path) == before
    assert identity.load().profile == identity.material.profile
    path.unlink()
    with pytest.raises(certificates.CertificateError) as caught:
        identity.renew()
    assert caught.value.code == "private_state"
    assert identity.load().profile == identity.material.profile


def test_expired_leaf_can_be_explicitly_renewed_under_valid_pinned_ca(identity):
    when = NOW + timedelta(days=91)
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load(at=when)
    assert caught.value.code == "expired"
    renewed = identity.renew(at=when)
    assert renewed.profile == identity.material.profile
    assert renewed.health.leaf_expires_at == when + timedelta(days=90)
    assert identity.load(renewed, at=when) == renewed


def test_ca_near_expiry_requires_explicit_repair_not_short_or_new_trust(identity):
    when = NOW + timedelta(days=1825 - 89)
    before = digest(identity.material.authority_directory / "ca.pem")
    with pytest.raises(certificates.CertificateError) as caught:
        identity.renew(at=when)
    assert caught.value.code == "ca_replacement_required"
    assert digest(identity.material.authority_directory / "ca.pem") == before
    with pytest.raises(certificates.CertificateError):
        identity.renew(at=NOW + timedelta(days=1825))


@pytest.mark.parametrize("variant", ["ca-leaf", "wrong-eku", "missing-eku", "unconfirmed-san", "uri-san"])
def test_trusted_signature_cannot_bypass_leaf_constraints_or_confirmed_names(identity, variant):
    material = identity.material
    original = certificate(material.certificate_path)
    signer = serialization.load_pem_private_key((material.authority_directory / "ca.key").read_bytes(), password=None)
    builder = (x509.CertificateBuilder().subject_name(original.subject).issuer_name(original.issuer)
        .public_key(original.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(original.not_valid_before_utc).not_valid_after(original.not_valid_after_utc))
    for extension in original.extensions:
        value = extension.value
        if isinstance(value, x509.BasicConstraints) and variant == "ca-leaf":
            value = x509.BasicConstraints(True, 0)
        if isinstance(value, x509.ExtendedKeyUsage):
            if variant == "missing-eku":
                continue
            if variant == "wrong-eku":
                value = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH])
        if isinstance(value, x509.SubjectAlternativeName):
            if variant == "unconfirmed-san":
                value = x509.SubjectAlternativeName([*value, x509.DNSName("unconfirmed.example.test")])
            elif variant == "uri-san":
                value = x509.SubjectAlternativeName([*value, x509.UniformResourceIdentifier("https://brain.example.test")])
        builder = builder.add_extension(value, extension.critical)
    material.certificate_path.write_bytes(builder.sign(signer, None).public_bytes(serialization.Encoding.PEM))
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load()
    assert caught.value.code == "material"


def test_wrong_leaf_key_and_foreign_signed_pair_refuse_without_secret_diagnostics(identity):
    material = identity.material
    alternative = identity.create("other-authority")
    material.private_key_path.write_bytes(alternative.private_key_path.read_bytes())
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load()
    assert caught.value.code == "material" and str(identity.state) not in str(caught.value)
    material.certificate_path.write_bytes(alternative.certificate_path.read_bytes())
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load()
    assert caught.value.code == "material"
    assert "PRIVATE KEY" not in str(caught.value)


@pytest.mark.parametrize("names", [(), ("*.example.test",), ("brain.example.test:443",),
    ("https://brain.example.test",), ("brain.example.test", "BRAIN.EXAMPLE.TEST"), ("different.example.test",)])
def test_only_explicit_literal_dns_ip_names_can_be_confirmed(identity, names):
    destination = identity.state / "bad-confirmed-names"
    with pytest.raises(certificates.CertificateError):
        certificates.create_generated_authority(destination, vault_root=identity.vault,
            resource_id=identity.resource, endpoint=identity.material.profile.endpoint,
            confirmed_names=names, now=NOW)
    assert not destination.exists()


def test_private_state_refuses_inside_vault_links_and_permission_repair(identity):
    inside = identity.vault / "private"
    private_files.create_dir(inside)
    with pytest.raises(certificates.CertificateError):
        certificates.create_generated_authority(inside / "authority", vault_root=identity.vault,
            resource_id=identity.resource, endpoint=identity.material.profile.endpoint,
            confirmed_names=NAMES, now=NOW)
    assert not (inside / "authority").exists()
    alias = identity.state / "authority-alias"
    alias.symlink_to(identity.material.authority_directory, target_is_directory=True)
    with pytest.raises(certificates.CertificateError):
        certificates.load_generated_generation(alias, identity.material.generation_id,
            vault_root=identity.vault, expected_profile=identity.material.profile,
            confirmed_names=NAMES, now=NOW)
    if os.name != "nt":
        identity.material.private_key_path.chmod(0o644)
        with pytest.raises(certificates.CertificateError) as caught:
            identity.load()
        assert caught.value.code == "private_state"
        assert identity.material.private_key_path.stat().st_mode & 0o777 == 0o644


def test_oversized_private_loading_is_refused_before_key_parser(identity, monkeypatch):
    identity.material.private_key_path.write_bytes(b"x" * (16 * 1024 + 1))
    def forbidden(*_args, **_kwargs):
        pytest.fail("oversized key reached its PEM parser")
    monkeypatch.setattr(serialization, "load_pem_private_key", forbidden)
    with pytest.raises(certificates.CertificateError) as caught:
        identity.load()
    assert caught.value.code == "material"
