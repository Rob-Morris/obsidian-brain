"""Strict remote invocation composition over the canonical application owners."""

from __future__ import annotations

from .direct import DirectContextError, DirectIdentity, _TrustedContextComposer
from .remote_authorisation import RemoteOwnerAuthority


class RemoteContextComposer(_TrustedContextComposer):
    """Compose calls for one verified service-owned logical client.

    The host retains ``authority`` and its ConsentOwner across reconnects. This
    composer owns only its private connection; closing it never ends the owner.
    Root, resource, catalogue and owner kind are fixed by the bound authority.
    """

    def __init__(self, *, authority: RemoteOwnerAuthority, clock=None,
                 derived_snapshots=None, session_mirror=None):
        if not isinstance(authority, RemoteOwnerAuthority):
            raise ValueError("Remote composition requires bound service-owned authority.")
        authority.current()
        self._authority = authority
        self._identity = None
        connection = authority.owner.connect()
        try:
            super().__init__(vault_root=authority.vault_root, catalogue=authority.catalogue,
                owner_store=connection, context_kind=authority.kind,
                context_id=authority.context_id, close_channel=connection.close,
                clock=clock, derived_snapshots=derived_snapshots, session_mirror=session_mirror)
        except BaseException:
            connection.close()
            raise

    def _current(self):
        if self._closed:
            raise DirectContextError("remote context composer is closed")
        return self._authority.current()

    def _resolved_identity(self, authority):
        resolved = authority.resolved
        identity = DirectIdentity(resolved.config, resolved.profile, resolved.principal,
                                  resolved.policy.permissions, resolved)
        with self._lock:
            # The shared provider cache retains unchanged resolved inputs by
            # object identity, while every call still revalidates authority.
            if identity != self._identity:
                self._identity = identity
            return self._identity

    def identity(self) -> DirectIdentity:
        """Revalidate live authority before retaining unchanged provider inputs."""
        with self._lock:
            return self._resolved_identity(self._current())

    def _admit_identity(self, command_id):
        with self._lock:
            authority = self._current()
            self._authority.require_command(authority, command_id)
            return self._resolved_identity(authority)

    def _consent_identity(self, identity):
        return self._authority.consent_identity(identity.resolved)

    def _refresh_authorisation(self):
        if self._closed:
            raise DirectContextError("remote context composer is closed")
        return self._authority.refresh()

    def _brain_id(self) -> str:
        return self._authority.resource_id

    def compose(self, *, command_id: str, dry_run: bool = False,
                invocation_id: str | None = None, operation_id: str | None = None,
                result_session: str | None = None):
        """Admit a command before providers, preparation or output allocation.

        Invocation IDs are supplied only by trusted host composition. Requests
        cannot select local workspaces, maintenance ports or owner identity.
        """
        return self._compose(command_id=command_id, dry_run=dry_run,
            invocation_id=invocation_id, operation_id=operation_id,
            result_session=result_session)

    def compose_receipt_read(self, *, invocation_id: str | None = None,
                             result_session: str | None = None):
        """Compose only canonical invocation.read, with optional existing output proof.

        A holderless STATUS must not allocate a result namespace. A supplied
        holder uses ordinary authenticated result delivery; invalid, foreign or
        new-session selectors refuse. The host may replace only receipt_reader
        with a verified original ownership locator after composition. This does
        not adopt its consent, current authority or effect writer.

        Composition alone is not a disclosure workflow. Without a holder, the
        host must capture service.result_delivery_stamp("invocation.read")
        before lookup and pass that stamp to service.check_result_delivery
        after lookup, before projecting or emitting any receipt data.
        """
        if result_session is not None:
            return self._compose(command_id="invocation.read", invocation_id=invocation_id,
                                 result_session=result_session)
        context, _identity = self._compose_context(command_id="invocation.read",
                                                  invocation_id=invocation_id)
        return context
