"""Strict service-private credential authentication and pinned record refresh."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

import config
from _bootstrap import private_files
from _command_interface.remote_credentials import (
    CredentialRegistry, RemoteCredentialError, VerifiedRemoteCredential,
)
from brain_connection import EntrySurface, RemoteCredential


@pytest.fixture
def registration(tmp_path):
    directory = tmp_path / "credentials"
    private_files.create_dir(directory)
    now = [datetime(2026, 11, 15, 12, tzinfo=timezone.utc)]
    registry = CredentialRegistry(directory, clock=lambda: now[0])
    credential = RemoteCredential.generate(str(uuid4()), EntrySurface.MCP)
    binding = config.OperatorAuthenticationBinding("registered-key", "rob", "sha256:" + "a" * 64)
    return SimpleNamespace(directory=directory, registry=registry, credential=credential,
                           binding=binding, now=now)


def issue(registration, *, expires_at=None):
    registration.registry.issue(registration.credential, registration.binding, expires_at=expires_at)
    return verify(registration)


def verify(registration, bearer=None, *, resource_id=None, surface=EntrySurface.MCP):
    credential = registration.credential
    return registration.registry.verify(credential.bearer if bearer is None else bearer,
        resource_id=credential.resource_id if resource_id is None else resource_id, surface=surface)


def record_path(registration):
    return registration.directory / (registration.credential.credential_id + ".json")


def test_issue_verify_and_refresh_preserve_binding_without_secret_storage(registration):
    verified = issue(registration)
    assert verified.binding == registration.binding
    assert verified.surface is EntrySurface.MCP
    assert verified.resource_id == registration.credential.resource_id
    assert verified.credential_id == registration.credential.credential_id
    assert registration.registry.revalidate(verified) == verified
    assert verified.generation.startswith("sha256:")
    assert registration.credential.secret not in record_path(registration).read_text()
    assert registration.credential.secret not in repr(verified)
    assert registration.binding.registration_fingerprint not in repr(verified)
    assert "secret" not in json.loads(record_path(registration).read_text())


@pytest.mark.parametrize("case", ["absent", "bad-secret", "local-friendly", "empty", "wrong-resource", "wrong-surface"])
def test_invalid_credentials_have_no_default_or_local_fallback(registration, case):
    if case != "absent":
        issue(registration)
    arguments = {}
    if case == "bad-secret":
        other = RemoteCredential.generate(registration.credential.resource_id, EntrySurface.MCP)
        arguments["bearer"] = registration.credential.credential_id + "." + other.secret
    elif case == "local-friendly":
        arguments["bearer"] = "friendly-three-words"
    elif case == "empty":
        arguments["bearer"] = ""
    elif case == "wrong-resource":
        arguments["resource_id"] = str(uuid4())
    elif case == "wrong-surface":
        arguments["surface"] = EntrySurface.CLI
    with pytest.raises(RemoteCredentialError) as caught:
        verify(registration, **arguments)
    assert caught.value.code == "invalid_credential"
    assert registration.credential.secret not in str(caught.value)
    assert str(registration.directory) not in str(caught.value)


def test_revocation_is_monotonic_idempotent_and_invalidates_existing_proof(registration):
    verified = issue(registration)
    before = record_path(registration).read_bytes()
    registration.registry.revoke(verified.credential_id)
    marker = registration.directory / (verified.credential_id + ".revoked")
    marker_before = marker.read_bytes()
    registration.registry.revoke(verified.credential_id)
    assert marker.read_bytes() == marker_before
    assert record_path(registration).read_bytes() == before
    for call in (lambda: verify(registration), lambda: registration.registry.revalidate(verified)):
        with pytest.raises(RemoteCredentialError) as caught:
            call()
        assert caught.value.code == "revoked"
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.issue(registration.credential, registration.binding)
    assert caught.value.code == "conflict"


def test_expiry_is_current_and_cannot_be_refreshed_by_revalidation(registration):
    expiry = registration.now[0] + timedelta(seconds=1)
    verified = issue(registration, expires_at=expiry)
    assert verified.expires_at == expiry
    registration.now[0] = expiry
    for call in (lambda: verify(registration), lambda: registration.registry.revalidate(verified)):
        with pytest.raises(RemoteCredentialError) as caught:
            call()
        assert caught.value.code == "expired"
    registration.registry.revoke(verified.credential_id)
    with pytest.raises(RemoteCredentialError) as caught:
        verify(registration)
    assert caught.value.code == "revoked"


@pytest.mark.parametrize("expiry", [datetime(2026, 11, 16), datetime(2026, 11, 14, tzinfo=timezone.utc)])
def test_invalid_or_past_expiry_refused_before_registration(registration, expiry):
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.issue(registration.credential, registration.binding, expires_at=expiry)
    assert caught.value.code == "invalid_request"
    assert list(registration.directory.iterdir()) == []


def test_local_default_binding_and_duplicate_issuance_are_refused(registration):
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.issue(registration.credential, config.OperatorAuthenticationBinding("default"))
    assert caught.value.code == "invalid_request"
    assert list(registration.directory.iterdir()) == []
    verified = issue(registration)
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.issue(registration.credential, registration.binding)
    assert caught.value.code == "conflict"
    assert registration.registry.revalidate(verified) == verified


def test_record_restoration_cannot_restore_existing_generation(registration):
    verified = issue(registration)
    path = record_path(registration)
    original, info = path.read_bytes(), path.stat()
    replacement = registration.directory / "replacement"
    private_files.create_secret(replacement, original)
    replacement.replace(path)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    refreshed = verify(registration)
    assert refreshed.generation != verified.generation
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.revalidate(verified)
    assert caught.value.code == "changed"


def test_refresh_never_adopts_replaced_operator_binding(registration):
    verified = issue(registration)
    value = json.loads(record_path(registration).read_text())
    value["operator_id"] = "other"
    value["registration_fingerprint"] = "sha256:" + "b" * 64
    record_path(registration).write_text(json.dumps(value))
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.revalidate(verified)
    assert caught.value.code == "changed"


def test_deleted_registration_positively_revokes_existing_proof(registration):
    verified = issue(registration)
    record_path(registration).unlink()
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.revalidate(verified)
    assert caught.value.code == "revoked"


def test_proof_cannot_be_forged_or_moved_to_another_registry_instance(registration):
    verified = issue(registration)
    forged = VerifiedRemoteCredential(verified.resource_id, verified.credential_id,
        verified.surface, verified.binding, verified.generation, verified.expires_at)
    other = CredentialRegistry(registration.directory)
    for registry, proof in ((registration.registry, forged), (other, verified)):
        with pytest.raises(RemoteCredentialError) as caught:
            registry.revalidate(proof)
        assert caught.value.code == "invalid_credential"
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.revalidate(replace(verified, binding=config.OperatorAuthenticationBinding(
            "registered-key", "other", "sha256:" + "b" * 64)))
    assert caught.value.code == "changed"


@pytest.mark.parametrize("credential_id", ["../escape", "/absolute", "", "x" * 65, "injected\nvalue"])
def test_identifier_refusal_happens_before_private_file_io(registration, monkeypatch, credential_id):
    def prohibited(_path):
        pytest.fail("Invalid identifier reached private-file I/O")
    monkeypatch.setattr(private_files, "open_private_file", prohibited)
    with pytest.raises(RemoteCredentialError):
        registration.registry.revoke(credential_id)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode/symlink policy; native private_files tests own Windows ACLs")
def test_unsafe_parent_and_symlink_are_refused_before_credential_content(registration, monkeypatch):
    issue(registration)
    registration.directory.chmod(0o755)
    def prohibited(_path):
        pytest.fail("Private state was opened before directory admission")
    with monkeypatch.context() as patch:
        patch.setattr(private_files, "open_private_file", prohibited)
        with pytest.raises(RemoteCredentialError) as caught:
            verify(registration)
        assert caught.value.code == "unavailable"
    registration.directory.chmod(0o700)
    original = registration.directory / "original"
    record_path(registration).rename(original)
    record_path(registration).symlink_to(original)
    with pytest.raises(RemoteCredentialError) as caught:
        verify(registration)
    assert caught.value.code == "unavailable"


@pytest.mark.parametrize("case", ["oversize", "duplicate", "malformed", "missing-field", "bad-revocation"])
def test_unverifiable_state_fails_closed_without_echoing_private_content(registration, case):
    issue(registration)
    path = record_path(registration)
    if case == "oversize":
        path.write_bytes(b"x" * 8193)
    elif case == "duplicate":
        path.write_text('{"schema":"one","schema":"two"}')
    elif case == "malformed":
        path.write_text("{private backend detail")
    elif case == "missing-field":
        value = json.loads(path.read_text())
        del value["secret_digest"]
        path.write_text(json.dumps(value))
    else:
        private_files.create_secret(registration.directory / (registration.credential.credential_id + ".revoked"),
                                    b'{"schema":"unknown"}')
    with pytest.raises(RemoteCredentialError) as caught:
        verify(registration)
    assert caught.value.code == "unavailable"
    assert "backend detail" not in str(caught.value)
    assert registration.credential.secret not in str(caught.value)


"""UNRUN additions to tests/application/test_remote_credentials.py."""


def test_administration_inspection_is_read_only_and_does_not_authenticate_expired_or_revoked(registration):
    expiry = registration.now[0] + timedelta(seconds=1)
    verified = issue(registration, expires_at=expiry)
    before = record_path(registration).read_bytes()
    metadata = registration.registry.inspect_registration(verified.credential_id)
    assert metadata.resource_id == registration.credential.resource_id
    assert metadata.surface is EntrySurface.MCP and metadata.operator_id == "rob"
    assert metadata.expires_at == expiry and not metadata.revoked
    assert registration.credential.secret not in repr(metadata)
    assert "secret_digest" not in repr(metadata) and "registration_fingerprint" not in repr(metadata)
    assert record_path(registration).read_bytes() == before
    registration.now[0] = expiry
    assert registration.registry.inspect_registration(verified.credential_id) == metadata
    with pytest.raises(RemoteCredentialError) as caught:
        verify(registration)
    assert caught.value.code == "expired"
    registration.registry.revoke(verified.credential_id)
    revoked = registration.registry.inspect_registration(verified.credential_id)
    assert revoked.revoked and revoked.revision != metadata.revision
    assert record_path(registration).read_bytes() == before
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.revalidate(verified)
    assert caught.value.code == "revoked"


def test_administration_inspection_keeps_canonical_record_validation(registration):
    verified = issue(registration)
    value = json.loads(record_path(registration).read_text())
    value["surface"] = "invented-surface"
    record_path(registration).write_text(json.dumps(value))
    with pytest.raises(RemoteCredentialError) as caught:
        registration.registry.inspect_registration(verified.credential_id)
    assert caught.value.code == "unavailable"
