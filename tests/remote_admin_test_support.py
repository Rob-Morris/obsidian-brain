"""Real isolated registered-administrator host fixture for F7 owner tests."""
from types import SimpleNamespace
import pytest
from _application.registry import current_application_catalogue
from _bootstrap import private_files
from _common._yaml import dump_mapping_text
from _command_interface.remote_credential_admin import LocalCredentialAdministration
from _command_interface.remote_certificates import create_generated_authority
from _command_interface.remote_host import HostConfiguration, initialize_host_state
from brain_connection import EntrySurface
from remote_test_support import hosted


@pytest.fixture
def administration(hosted):
    catalogue = current_application_catalogue()
    raw = hosted.raw
    raw["vault"]["profiles"]["administrator"] = {"allow": [entry.command_id for entry in catalogue.entries]}
    raw["vault"]["operators"][0]["profile"] = "administrator"
    hosted.path.write_text(dump_mapping_text(raw))
    parent = hosted.tmp / "credential-admin"
    private_files.create_dir(parent)
    material = create_generated_authority(parent / "authority", vault_root=hosted.root,
        resource_id=hosted.resource, endpoint="https://127.0.0.1:8443/brain", confirmed_names=("127.0.0.1",))
    configuration = HostConfiguration.capture(vault_root=hosted.root, profile=material.profile,
        bind_address="127.0.0.1", port=8443, authority_directory=material.authority_directory,
        certificate_generation=material.generation_id, confirmed_names=("127.0.0.1",))
    directory = parent / "service"
    initialize_host_state(directory, configuration)
    owner = LocalCredentialAdministration(vault_root=hosted.root, catalogue=catalogue)
    def plan(surface=EntrySurface.MCP, filename="remote.json", operator="two"):
        return owner.plan_issue(state_directory=directory, operator_key="local-one", operator_id=operator,
            surface=surface, output_path=parent / filename)
    return SimpleNamespace(hosted=hosted, directory=directory, owner=owner, plan=plan,
        parent=parent, material=material, configuration=configuration, catalogue=catalogue)



def fail_after_lock_release(lock, *, after=1):
    """Keep real exclusion, then model its release/close failure after work."""
    from contextlib import contextmanager
    calls = 0
    @contextmanager
    def failing(*args, **kwargs):
        nonlocal calls
        calls += 1
        with lock(*args, **kwargs):
            yield
        if calls == after:
            raise OSError("modelled lock release failure")
    return failing
