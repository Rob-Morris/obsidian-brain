"""explicit installed profile import, unexposed by current CLI commands.

Calling install_staged_profile is the explicit installation decision. Bare
target resolution imports only connection_reference; full profile parsing lives
here and runs after managed handoff, before credential loading or networking.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path

from . import private_files
from .connection_reference import ConnectionReference
from .owned_paths import owned_directory


class ConnectionInstallationError(RuntimeError):
    """Fixed partial-install facts; never expose profile bodies, proofs or backend text."""

    def __init__(self, code, reference):
        self.code = code
        self.reference = reference
        super().__init__({
            "unavailable": "Installed profile could not be read or validated; explicitly repair this connection.",
            "publication_uncertain": "Profile publication could not be confirmed; inspect or retry this exact installed reference explicitly. No credential or network operation was attempted.",
            "conflict": "Installed reference contains a different profile; import under a fresh reference instead of replacing trust silently.",
            "registration_unconfirmed": "Profile is installed but alias registration could not be confirmed; inspect and retry this exact reference explicitly after resolving any alias conflict.",
        }[code])


@dataclass(frozen=True, slots=True)
class ConnectionInstallation:
    reference: ConnectionReference
    profile_fingerprint: str
    brain_id: str
    profile_created: bool
    registry_changed: bool


def _installed_profile_bytes(reference: ConnectionReference):
    """One bounded private-fd reader for bare pinning and managed validation."""
    from brain_connection._profile import MAX_PROFILE_BYTES

    if not isinstance(reference, ConnectionReference):
        raise TypeError("Use an installed local connection reference.")
    try:
        reference.require_installed()
        descriptor = private_files.open_private_file(reference.profile_path)
        try:
            data = bytearray()
            while len(data) <= MAX_PROFILE_BYTES:
                block = os.read(descriptor, MAX_PROFILE_BYTES + 1 - len(data))
                if not block:
                    break
                data.extend(block)
        finally:
            os.close(descriptor)
        if len(data) > MAX_PROFILE_BYTES:
            raise ValueError("Profile exceeds its size limit.")
        return bytes(data)
    except (OSError, ValueError):
        raise ConnectionInstallationError("unavailable", reference) from None


def installed_profile_fingerprint(reference: ConnectionReference):
    """Pin complete installed canonical bytes without parsing CA or loading secrets.

    Explicit installation writes canonical to_json bytes. Managed startup checks
    both this byte pin and the fully validated canonical profile before use.
    """
    return "sha256:" + hashlib.sha256(_installed_profile_bytes(reference)).hexdigest()


def load_installed_profile(reference: ConnectionReference, *, expected_fingerprint=None):
    """Validate installed trust data and an optional earlier pin before secret use."""
    from brain_connection import ConnectionProfile

    data = _installed_profile_bytes(reference)
    if (expected_fingerprint is not None
            and "sha256:" + hashlib.sha256(data).hexdigest() != expected_fingerprint):
        raise ConnectionInstallationError("conflict", reference)
    try:
        profile = ConnectionProfile.from_json(data)
    except ValueError:
        raise ConnectionInstallationError("unavailable", reference) from None
    if expected_fingerprint is not None and profile.fingerprint != expected_fingerprint:
        raise ConnectionInstallationError("conflict", reference)
    return profile


def install_staged_profile(reference: ConnectionReference, staged, *, brain_id: str):
    """Explicit create-once profile import and alias publication, without credentials.

    Configuration-root creation and the installation decision belong to setup.
    This operation refuses silent replacement and reports a committed public
    file separately from failed alias registration. A retry selects this exact
    reference; it never adopts another file or generates an implicit new ID.
    """
    import vault_registry
    from brain_connection import StagedProfile

    if not isinstance(reference, ConnectionReference) or not isinstance(staged, StagedProfile):
        raise TypeError("Explicit installation requires a staged profile and local reference.")
    vault_registry._preview_connection_registration(reference, brain_id)
    owned_directory(reference.configuration_root, Path("brain/connections"), create=True)
    created = False
    try:
        private_files.create_secret(reference.profile_path, staged.profile.to_json().encode("utf-8"))
        created = True
    except private_files.PrivateFileError as error:
        if error.errno != errno.EEXIST:
            raise ConnectionInstallationError("publication_uncertain", reference) from None
        existing = load_installed_profile(reference)
        if existing != staged.profile:
            raise ConnectionInstallationError("conflict", reference) from None
    try:
        registered = vault_registry._register_connection_action(reference, brain_id)
    except (OSError, ValueError, RuntimeError):
        raise ConnectionInstallationError("registration_unconfirmed", reference) from None
    return ConnectionInstallation(reference, staged.profile.fingerprint,
        registered.brain_id, created, registered.changed)
