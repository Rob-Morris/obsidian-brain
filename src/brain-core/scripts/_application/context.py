"""Trusted invocation context composed by adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Mapping, Protocol

if TYPE_CHECKING:
    from .preparation import OperationBinding
    from .access_session import AuthorisationSession
    from _bootstrap.workspace_validity import SelectedBinding

from .access_contracts import AuthorisationAccess
from .receipts import OwnedReceiptPort
from .types import (
    Authority,
    Availability,
    DependencyTier,
    EffectClass,
    SnapshotFreshness,
)


class Clock(Protocol):
    """Provide a trusted timezone-aware wall clock to application services."""

    def now(self) -> datetime: ...


class InvocationAdmission(Protocol):
    """Enter an approved operation at its domain owner's guarded boundary."""

    requires_binding: bool
    frozen_inputs: Mapping[str, object] | None

    def admit(self, binding: OperationBinding | None) -> None: ...

    def retain_content(self, source_key: str, content: bytes) -> dict: ...

    def read_pinned(self, source_key: str) -> bytes | None: ...


class DiagnosticReporter(Protocol):
    """Receive best-effort internal diagnostics without changing command results."""

    def report_failure(
        self,
        *,
        phase: str,
        command_id: str,
        correlation_id: str,
        error: BaseException,
    ) -> None: ...

    def record(self, event: str, *, family: str, **fields: object) -> None:
        """Record one content-free operational event in a named log family."""
        ...


@dataclass(frozen=True, slots=True)
class NullDiagnosticReporter:
    def report_failure(
        self,
        *,
        phase: str,
        command_id: str,
        correlation_id: str,
        error: BaseException,
    ) -> None:
        del phase, command_id, correlation_id, error

    def record(self, event: str, *, family: str, **fields: object) -> None:
        del event, family, fields


class MaintenanceInvoker(Protocol):
    """Run one automatic repair family as a fresh sibling invocation (DD-082).

    Only a standalone, keyless script context is given this port, so the
    maintenance pass cannot run from MCP, a CLI job or a keyed context.
    """

    def repair(self, family, *, invocation_id: str): ...


def report_failure_safely(
    context: "InvocationContext",
    *,
    phase: str,
    command_id: str,
    error: BaseException,
) -> None:
    """Report an invocation failure without letting diagnostics alter its outcome."""

    try:
        context.diagnostics.report_failure(
            phase=phase,
            command_id=command_id,
            correlation_id=context.correlation_id,
            error=error,
        )
    except Exception as reporter_error:
        try:
            sys.__stderr__.write(
                "Brain command diagnostic reporter failed while handling "
                f"{phase} for {command_id} ({type(reporter_error).__name__}).\n"
            )
        except Exception:
            # Diagnostic fallback must never change the command outcome.
            pass


def record_safely(context: "InvocationContext", event: str, *, family: str, **fields: object) -> None:
    """Record an operational event without letting diagnostics alter the outcome."""

    try:
        context.diagnostics.record(event, family=family, **fields)
    except Exception as reporter_error:
        try:
            sys.__stderr__.write(
                f"Brain diagnostic reporter failed while recording {event} ({type(reporter_error).__name__}).\n"
            )
        except Exception:
            pass


class ProviderPort(Protocol):
    """Identify one adapter-composed provider available to command executors."""

    @property
    def provider_id(self) -> str: ...


class CapabilitySnapshotStore(Protocol):
    """Read or refresh immutable provider-availability snapshots."""

    def refresh(
        self,
        provider_ids: tuple[str, ...],
        *,
        previous_token: str | None = None,
    ) -> "CapabilitySnapshot": ...

    def read(self, token: str) -> "CapabilitySnapshot | None": ...


class DerivedSnapshotStore(Protocol):
    """Load signature-refreshed derived router and retrieval snapshots."""

    def load_router(self) -> dict: ...

    def load_lexical_index(self) -> dict: ...

    def list_revision(self, location: str) -> str | None:
        """Identify a cheap maintained projection; None requires retained delivery."""
        ...

    def invalidate(self, *names: str) -> None: ...


class SessionMirrorPublisher(Protocol):
    """Publish the human-readable session mirror through an adapter-owned policy."""

    def publish(self, model: Mapping[str, object]) -> None: ...


class ResultDeliveryPort(Protocol):
    """Deliver produced output without granting source execution authority."""

    credential: str | None

    def source_finished(self, context, entry, admission, result) -> None: ...

    def begin(self, context, command_id: str, request=None): ...

    def finish(self, context, request, result, ticket) -> dict: ...

    def read(self, context, request) -> dict: ...

    def search(self, context, request) -> dict: ...

    def clear(self, context) -> None: ...


@dataclass(frozen=True, slots=True)
class ProviderBindings:
    """Immutable provider lookup keyed by unique provider identity."""

    providers: tuple[ProviderPort, ...] = ()

    def __post_init__(self) -> None:
        names = [provider.provider_id for provider in self.providers]
        if any(not name.strip() for name in names):
            raise ValueError("provider_id must be non-empty")
        if len(names) != len(set(names)):
            raise ValueError("provider bindings cannot contain duplicate provider_id values")

    def get(self, provider_id: str) -> ProviderPort | None:
        return next(
            (provider for provider in self.providers if provider.provider_id == provider_id),
            None,
        )

    def require(self, provider_id: str) -> ProviderPort:
        provider = self.get(provider_id)
        if provider is None:
            raise KeyError(f"provider is not bound: {provider_id}")
        return provider


@dataclass(frozen=True, slots=True)
class Capability:
    """Availability of one named capability in a trusted snapshot."""

    name: str
    availability: Availability

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("capability name must be non-empty")


@dataclass(frozen=True, slots=True)
class CapabilitySnapshot:
    """Point-in-time capability evidence used for one invocation boundary."""

    token: str
    freshness: SnapshotFreshness
    observed_at: datetime
    capabilities: tuple[Capability, ...] = ()

    def __post_init__(self) -> None:
        if not self.token.strip():
            raise ValueError("capability snapshot token must be non-empty")
        if self.observed_at.tzinfo is None:
            raise ValueError("capability snapshot observed_at must be timezone-aware")
        names = [capability.name for capability in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("capability snapshot cannot contain duplicate names")

    def availability_of(self, name: str) -> Availability:
        capability = next(
            (item for item in self.capabilities if item.name == name),
            None,
        )
        return Availability.UNKNOWN if capability is None else capability.availability


@dataclass(frozen=True, slots=True)
class SelectedBrain:
    """Trusted identity and absolute vault root selected by an adapter."""

    brain_id: str
    vault_root: Path

    def __post_init__(self) -> None:
        if not self.brain_id.strip():
            raise ValueError("selected Brain requires a non-empty brain_id")
        if not self.vault_root.is_absolute():
            raise ValueError("selected Brain vault_root must be absolute")


@dataclass(frozen=True, slots=True)
class InvocationContext:
    """Trusted, immutable execution facts composed outside semantic requests."""

    selected_brain: SelectedBrain
    profile: str
    dependency_tier: DependencyTier
    capabilities: CapabilitySnapshot
    providers: ProviderBindings
    correlation_id: str
    invocation_id: str
    receipt_reader: OwnedReceiptPort
    clock: Clock
    authorisation: AuthorisationSession | None = None
    access: AuthorisationAccess | None = None
    operation_id: str | None = None
    dry_run: bool = False
    workspace_dir: Path | None = None
    capability_snapshots: CapabilitySnapshotStore | None = None
    diagnostics: DiagnosticReporter = NullDiagnosticReporter()
    derived_snapshots: DerivedSnapshotStore | None = None
    session_mirror: SessionMirrorPublisher | None = None
    admission: InvocationAdmission | None = None
    maintenance: MaintenanceInvoker | None = None
    result_delivery: ResultDeliveryPort | None = None
    # The selected folder's verdict, classified once at composition; None means no folder was selected.
    workspace_verdict: SelectedBinding | None = None

    def __post_init__(self) -> None:
        if not self.profile.strip():
            raise ValueError("invocation context requires an authenticated profile")
        if not self.correlation_id.strip() or not self.invocation_id.strip():
            raise ValueError("invocation context requires correlation and invocation identifiers")
        if self.workspace_dir is not None and not self.workspace_dir.is_absolute():
            raise ValueError("invocation context workspace_dir must be absolute")
