"""Shared connection boundary for remote CLI and stdio MCP callers.

Profiles contain public connection/trust data only. Credentials stay separate,
and a connection never broadens trust or replays an interrupted invocation.
Importing profile values does not load the network runtime.
"""

from ._profile import ConnectionProfile, ProfileError, StagedProfile, stage_profile
from ._credentials import EntrySurface, RemoteCredential, read_credential, write_credential
from ._protocol import ConnectionOperation

__all__ = (
    "ConnectionProfile", "ProfileError", "StagedProfile", "stage_profile",
    "EntrySurface", "RemoteCredential", "read_credential", "write_credential",
    "ConnectionFailure", "ConnectionOperation", "EndpointConnection",
    "RemoteClient", "ClientFailure",
)


def __getattr__(name):
    if name in {"RemoteClient", "ClientFailure"}:
        from . import _client
        return getattr(_client, name)
    if name in {"ConnectionFailure", "EndpointConnection"}:
        from . import _transport
        return getattr(_transport, name)
    raise AttributeError(name)
