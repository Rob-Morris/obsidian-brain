"""Strict remote grants/surface/locality and canonical consent refresh."""

from copy import deepcopy
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from types import SimpleNamespace

import pytest

import config
from _common import hash_key
from _common._yaml import dump_mapping_text
from _bootstrap.consent_owner import ConsentOwner
from _bootstrap import private_files
from _application.consent import ConsentError, ConsentService
from _application.access_session import AuthorisationSession
from _application.registry import current_application_catalogue
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.remote_authorisation import RemoteAuthorisationResolver, RemoteAuthorityError
from brain_connection import EntrySurface, RemoteCredential


@pytest.fixture
def remote(tmp_path):
    root = tmp_path / "brain"
    (root / ".brain/local").mkdir(parents=True)
    private_files.create_dir(tmp_path / "credentials")
    catalogue = current_application_catalogue()
    allowed = [entry.command_id for entry in catalogue.entries]
    raw = {"vault": {"profiles": {"remote-full": {"allow": allowed}, "remote-none": {"allow": []}},
        "operators": [{"id": "one", "profile": "remote-full", "auth": {"type": "key", "hash": hash_key("local-one")}},
                      {"id": "two", "profile": "remote-full", "auth": {"type": "key", "hash": hash_key("local-two")}}]}}
    path = root / ".brain/config.yaml"
    path.write_text(dump_mapping_text(raw))
    resource, generation = str(uuid4()), str(uuid4())
    now = [datetime(2026, 11, 15, tzinfo=timezone.utc)]
    registry = CredentialRegistry(tmp_path / "credentials", clock=lambda: now[0])
    credentials = {}
    for key, surface in (("one-mcp", EntrySurface.MCP), ("one-cli", EntrySurface.CLI), ("two-mcp", EntrySurface.MCP)):
        credential = RemoteCredential.generate(resource, surface)
        _, binding = config.authenticate_operator_binding("local-" + key.split("-")[0], raw)
        registry.issue(credential, binding, expires_at=now[0] + timedelta(days=1))
        credentials[key] = credential
    resolver = RemoteAuthorisationResolver(vault_root=root, resource_id=resource,
        service_generation=generation, catalogue=catalogue, credentials=registry)
    with ExitStack() as cleanup:
        yield SimpleNamespace(root=root, path=path, raw=raw, registry=registry,
                              resolver=resolver, credentials=credentials, now=now, cleanup=cleanup)


def authenticate(remote, key="one-mcp"):
    credential = remote.credentials[key]
    return remote.resolver.authenticate(credential.bearer, surface=credential.surface)


def write_policy(remote, raw):
    remote.path.write_text(dump_mapping_text(raw))


def test_two_principals_keep_canonical_identity_and_cli_mcp_surface_difference(remote):
    first, second, cli = authenticate(remote), authenticate(remote, "two-mcp"), authenticate(remote, "one-cli")
    assert first.resolved.principal == cli.resolved.principal == "operator:one"
    assert second.resolved.principal == "operator:two"
    assert "vault.read-file" in first.resolved.policy.permissions
    assert "maintenance.list" not in first.resolved.policy.permissions
    remote.resolver.require_command(cli, "maintenance.list")
    with pytest.raises(RemoteAuthorityError) as caught:
        remote.resolver.require_command(first, "maintenance.list")
    assert caught.value.reason == "unsupported_remote"


@pytest.mark.parametrize("command", ["workspace.register", "workspace.rebind", "workspace.unregister",
                                      "workspace.configure-bootstrap", "workspace.update-metadata"])
def test_nested_controls_cannot_prepare_unsupported_locality(remote, command):
    authority = authenticate(remote, "one-cli")
    assert command not in authority.resolved.policy.permissions
    assert command not in authority.resolved.policy.initial
    service = consent_service(remote, authority)
    class ProhibitedResolver:
        def resolve(self, *_args, **_kwargs):
            pytest.fail("Unsupported target reached request resolution")
    def prohibited_content(_namespace):
        pytest.fail("Unsupported target reached preparation content I/O")
    session = AuthorisationSession(service, current_application_catalogue(), ProhibitedResolver(),
        receipts=None, content_for=prohibited_content, configuration_provider=lambda: None)
    access = session.bind(SimpleNamespace(invocation_id="test-unsupported-target"))
    with pytest.raises(ConsentError) as caught:
        access.prepare(command, {})
    assert caught.value.reason == "permission"


@pytest.mark.parametrize("bearer", [None, "", "three-friendly-words", "local-one", "unknown." + "A" * 43])
def test_bad_remote_credential_refuses_before_any_brain_policy_read(remote, monkeypatch, bearer):
    from _command_interface import remote_authorisation as owner
    def prohibited(*_args, **_kwargs):
        pytest.fail("Brain policy read before credential admission")
    monkeypatch.setattr(owner, "read_authorisation_sources", prohibited)
    with pytest.raises(RemoteAuthorityError) as caught:
        remote.resolver.authenticate(bearer, surface=EntrySurface.MCP)
    assert caught.value.reason == "authentication"


def test_explicit_remote_profile_required_even_when_local_default_would_admit(remote):
    raw = deepcopy(remote.raw)
    raw["vault"]["operators"][0].pop("profile")
    write_policy(remote, raw)
    with pytest.raises(RemoteAuthorityError) as caught:
        authenticate(remote)
    assert caught.value.reason == "permission"


def test_current_empty_grant_denies_reads_without_local_default_fallback(remote):
    raw = deepcopy(remote.raw)
    raw["vault"]["operators"][0]["profile"] = "remote-none"
    write_policy(remote, raw)
    authority = authenticate(remote)
    assert authority.resolved.principal == "operator:one"
    assert not authority.resolved.policy.permissions
    with pytest.raises(RemoteAuthorityError) as caught:
        remote.resolver.require_command(authority, "vault.read-file")
    assert caught.value.reason == "permission"


def consent_service(remote, authority):
    owner = ConsentOwner(remote.root)
    remote.cleanup.callback(owner.close)
    bound = remote.resolver.bind_owner(authority.credential, owner=owner)
    identity, policy = bound.refresh()
    catalogue = current_application_catalogue()
    return ConsentService(owner.store, identity, policy,
        {entry.command_id: entry.command_version for entry in catalogue.entries}, refresh=bound.refresh)


@pytest.mark.parametrize("change", ["credential-revoke", "credential-expire", "remove-registration", "rotate-registration", "grant-loss"])
def test_canonical_consent_guard_observes_changes_without_another_http_request(remote, change):
    authority = authenticate(remote)
    service = consent_service(remote, authority)
    service.check_permission("vault.read-file")
    raw = deepcopy(remote.raw)
    if change == "credential-revoke":
        remote.registry.revoke(authority.credential.credential_id)
    elif change == "credential-expire":
        remote.now[0] += timedelta(days=2)
    elif change == "remove-registration":
        raw["vault"]["operators"].pop(0)
        write_policy(remote, raw)
    elif change == "rotate-registration":
        raw["vault"]["operators"][0]["auth"]["hash"] = hash_key("replacement")
        write_policy(remote, raw)
    else:
        raw["vault"]["operators"][0]["profile"] = "remote-none"
        write_policy(remote, raw)
    with pytest.raises(ConsentError):
        service.check_permission("vault.read-file")


def test_source_cache_reuses_unchanged_parse_but_not_changed_policy(remote, monkeypatch):
    from _command_interface import remote_authorisation as owner
    original = owner.read_authorisation_sources
    reads = []
    def counted(*args, **kwargs):
        reads.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(owner, "read_authorisation_sources", counted)
    first = authenticate(remote)
    assert authenticate(remote).resolved.permission_generation == first.resolved.permission_generation
    assert reads == [True]
    raw = deepcopy(remote.raw)
    raw["vault"]["operators"][0]["profile"] = "remote-none"
    write_policy(remote, raw)
    assert not authenticate(remote).resolved.policy.permissions
    assert reads == [True, True]


def test_new_service_generation_changes_permission_identity_and_cannot_claim_mcp_as_cli(remote):
    first = authenticate(remote)
    resolver = RemoteAuthorisationResolver(vault_root=remote.root, resource_id=first.credential.resource_id,
        service_generation=str(uuid4()), catalogue=current_application_catalogue(), credentials=remote.registry)
    current = resolver.resolve(first.credential)
    assert first.resolved.permission_generation != current.resolved.permission_generation
    owner = ConsentOwner(remote.root)
    remote.cleanup.callback(owner.close)
    bound = resolver.bind_owner(first.credential, owner=owner)
    assert bound.kind == "mcp-instance"


def test_removed_registration_cannot_restore_old_owner_even_when_config_bytes_return(remote):
    authority = authenticate(remote)
    service = consent_service(remote, authority)
    service.check_permission("vault.read-file")
    raw = deepcopy(remote.raw)
    raw["vault"]["operators"].pop(0)
    write_policy(remote, raw)
    with pytest.raises(ConsentError):
        service.check_permission("vault.read-file")
    write_policy(remote, remote.raw)
    with pytest.raises(ConsentError) as caught:
        service.check_permission("vault.read-file")
    assert caught.value.reason == "context_changed"
    assert authenticate(remote).resolved.principal == "operator:one"


def test_unavailable_credential_storage_refuses_guard_without_permanent_revocation(remote):
    authority = authenticate(remote)
    service = consent_service(remote, authority)
    service.check_permission("vault.read-file")
    directory = remote.root.parent / "credentials"
    displaced = directory.with_name("credentials-unavailable")
    directory.rename(displaced)
    try:
        with pytest.raises(ConsentError) as caught:
            service.check_permission("vault.read-file")
        assert caught.value.reason == "authority_unavailable"
    finally:
        displaced.rename(directory)
    service.check_permission("vault.read-file")


def test_fixed_brain_root_replacement_refuses_before_policy_read(remote, monkeypatch):
    from _command_interface import remote_authorisation as owner
    authority = authenticate(remote)
    service = consent_service(remote, authority)
    service.check_permission("vault.read-file")
    displaced = remote.root.with_name("original-brain")
    remote.root.rename(displaced)
    remote.root.mkdir()
    def prohibited(*_args, **_kwargs):
        pytest.fail("Rebound root reached policy I/O")
    monkeypatch.setattr(owner, "read_authorisation_sources", prohibited)
    with pytest.raises(ConsentError) as caught:
        service.check_permission("vault.read-file")
    assert caught.value.reason == "context_changed"


@pytest.mark.parametrize("malformation", ["nonlist-allow", "list-profile"])
def test_malformed_current_policy_refuses_safely_then_repair_preserves_live_owner(remote, malformation):
    authority = authenticate(remote)
    service = consent_service(remote, authority)
    service.check_permission("vault.read-file")
    raw = deepcopy(remote.raw)
    if malformation == "nonlist-allow":
        raw["vault"]["profiles"]["remote-full"]["allow"] = 123
    else:
        raw["vault"]["operators"][0]["profile"] = ["private policy detail"]
    write_policy(remote, raw)
    with pytest.raises(ConsentError) as caught:
        service.check_permission("vault.read-file")
    assert caught.value.reason == "authority_unavailable"
    assert "private policy detail" not in str(caught.value)
    write_policy(remote, remote.raw)
    service.check_permission("vault.read-file")
