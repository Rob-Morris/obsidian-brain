"""Private credential issuance, revocation and honest partial-effect recovery."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from _application.registry import current_application_catalogue
from _bootstrap import private_files
from _common._yaml import dump_mapping_text
from _command_interface.remote_credential_admin import (LocalCredentialAdministration,
    CredentialAdministrationError, CredentialAdministrationIncomplete)
from _command_interface.remote_credentials import CredentialRegistry, RemoteCredentialError
from _command_interface.remote_certificates import create_generated_authority
from _command_interface.remote_host import HostConfiguration, initialize_host_state, RemoteHost
from brain_connection import EntrySurface, RemoteCredential, read_credential
from remote_test_support import hosted


from remote_admin_test_support import administration


def test_credential_preview_has_no_secret_then_private_output_precedes_registration(administration, monkeypatch):
    fixture = administration
    native = RemoteCredential.generate
    with monkeypatch.context() as patch:
        patch.setattr(RemoteCredential, "generate", lambda *_args: pytest.fail("preview generated token"))
        plan = fixture.plan()
        assert fixture.owner.check_issue(plan, operator_key="local-one") == plan
    assert not plan.output_path.exists() and not list((fixture.directory / "credentials").iterdir())
    native_issue = CredentialRegistry.issue
    def observe(registry, credential, binding, **options):
        private = read_credential(plan.output_path, resource_id=credential.resource_id, surface=credential.surface)
        assert private == credential
        return native_issue(registry, credential, binding, **options)
    monkeypatch.setattr(CredentialRegistry, "issue", observe)
    result = fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
    credential = read_credential(plan.output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
    assert result.status == "issued" and result.operator_id == "two"
    assert credential.secret not in repr(result) and credential.secret not in repr(plan)
    assert credential.secret not in json.dumps(asdict(result), default=str)
    registry = CredentialRegistry(fixture.directory / "credentials")
    assert registry.verify(credential.bearer, resource_id=fixture.hosted.resource,
                           surface=EntrySurface.MCP).binding.operator_id == "two"
    with pytest.raises(RemoteCredentialError):
        registry.verify(credential.bearer, resource_id=fixture.hosted.resource, surface=EntrySurface.CLI)


def test_credential_requires_current_registered_admin_and_preview_revision(administration):
    fixture = administration
    with pytest.raises(ValueError):
        fixture.owner.plan_issue(state_directory=fixture.directory, operator_key="local-two", operator_id="two",
            surface=EntrySurface.CLI, output_path=fixture.directory.parent / "denied.json")
    plan = fixture.plan()
    fixture.hosted.raw["vault"]["operators"][0]["profile"] = "remote-full"
    fixture.hosted.path.write_text(dump_mapping_text(fixture.hosted.raw))
    with pytest.raises(ValueError):
        fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
    assert not plan.output_path.exists()


def test_credential_registration_failure_retains_only_private_unregistered_output(administration, monkeypatch):
    fixture, plan = administration, administration.plan()
    def fail(*_args, **_options):
        raise OSError("fixture registration failure")
    monkeypatch.setattr(CredentialRegistry, "issue", fail)
    with pytest.raises(CredentialAdministrationIncomplete) as caught:
        fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
    assert plan.output_path.is_file()
    assert caught.value.phase == "registration" and caught.value.registration_attempted
    credential = read_credential(plan.output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
    assert credential.secret not in str(caught.value)
    assert not list((fixture.directory / "credentials").iterdir())


def test_credential_post_commit_confirmation_failure_never_removes_registered_material(administration, monkeypatch):
    fixture, plan = administration, administration.plan()
    native = CredentialRegistry.issue
    def commit_then_fail(registry, *args, **options):
        native(registry, *args, **options)
        raise OSError("fixture after committed registration")
    monkeypatch.setattr(CredentialRegistry, "issue", commit_then_fail)
    with pytest.raises(CredentialAdministrationIncomplete):
        fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
    credential = read_credential(plan.output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
    assert CredentialRegistry(fixture.directory / "credentials").verify(credential.bearer,
        resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)


def test_credential_revocation_works_while_actual_host_holds_its_serving_lock(administration):
    fixture, plan = administration, administration.plan()
    issued = fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
    host = RemoteHost.open(fixture.directory)
    try:
        revoke = fixture.owner.plan_revoke(state_directory=fixture.directory, operator_key="local-one",
                                          credential_id=issued.credential_id)
        result = fixture.owner.apply_revoke(revoke, operator_key="local-one", expected_revision=revoke.revision)
        assert result.status == "revoked"
        credential = read_credential(plan.output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
        with pytest.raises(RemoteCredentialError):
            host.credentials.verify(credential.bearer, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
    finally:
        for _ in range(130):
            if host.finish(.05):
                break
        assert host._closed


@pytest.mark.parametrize("action", ["issue", "revoke"])
@pytest.mark.parametrize("lock_name", ["vault_mutation_lock", "administration_lock"])
def test_credential_outer_lock_failure_retains_actual_registration(administration, monkeypatch, action, lock_name):
    from _command_interface import remote_credential_admin
    from remote_admin_test_support import fail_after_lock_release
    fixture, plan = administration, administration.plan()
    if action == "revoke":
        issued = fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
        revoke = fixture.owner.plan_revoke(state_directory=fixture.directory, operator_key="local-one",
            credential_id=issued.credential_id)
    native_lock = getattr(remote_credential_admin, lock_name)
    monkeypatch.setattr(remote_credential_admin, lock_name, fail_after_lock_release(native_lock))
    with pytest.raises(CredentialAdministrationIncomplete) as caught:
        if action == "issue":
            fixture.owner.apply_issue(plan, operator_key="local-one", expected_revision=plan.revision)
        else:
            fixture.owner.apply_revoke(revoke, operator_key="local-one", expected_revision=revoke.revision)
    credential = read_credential(plan.output_path, resource_id=fixture.hosted.resource, surface=EntrySurface.MCP)
    registered = CredentialRegistry(fixture.directory / "credentials").inspect_registration(credential.credential_id)
    assert registered.revoked is (action == "revoke")
    assert caught.value.credential_id == credential.credential_id
    assert caught.value.registration_attempted is (action == "issue")
    assert caught.value.revocation_attempted is (action == "revoke")
    assert "modelled" not in str(caught.value)
