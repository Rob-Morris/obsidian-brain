"""Stdlib-only authoritative catalogue for machine-global launcher commands."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re


LAUNCHER_CATALOGUE_SCHEMA = "brain.launcher-catalogue/1"
_COMMAND_ID = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*\.[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_PROJECTIONS = ("cli", "launcher", "mcp", "python", "script")


@dataclass(frozen=True, slots=True)
class LauncherProjection:
    projection: str
    supported: bool
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.projection not in _PROJECTIONS:
            raise ValueError(f"unknown launcher projection: {self.projection}")
        if self.supported and self.reason is not None:
            raise ValueError("supported launcher projection cannot carry an exclusion reason")
        if not self.supported and (self.reason is None or not self.reason.strip()):
            raise ValueError("unsupported launcher projection requires a reason")


def _projection_contract() -> tuple[LauncherProjection, ...]:
    return (
        LauncherProjection("cli", True),
        LauncherProjection("launcher", True),
        LauncherProjection("mcp", False, "machine-global launcher authority is not selected-Brain MCP"),
        LauncherProjection("python", False, "launcher entries have no synthetic application executor"),
        LauncherProjection("script", False, "selected-Brain direct scripts do not own launcher lifecycle"),
    )


@dataclass(frozen=True, slots=True)
class LauncherEntry:
    command_id: str
    command_version: int
    owner_ref: str
    entry_point: tuple[str, ...]
    authority: str
    effect_class: str
    retry_class: str
    required_providers: tuple[str, ...] = ()
    summary: str = ""
    projections: tuple[LauncherProjection, ...] = _projection_contract()
    owner: str = "launcher"
    dependency_tier: str = "bootstrap"
    locality: str = "machine_local"
    approval_transition: str | None = None

    def __post_init__(self) -> None:
        if not _COMMAND_ID.fullmatch(self.command_id):
            raise ValueError(f"invalid launcher command identifier: {self.command_id}")
        if self.command_version < 1:
            raise ValueError("launcher command version must be positive")
        if self.owner != "launcher":
            raise ValueError("launcher entry owner must be launcher")
        if self.approval_transition not in {None, "add", "remove", "install", "version", "transport", "inventory", "prune"}:
            raise ValueError("unknown approval target transition")
        if self.dependency_tier != "bootstrap" or self.locality != "machine_local":
            raise ValueError("launcher entries must remain bootstrap-tier and machine-local")
        if not self.owner_ref.strip() or not self.entry_point:
            raise ValueError("launcher entries require an owner reference and entry point")
        if any(not part.strip() for part in self.entry_point):
            raise ValueError("launcher entry-point parts must be non-empty")
        if self.authority not in {"reader", "operator"}:
            raise ValueError("launcher authority must be reader or operator")
        if self.effect_class not in {"none", "machine_mutation"}:
            raise ValueError("launcher effect class must be none or machine_mutation")
        if self.retry_class not in {"safe", "receipt_required"}:
            raise ValueError("launcher retry class is invalid")
        if self.effect_class == "none" and self.retry_class != "safe":
            raise ValueError("read-only launcher entry must be safely retryable")
        if self.effect_class != "none" and self.retry_class != "receipt_required":
            raise ValueError("mutating launcher entry requires an outcome receipt")
        if self.required_providers != tuple(sorted(set(self.required_providers))):
            raise ValueError("launcher provider names must be unique and sorted")
        if not self.summary:
            object.__setattr__(self, "summary", _summary(self.command_id))
        if not self.summary.strip() or not self.summary.endswith("."):
            raise ValueError("launcher entry summary must be one non-empty sentence")
        projection_names = [projection.projection for projection in self.projections]
        if tuple(projection_names) != _PROJECTIONS:
            raise ValueError("launcher entry must describe every projection in canonical order")


@dataclass(frozen=True, slots=True)
class LauncherCatalogue:
    entries: tuple[LauncherEntry, ...]
    schema: str = LAUNCHER_CATALOGUE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != LAUNCHER_CATALOGUE_SCHEMA:
            raise ValueError(f"unsupported launcher catalogue schema: {self.schema}")
        ids = [entry.command_id for entry in self.entries]
        if ids != sorted(ids):
            raise ValueError("launcher catalogue entries must be sorted by command_id")
        if len(ids) != len(set(ids)):
            raise ValueError("launcher catalogue command identifiers must be unique")
        owners = [entry.owner_ref for entry in self.entries]
        if len(owners) != len(set(owners)):
            raise ValueError("launcher catalogue owner references must be unique")

    @property
    def fingerprint(self) -> str:
        payload = [
            {
                "command_id": entry.command_id,
                "command_version": entry.command_version,
                "owner": entry.owner,
                "owner_ref": entry.owner_ref,
                "entry_point": entry.entry_point,
                "dependency_tier": entry.dependency_tier,
                "locality": entry.locality,
                "required_providers": entry.required_providers,
                "authority": entry.authority,
                "effect_class": entry.effect_class,
                "approval_transition": entry.approval_transition,
                "retry_class": entry.retry_class,
                "summary": entry.summary,
                "projections": tuple(
                    (projection.projection, projection.supported, projection.reason)
                    for projection in entry.projections
                ),
            }
            for entry in self.entries
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _read(command_id: str, owner_ref: str, *entry_point: str, version: int = 1, summary: str = "") -> LauncherEntry:
    return LauncherEntry(command_id, version, owner_ref, entry_point, "reader", "none", "safe", summary=summary)


def _mutation(
    command_id: str, owner_ref: str, *entry_point: str, version: int = 1, approval_transition: str | None = None,
    summary: str = "",
) -> LauncherEntry:
    return LauncherEntry(
        command_id,
        version,
        owner_ref,
        entry_point,
        "operator",
        "machine_mutation",
        "receipt_required",
        required_providers=("caller_filesystem",),
        summary=summary,
        approval_transition=approval_transition,
    )


def _summary(command_id: str) -> str:
    noun, verb = command_id.split(".", 1)
    noun_words = noun.replace("-", " ")
    verb_words = verb.replace("-", " ")
    direct = {
        "configure": "Configure {noun}",
        "doctor": "Diagnose {noun} state",
        "install": "Install one {noun}",
        "inspect": "Inspect {noun} state",
        "list": "List registered {noun} resources",
        "migrate-legacy-installations": "Migrate legacy {noun} installations",
        "register": "Register one {noun}",
        "remove-orphans": "Remove orphaned {noun} resources",
        "remove-stale": "Remove stale {noun} records",
        "repair": "Repair {noun} state",
        "resolve": "Resolve one {noun}",
        "uninstall": "Uninstall one {noun}",
        "unregister": "Unregister one {noun}",
        "upgrade": "Upgrade one {noun}",
        "version": "Read the {noun} version",
    }
    if verb in direct:
        return direct[verb].format(noun=noun_words) + "."
    return f"{verb_words.capitalize()} for {noun_words}."


LAUNCHER_CATALOGUE = LauncherCatalogue(
    tuple(
        sorted(
            (
                _mutation("connection.import", "_launcher.connection:import", "brain", "connection", "import",
                          summary="Import one explicitly verified connection profile and separate private credentials."),
                _mutation("connection.check", "_launcher.connection:check", "brain", "connection", "check",
                    summary="Verify TLS, resource identity and optional read access or denial."),
                _mutation("connection.remove", "_launcher.connection:remove", "brain", "connection", "remove",
                          summary="Close recorded owners and remove local connection slots, preserving recovery."),
                _mutation("remote.setup", "_launcher.remote:setup", "brain", "remote", "setup",
                    summary="Prepare and explicitly administer one generated-CA Linux remote Brain."),
                _mutation("remote.remove", "_launcher.remote:remove", "brain", "remote", "remove",
                    summary="Prepare exact managed-unit removal while retaining private host data and recovery."),
                _read("remote.check", "_launcher.remote:check", "brain", "remote", "check",
                    summary="Inspect configured private host state without creating a consent owner."),
                _mutation("remote.serve", "_launcher.remote:serve", "brain", "remote", "serve",
                    summary="Run the configured local Brain service until its actual owners drain."),
                _mutation("remote-credential.issue", "_launcher.remote:credential-issue", "brain", "remote", "credential", "issue",
                    summary="Issue one private surface-bound remote credential for an existing operator."),
                _mutation("remote-credential.revoke", "_launcher.remote:credential-revoke", "brain", "remote", "credential", "revoke",
                    summary="Revoke one remote credential without terminating active native workers."),
                _read("remote-owner.list", "_launcher.remote_owner:list", "brain", "remote", "owner", "list",
                    summary="List current owner lifecycle metadata with an installed CLI credential."),
                _mutation("remote-owner.revoke", "_launcher.remote_owner:revoke", "brain", "remote", "owner", "revoke",
                    summary="Stop one permitted owner's admission and report actual drain state."),
                _mutation("approvals.configure", "_launcher.approvals:configure", "brain", "approvals", "configure"),
                _read("approvals.inspect", "_launcher.approvals:inspect", "brain", "approvals", "inspect"),
                _mutation(
                    "permission.set-profile",
                    "_launcher.permission:set-profile",
                    "brain",
                    "permission",
                    "set-profile",
                ),
                _mutation(
                    "agent-skill.configure",
                    "_launcher.agent_skill:configure",
                    "brain",
                    "agent-skill",
                    "configure",
                    version=2,
                ),
                _mutation(
                    "skill.expose",
                    "_launcher.agent_skill:expose",
                    "brain",
                    "skill",
                    "expose",
                    version=2,
                ),
                _mutation(
                    "skill.unexpose",
                    "_launcher.agent_skill:unexpose",
                    "brain",
                    "skill",
                    "unexpose",
                    version=2,
                ),
                _mutation(
                    "brain.clear-default",
                    "_launcher.registry:clear_default",
                    "brain",
                    "clear-default",
                ),
                _read("brain.doctor", "_launcher.doctor:doctor", "brain", "doctor", version=3),
                _read(
                    "brain.get-default",
                    "_launcher.registry:get_default",
                    "brain",
                    "get-default",
                ),
                _mutation(
                    "brain.install",
                    "_launcher.lifecycle:install",
                    "brain",
                    "install",
                    version=6,
                    approval_transition="install",
                ),
                _read("brain.list", "_launcher.registry:list", "brain", "list", version=2),
                _mutation(
                    "brain.migrate-legacy-installations",
                    "_launcher.machine:migrate_legacy_installations",
                    "brain",
                    "migrate-legacy-installations",
                    version=2,
                    approval_transition="inventory",
                ),
                _mutation(
                    "brain.register", "_launcher.registry:register", "brain", "register", version=2,
                    approval_transition="add",
                ),
                _read(
                    "brain.resolve", "_launcher.registry:resolve", "brain", "resolve", version=2
                ),
                _mutation(
                    "brain.set-default",
                    "_launcher.registry:set_default",
                    "brain",
                    "set-default",
                    approval_transition="transport",
                ),
                _mutation(
                    "brain.uninstall",
                    "_launcher.lifecycle:uninstall",
                    "brain",
                    "uninstall",
                    version=3,
                    approval_transition="remove",
                ),
                _mutation(
                    "brain.unregister",
                    "_launcher.registry:unregister",
                    "brain",
                    "unregister",
                    version=2,
                    approval_transition="remove",
                ),
                LauncherEntry(
                    "brain.upgrade",
                    4,
                    "_launcher.lifecycle:upgrade",
                    ("brain", "upgrade"),
                    "operator",
                    "machine_mutation",
                    "receipt_required",
                    required_providers=("caller_filesystem",),
                    approval_transition="version",
                ),
                _read("brain.version", "_launcher.version:version", "brain", "version"),
                _mutation("workspace.upgrade", "_launcher.workspace:upgrade", "brain", "workspace", "upgrade",
                          summary="Upgrade workspace metadata for an explicit folder, Brain or machine workset."),
                _read("workspace.discover", "_launcher.workspace:discover", "brain", "workspace", "discover",
                      summary="Discover workspace manifests within explicitly selected local roots without registration."),
                _mutation(
                    "mcp.configure",
                    "_launcher.mcp:configure",
                    "brain",
                    "mcp",
                    "configure",
                    version=4,
                    approval_transition="transport",
                ),
                _mutation(
                    "mcp.repair",
                    "_launcher.mcp:repair",
                    "brain",
                    "mcp",
                    "repair",
                    version=4,
                    approval_transition="transport",
                ),
                _mutation("mcp.migrate", "_launcher.mcp:migrate", "brain", "mcp", "migrate", version=2, approval_transition="transport"),
                LauncherEntry(
                    "operator.generate-key",
                    1,
                    "_launcher.operator:generate_key",
                    ("brain", "operator", "generate-key"),
                    "operator",
                    "none",
                    "safe",
                ),
                _mutation(
                    "runtime.repair",
                    "_launcher.runtime:repair",
                    "brain",
                    "runtime",
                    "repair",
                ),
                _read(
                    "runtime.inspect",
                    "_launcher.managed_runtime:inspect",
                    "brain",
                    "runtime",
                    "inspect",
                ),
                _mutation(
                    "runtime.remove-orphans",
                    "_launcher.machine:remove_orphans",
                    "brain",
                    "runtime",
                    "remove-orphans",
                ),
                _mutation(
                    "registry.remove-stale",
                    "_launcher.registry:remove_stale",
                    "brain",
                    "registry",
                    "remove-stale",
                    version=2,
                    approval_transition="prune",
                ),
                _mutation(
                    "machine-maintenance.run",
                    "_launcher.machine_maintenance:run",
                    "brain",
                    "machine-maintenance",
                    "run",
                    summary="Run one bounded machine maintenance pass over Doctor's feed.",
                ),
                _read(
                    "machine-maintenance.list",
                    "_launcher.machine_maintenance:list",
                    "brain",
                    "machine-maintenance",
                    "list",
                    summary="List machine maintenance findings that need a person, with claim state.",
                ),
                _mutation(
                    "machine-maintenance.claim",
                    "_launcher.machine_maintenance:claim",
                    "brain",
                    "machine-maintenance",
                    "claim",
                    summary="Claim a machine maintenance finding for one hour.",
                ),
                _mutation(
                    "machine-maintenance.dismiss",
                    "_launcher.machine_maintenance:dismiss",
                    "brain",
                    "machine-maintenance",
                    "dismiss",
                    summary="Dismiss a machine judgement finding at its current evidence.",
                ),
                _mutation(
                    "machine-maintenance.release",
                    "_launcher.machine_maintenance:release",
                    "brain",
                    "machine-maintenance",
                    "release",
                    summary="Release a claimed machine maintenance finding.",
                ),
            ),
            key=lambda entry: entry.command_id,
        )
    )
)
