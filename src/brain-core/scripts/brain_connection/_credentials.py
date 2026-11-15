"""Private credential files, separate from public connection profiles."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import secrets

from _bootstrap import private_files
from ._profile import ProfileError, _json, _resource_id
from ._secrets import generate_secret, validate_secret


class EntrySurface(StrEnum):
    CLI = "cli"
    MCP = "mcp"

    @property
    def owner_kind(self):
        """Use the same receipt/consent namespace kind on both sides of the connection."""
        return {EntrySurface.CLI: "cli-job", EntrySurface.MCP: "mcp-instance"}[self]


@dataclass(frozen=True, slots=True)
class RemoteCredential:
    """High-entropy material bound to a resource and entry surface; not a grant."""

    resource_id: str
    surface: EntrySurface
    credential_id: str
    secret: str = field(repr=False)

    def __post_init__(self):
        _resource_id(self.resource_id)
        if not isinstance(self.surface, EntrySurface):
            raise ProfileError("Credential surface must be CLI or MCP.")
        if (not isinstance(self.credential_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.credential_id)):
            raise ProfileError("Credential ID is invalid.")
        try:
            validate_secret(self.secret)
        except ValueError:
            raise ProfileError("Credential must contain 32 bytes of canonical encoded secret material.") from None

    @classmethod
    def generate(cls, resource_id: str, surface: EntrySurface) -> RemoteCredential:
        """Create material for administrator registration, without granting authority."""
        return cls(resource_id, surface, secrets.token_hex(16), generate_secret())

    @property
    def bearer(self) -> str:
        return self.credential_id + "." + self.secret


def write_credential(path: Path, credential: RemoteCredential) -> None:
    """Create once in an already-private directory; never overwrite a credential."""
    private_files.validate_existing_dir(path.parent)
    data = json.dumps({"schema": "brain.credential/1", "resource_id": credential.resource_id,
                       "surface": credential.surface.value, "credential_id": credential.credential_id,
                       "secret": credential.secret}, sort_keys=True).encode()
    private_files.create_secret(path, data)


def read_credential(path: Path, *, resource_id: str, surface: EntrySurface) -> RemoteCredential:
    """Read the same privacy-validated fd and check its resource/surface binding."""
    _resource_id(resource_id)
    if not isinstance(surface, EntrySurface):
        raise ProfileError("Credential surface must be CLI or MCP.")
    private_files.validate_existing_dir(path.parent)
    descriptor = private_files.open_private_file(path)
    try:
        data = os.read(descriptor, 4097)
    finally:
        os.close(descriptor)
    if len(data) > 4096:
        raise ProfileError("Credential file exceeds its size limit.")
    value = _json(data)
    fields = {"schema", "resource_id", "surface", "credential_id", "secret"}
    if not isinstance(value, dict) or set(value) != fields or value["schema"] != "brain.credential/1":
        raise ProfileError("Credential file fields are invalid.")
    if value["resource_id"] != resource_id or value["surface"] != surface.value:
        raise ProfileError("Credential belongs to a different resource or surface.")
    return RemoteCredential(resource_id, surface, value["credential_id"], value["secret"])
