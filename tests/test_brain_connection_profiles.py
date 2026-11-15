"""Public profile and private credential boundaries, without network I/O."""

from dataclasses import FrozenInstanceError, replace
import json
import os
from uuid import uuid4

import pytest

from _bootstrap import private_files
from brain_connection import (ConnectionProfile, ProfileError, RemoteCredential,
                              EntrySurface, read_credential, stage_profile, write_credential)
from connection_test_support import TestAuthority


def public_profile(**changes):
    value = {"schema": "brain.connection/1", "resource_id": str(uuid4()),
             "endpoint": "https://EXAMPLE.com:443/brains/main/", "method": "operator-https",
             "trust": {"kind": "system"}}
    value.update(changes)
    return value


def test_profile_normalises_export_and_fingerprints_all_public_authority():
    profile = ConnectionProfile.from_json(json.dumps(public_profile()))
    assert profile.endpoint == "https://example.com/brains/main"
    assert ConnectionProfile.from_json(profile.to_json()) == profile
    assert replace(profile, endpoint="https://elsewhere.example/brains/main").fingerprint != profile.fingerprint
    assert replace(profile, resource_id=str(uuid4())).fingerprint != profile.fingerprint
    assert replace(profile, method="tailscale-https").fingerprint != profile.fingerprint
    with pytest.raises(FrozenInstanceError):
        profile.endpoint = "https://elsewhere.example"


@pytest.mark.parametrize("endpoint", [
    "http://example.com", "https://user:secret@example.com", "https://user@example.com",
    "https://example.com?", "https://example.com#", "https://example.com/../x",
    "https://example.com/./x", "https://example.com//x", "https://example.com/%2e%2e/x",
    "https://example.com/a%2fb", "https://example.com/a\\b", "https://example.com/a b",
    "https://example.com\n", "https://example.com:0", "https://example.com:65536",
    "https://-bad.example", "https://example.com.", "https://éxample.com", "https://",
])
def test_invalid_endpoint_is_refused_at_profile_boundary(endpoint):
    with pytest.raises(ProfileError):
        ConnectionProfile.from_json(json.dumps(public_profile(endpoint=endpoint)))


@pytest.mark.parametrize("endpoint,normalised", [
    ("https://127.0.0.1:8443", "https://127.0.0.1:8443"),
    ("https://[::1]:8443/brain/", "https://[::1]:8443/brain"),
    ("https://example.com/", "https://example.com"),
])
def test_supported_literal_endpoints(endpoint, normalised):
    assert ConnectionProfile.from_json(json.dumps(public_profile(endpoint=endpoint))).endpoint == normalised


@pytest.mark.parametrize("changes", [
    {"schema": "brain.connection/2"}, {"resource_id": "not-a-uuid"},
    {"method": "ssh"}, {"trust": {"kind": "insecure"}},
    {"method": []}, {"method": {}}, {"endpoint": None}, {"resource_id": 1},
    {"trust": {"kind": "system", "certificate": "injected"}},
    {"credential": "never-accepted"}, {"executable": "/tmp/untrusted"},
])
def test_unknown_or_conflicting_profile_fields_are_refused(changes):
    with pytest.raises(ProfileError):
        ConnectionProfile.from_json(json.dumps(public_profile(**changes)))


def test_duplicate_fields_invalid_json_and_oversize_are_refused():
    for data in ('{"schema":"brain.connection/1","schema":"brain.connection/1"}',
                 "[1,2]", "{", "x" * 32769, b"\xff"):
        with pytest.raises(ProfileError):
            ConnectionProfile.from_json(data)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32", "utf-32-be"])
def test_profile_bytes_require_utf8_even_when_json_can_autodetect_another_encoding(encoding):
    with pytest.raises(ProfileError):
        ConnectionProfile.from_json(json.dumps(public_profile()).encode(encoding))


def test_non_utf8_profile_string_uses_the_profile_error_boundary():
    with pytest.raises(ProfileError):
        ConnectionProfile.from_json('\ud800')


def test_profile_byte_limit_precedes_text_decoding():
    with pytest.raises(ProfileError, match="exceeds"):
        ConnectionProfile.from_json(b'\xff' * 32769)


def test_generated_ca_fingerprint_must_match_valid_ca_and_export_contains_no_secret(tmp_path):
    ca = TestAuthority.create()
    profile = ConnectionProfile.from_json(json.dumps(public_profile(method="generated-ca", trust={
        "kind": "scoped-ca", "certificate": ca.pem, "fingerprint": ca.fingerprint})))
    assert ConnectionProfile.from_json(profile.to_json()) == profile
    assert "PRIVATE KEY" not in profile.to_json()
    with pytest.raises(ProfileError):
        replace(profile, ca_fingerprint="sha256:" + "0" * 64)
    with pytest.raises(ProfileError):
        replace(profile, certificate=ca.pem + ca.pem)
    leaf = ca.issue(tmp_path / "leaf").certificate.read_text()
    with pytest.raises(ProfileError):
        replace(profile, certificate=leaf)
    with pytest.raises(ProfileError):
        replace(profile, certificate="-----BEGIN CERTIFICATE-----\nYQ==\n-----END CERTIFICATE-----")


def test_staging_requires_explicit_trust_decision_or_independent_complete_fingerprint():
    document = json.dumps(public_profile())
    unverified = stage_profile(document)
    assert not unverified.independently_verified
    assert stage_profile(document, expected_fingerprint=unverified.profile.fingerprint).independently_verified
    with pytest.raises(ProfileError):
        stage_profile(document, expected_fingerprint="sha256:" + "0" * 64)


def test_private_credential_roundtrip_binds_resource_and_surface_and_refuses_overwrite(tmp_path):
    private_files.create_dir(tmp_path / "secrets")
    path = tmp_path / "secrets" / "mcp.json"
    credential = RemoteCredential.generate(str(uuid4()), EntrySurface.MCP)
    write_credential(path, credential)
    assert credential.secret not in repr(credential)
    assert read_credential(path, resource_id=credential.resource_id, surface=EntrySurface.MCP) == credential
    with pytest.raises(private_files.PrivateFileError):
        write_credential(path, RemoteCredential.generate(credential.resource_id, EntrySurface.MCP))
    for resource, surface in ((str(uuid4()), EntrySurface.MCP), (credential.resource_id, EntrySurface.CLI)):
        with pytest.raises(ProfileError):
            read_credential(path, resource_id=resource, surface=surface)
    assert read_credential(path, resource_id=credential.resource_id, surface=EntrySurface.MCP) == credential


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; native private_files Windows tests own ACL behaviour")
def test_unsafe_credential_file_or_parent_refused_before_secret_read(tmp_path, monkeypatch):
    directory = tmp_path / "secrets"
    private_files.create_dir(directory)
    credential = RemoteCredential.generate(str(uuid4()), EntrySurface.MCP)
    path = directory / "key"
    write_credential(path, credential)
    directory.chmod(0o755)
    def prohibited(_path):
        pytest.fail("Credential was opened before private parent admission")
    with monkeypatch.context() as patch:
        patch.setattr(private_files, "open_private_file", prohibited)
        with pytest.raises(private_files.PrivateFileError):
            read_credential(path, resource_id=credential.resource_id, surface=EntrySurface.MCP)
    directory.chmod(0o700)
    path.chmod(0o644)
    with pytest.raises(private_files.PrivateFileError):
        read_credential(path, resource_id=credential.resource_id, surface=EntrySurface.MCP)
    path.chmod(0o600)
    alias = directory / "alias"
    alias.symlink_to(path)
    with pytest.raises(private_files.PrivateFileError):
        read_credential(alias, resource_id=credential.resource_id, surface=EntrySurface.MCP)


@pytest.mark.parametrize("secret", ["three-friendly-words", "x" * 42, "x" * 44, "x" * 42 + "B", "\n" + "x" * 42])
def test_short_or_noncanonical_secret_refused_without_echo(secret):
    with pytest.raises(ProfileError) as caught:
        RemoteCredential(str(uuid4()), EntrySurface.MCP, "id", secret)
    assert secret not in str(caught.value)
