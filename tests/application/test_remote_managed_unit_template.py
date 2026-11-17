"""Managed units preserve identity, network ordering and literal operator paths."""

from configparser import ConfigParser
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from _command_interface.remote_managed import LinuxServiceAccount, ManagedHostError, render_service_unit


def account():
    return LinuxServiceAccount("brainfixture", 1234, 1234, "brainfixture", (1234,),
        Path("/home/brainfixture"), Path("/opt/brain/bin/brain"), ())


def test_explicit_address_service_waits_for_network_configuration_without_restart():
    text = render_service_unit(account(), resource_id=str(uuid4()),
        state_directory=Path("/var/lib/brainfixture"), vault_root=Path("/srv/brain"))
    unit = ConfigParser(interpolation=None, strict=False)
    unit.read_string(text)
    assert "network-online.target" in unit["Unit"]["Wants"].split()
    assert {"network.target", "network-online.target"} <= set(unit["Unit"]["After"].split())
    assert unit["Service"]["Restart"] == "no"


@pytest.mark.parametrize("field", ["name", "group"])
@pytest.mark.parametrize("value", ["brain\nUser=root", "[Service]", "group name", "brain\rGroup=root",
    "brain%u", "brain#comment", "-brain", "1234", "", None])
def test_renderer_refuses_syntax_or_control_names_before_any_unit_is_published(field, value):
    selected = replace(account(), **{field: value})
    with pytest.raises(ManagedHostError, match="simple local names"):
        render_service_unit(selected, resource_id=str(uuid4()),
            state_directory=Path("/var/lib/brainfixture"), vault_root=Path("/srv/brain"))


def test_renderer_preserves_safe_local_names_and_literal_operator_paths():
    selected = replace(account(), name="_brain-user", group="brain.group-1")
    root = Path('/srv/Brain "$HOME" %n')
    text = render_service_unit(selected, resource_id=str(uuid4()),
        state_directory=Path("/var/lib/Brain state"), vault_root=root)
    assert "\nUser=_brain-user\nGroup=brain.group-1\n" in text
    assert ' --vault "/srv/Brain \\"$HOME\\" %%n" remote serve --state ' in text
    assert "SendSIGKILL=no\nTimeoutStopSec=infinity\nRestart=no\n" in text


@pytest.mark.parametrize("root,expected", [
    (Path("/"), "/"), (Path("/srv/brain"), "/srv/brain/"),
    (Path('/srv/Brain "quotes" $HOME %n \\literal'), '/srv/Brain "quotes" $HOME %%n \\literal/'),
    (Path('/srv/trailing\\'), '/srv/trailing\\/'),
])
def test_working_directory_uses_literal_directive_syntax(root, expected):
    text = render_service_unit(account(), resource_id=str(uuid4()),
        state_directory=Path("/var/lib/brainfixture"), vault_root=root)
    directive = next(line for line in text.splitlines() if line.startswith("WorkingDirectory="))
    assert directive == "WorkingDirectory=" + expected


def test_renderer_refuses_working_directory_that_systemd_executor_trims():
    with pytest.raises(ManagedHostError, match="cannot end in a space"):
        render_service_unit(account(), resource_id=str(uuid4()),
            state_directory=Path("/var/lib/brainfixture"), vault_root=Path("/srv/brain "))


@pytest.mark.parametrize("executable", [Path("/opt/brain's/bin/brain"),
    Path('/opt/brain"quoted/bin/brain'), Path('/opt/brain\\literal/bin/brain')])
def test_renderer_refuses_executable_characters_that_systemd_rejects(executable):
    with pytest.raises(ManagedHostError, match="cannot contain quotes or backslashes"):
        render_service_unit(replace(account(), executable=executable), resource_id=str(uuid4()),
            state_directory=Path("/var/lib/brainfixture"), vault_root=Path("/srv/brain"))
