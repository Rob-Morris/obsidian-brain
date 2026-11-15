"""launcher-safe installed connection references, never endpoint URLs."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

from .owned_paths import owned_file
from .paths import config_home, state_home


class ConnectionReferenceError(ValueError):
    """A reserved/invalid reference is not an installed remote target."""


@dataclass(frozen=True, slots=True)
class ConnectionReference:
    """Pin local XDG roots and a canonical immutable profile-file identifier.

    Resolving this value parses no profile and loads no credentials or optional
    network/cryptography packages. Full managed validation still precedes use.
    """

    connection_id: str
    configuration_root: Path = field(default_factory=config_home)
    private_state_root: Path = field(default_factory=state_home, repr=False)

    def __post_init__(self):
        if not isinstance(self.connection_id, str):
            raise ConnectionReferenceError("Installed connection reference must contain a canonical UUID.")
        try:
            if str(UUID(self.connection_id)) != self.connection_id:
                raise ValueError()
        except ValueError:
            raise ConnectionReferenceError("Installed connection reference must contain a canonical UUID.") from None
        for name in ("configuration_root", "private_state_root"):
            root = Path(getattr(self, name))
            if not root.is_absolute():
                raise ConnectionReferenceError("Installed connection roots must be absolute local paths.")
            object.__setattr__(self, name, root.resolve())

    @classmethod
    def new(cls):
        """Allocate a local file identity; this creates no files or registry rows."""
        return cls(str(uuid4()))

    @classmethod
    def from_registry_value(cls, value):
        """Recognize only explicit installed references, never adopt opaque old rows."""
        if not isinstance(value, str) or not value.startswith("connection:"):
            raise ConnectionReferenceError("Remote Brain row is not an installed connection reference; explicitly import its profile.")
        return cls(value[len("connection:"):])

    @property
    def registry_value(self):
        return "connection:" + self.connection_id

    @property
    def profile_path(self):
        return self.configuration_root / "brain" / "connections" / (self.connection_id + ".json")

    @property
    def private_directory(self):
        """Credential/recovery namespace is separate from the public profile file."""
        return self.private_state_root / "brain" / "connections" / self.connection_id

    def require_installed(self):
        """Admit an existing ordinary file without interpreting its trust data.

        Reuse the canonical owned-layout owner: aliases above the selected XDG
        root are already canonicalized, while redirected owned descendants and
        endpoints refuse. This is a static-layout check, not hostile UID isolation.
        """
        try:
            owned_file(self.configuration_root,
                Path("brain/connections") / (self.connection_id + ".json"))
        except OSError:
            raise ConnectionReferenceError("Installed connection profile is missing or redirected; explicitly repair its installation.") from None
        return self
