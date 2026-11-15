"""generated-CA setup and controlled local certificate selection.

Plans are metadata only. Applies run as an existing non-root Linux service
account with an explicit current Brain administrator key. Privileged unit install
and process start/stop are separate, reviewable operations, never hidden effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace, asdict
from pathlib import Path
from uuid import uuid4

from _application.preparation import canonical_json, content_digest
from _bootstrap import private_files
from _bootstrap.consent_owner import validate_private_parent
from _bootstrap.file_lock import exclusive_file_lock
from _bootstrap.file_transaction import FilePlan, apply_file_changes
from _common import vault_mutation_lock
from brain_connection._profile import _endpoint, _json
from .remote_bootstrap import LocalRemoteAdministration
from .remote_certificates import create_generated_authority, load_generated_generation, renew_generated_leaf, _confirmed_names
from .remote_host import (HostConfiguration, initialize_host_state, read_host_configuration,
    administration_lock, _clear_proven_generations, _inspect_drained_generation, _record_bytes, _read_record, _generation_record, _file_signature)
from .remote_managed import (inspect_service_account, render_service_unit, unit_name, _linux,
    _uuid, validate_managed_process_record, require_stopped_managed_process, UnitInstallationPlan)


class RemoteSetupError(ValueError):
    """A local setup refusal before the requested transition is admitted."""


class RemoteSetupIncomplete(RuntimeError):
    """Retained setup evidence after partial or uncertain work. Completed stages do not
    imply rollback, service readiness or a safe automatic retry.
    """
    def __init__(self, *, state_directory, phase, completed=(), candidate_generation=None):
        self.state_directory, self.phase = state_directory, phase
        self.completed, self.candidate_generation = tuple(completed), candidate_generation
        super().__init__("Remote setup did not complete; inspect selected configuration and private staged state before another change.")


def _identity(path):
    info = path.stat(follow_symlinks=False)
    return info.st_dev, info.st_ino


def _fresh_path(root, path):
    path = Path(path)
    if not path.is_absolute():
        raise RemoteSetupError("Choose an explicit absolute path.")
    validate_private_parent(root, path.parent)
    try:
        path.lstat()
    except FileNotFoundError:
        return path
    raise RemoteSetupError("Setup destination already exists; it is not adopted, overwritten or recursively removed.")


@contextmanager
def stopped_service_lock(directory):
    """Exclusion alone is not drain proof; callers also inspect generation markers."""
    path = Path(directory) / "service.lock"
    descriptor = private_files.open_private_file(path)
    import os
    os.close(descriptor)
    with exclusive_file_lock(path, timeout=0, follow_symlinks=False, create_parent=False, single_link=True):
        yield


@dataclass(frozen=True, slots=True)
class GeneratedSetupPlan:
    """Secret-free installation intent bound to one Brain, existing non-root account
    and absent state/authority destinations. The unit text is prepared for later
    explicit privileged installation, not executed by this plan.
    """
    vault_root: Path
    root_identity: tuple[int, int]
    configuration_revision: str
    administrator_id: str
    account_name: str
    account_revision: str
    executable: Path
    state_directory: Path
    parent_identity: tuple[int, int]
    authority_directory: Path
    resource_id: str
    endpoint: str
    bind_address: str
    port: int
    confirmed_names: tuple[str, ...]
    unit_text: str

    @property
    def revision(self):
        """Bind all reviewed setup inputs, including account and destination
        identities, without generating CA material or creating state.
        """
        return content_digest(canonical_json({"schema": "brain.generated-setup-plan/1",
            **{key: (str(value) if isinstance(value, Path) else value)
               for key, value in asdict(self).items()}}))


@dataclass(frozen=True, slots=True)
class CertificateSelectionPlan:
    """A verified immutable candidate paired with the currently selected host revision.
    Selection still requires exclusive service access and completed generation drain
    evidence at apply.
    """
    state_directory: Path
    configuration_revision: str
    administrator_id: str
    host_revision: str
    before_generation: str
    candidate_generation: str
    profile_fingerprint: str

    @property
    def revision(self):
        """Bind the exact before/candidate certificate generations and unchanged public
        trust to the current administrator and host selection.
        """
        return content_digest(canonical_json({"schema": "brain.certificate-selection-plan/1",
            "state_directory": str(self.state_directory), "configuration_revision": self.configuration_revision,
            "administrator_id": self.administrator_id, "host_revision": self.host_revision,
            "before_generation": self.before_generation, "candidate_generation": self.candidate_generation,
            "profile_fingerprint": self.profile_fingerprint}))


@dataclass(frozen=True, slots=True)
class CertificateRenewalPlan:
    """Intent to stage a new leaf from the selected generated authority while retaining
    the current host selection. Staging does not restart or reconfigure a running
    service.
    """
    state_directory: Path
    configuration_revision: str
    administrator_id: str
    host_revision: str
    selected_generation: str

    @property
    def revision(self):
        """Bind leaf staging to the inspected administrator, host configuration and
        selected generation so renewal cannot silently follow a changed selection.
        """
        return content_digest(canonical_json({"schema": "brain.certificate-renewal-plan/1",
            "state_directory": str(self.state_directory), "configuration_revision": self.configuration_revision,
            "administrator_id": self.administrator_id, "host_revision": self.host_revision,
            "selected_generation": self.selected_generation}))


@dataclass(frozen=True, slots=True)
class RemoteReadinessPlan:
    """A local preview binding the configured host to an explicit installed connection
    and issued CLI credential. Matching metadata permits the self-test; it does not
    itself establish network readiness.
    """
    state_directory: Path
    configuration_revision: str
    administrator_id: str
    host_revision: str
    connection_id: str
    resource_id: str
    profile_fingerprint: str
    credential_id: str
    unit_plan_revision: str
    service_generation: str
    managed_process_revision: str

    @property
    def revision(self):
        """Bind the selected host and explicit client identities to the readiness
        preview; a successful later check is required to report remote-ready.
        """
        return content_digest(canonical_json({"schema": "brain.remote-readiness-plan/1",
            **{key: str(value) if isinstance(value, Path) else value for key, value in asdict(self).items()}}))


@dataclass(frozen=True, slots=True)
class RemoteReadinessResult:
    """Observed readiness and cleanup facts for the disposable check owner. Failure or
    uncertain completion remains explicit, with retained effect stages rather than
    an invented no-effect result.
    """
    status: str
    resource_id: str
    profile_fingerprint: str
    connection_id: str
    tls_resource_verified: bool
    authenticated_surface: str
    read_verified: bool
    no_grant_denial_verified: bool
    close_state: str
    failure: str | None
    outcome_unknown: bool
    completed_effects: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RemoteSetupResult:
    """An explicit preparation, staging, selection or reconciliation outcome. Prepared
    files and selected certificates do not certify that a listener is running or
    reachable.
    """
    status: str
    state_directory: Path
    resource_id: str
    profile_fingerprint: str
    selected_generation: str
    staged_generation: str | None = None
    unit_output: Path | None = None
    unit_installation_required: bool = False
    profile_output: Path | None = None


@dataclass(frozen=True, slots=True)
class RemoteConfigurationInspection:
    """Read-only host/certificate inventory. An available process lock proves exclusion
    only, not that abandoned generation work drained or that the remote endpoint is
    healthy.
    """
    state_directory: Path
    resource_id: str
    configuration_revision: str
    profile_fingerprint: str
    selected_generation: str
    certificate_status: str
    renewal_due: bool | None
    process_exclusion: str
    retained_generation_count: int
    quarantined_generation_count: int
    managed_installation_recorded: bool


@dataclass(frozen=True, slots=True)
class ReconciliationPlan:
    """An abandoned managed generation bound to its exact retained inventory and
    stopped-process/cgroup proof. Reconciliation preserves unknown source outcomes
    and cannot restore old consent.
    """
    state_directory: Path
    configuration_revision: str
    administrator_id: str
    host_revision: str
    generation: str
    inventory_revision: str
    stop_proof_revision: str
    prior_intent_revision: str | None

    @property
    def revision(self):
        """Bind the inspected abandoned generation, inventory, stop proof and prior
        reconciliation intent so apply cannot reuse evidence for changed retained
        state.
        """
        return content_digest(canonical_json({"schema": "brain.stopped-generation-reconciliation-plan/1",
            **{key: (str(value) if isinstance(value, Path) else value)
               for key, value in asdict(self).items()}}))


def _managed_generation_binding(configuration, directory):
    generation = _uuid(directory.name)
    validate_private_parent(configuration.vault_root, directory)
    base = _generation_record(configuration, generation)
    if _read_record(directory / "generation.json") != base:
        raise RemoteSetupError("Generation record does not match the configured Brain/resource.")
    managed = _read_record(directory / "managed-process.json")
    if (set(managed) != set(base) | {"process"} or
            {key: value for key, value in managed.items() if key != "process"} != {
                **base, "schema": "brain.remote-host-managed-generation/1"}):
        raise RemoteSetupError("Generation lacks its exact managed process binding.")
    validate_managed_process_record(managed["process"], resource_id=configuration.profile.resource_id)
    return base, managed


def _generation_inventory(configuration, directory):
    import os
    import re
    import stat
    from _staging import MAX_STAGING_FILES, MAX_STAGING_BYTES, MAX_STAGED_BODY_BYTES
    from _common._filesystem import is_atomic_write_temporary
    base, managed = _managed_generation_binding(configuration, directory)
    entries = []
    with os.scandir(directory) as source:
        top = []
        for entry in source:
            if len(top) >= 132:
                raise RemoteSetupError("Generation inventory exceeds its bounded owner/metadata limit.")
            top.append(entry)
    for entry in sorted(top, key=lambda value: value.name):
        path = directory / entry.name
        info = path.stat(follow_symlinks=False)
        if entry.name == "reconciliation.json":
            continue  # Its exact independent revision is bound by the plan below.
        if entry.name in {"generation.json", "managed-process.json"}:
            descriptor = private_files.open_private_file(path)
            os.close(descriptor)
            entries.append((entry.name, _file_signature(info)))
            continue
        if (not stat.S_ISDIR(info.st_mode) or not re.fullmatch(r"brain-owner-[A-Za-z0-9_-]{1,64}", entry.name)):
            raise RemoteSetupError("Generation contains unknown or redirected state; reconciliation is refused.")
        private_files.validate_existing_dir(path)
        children, total = [], 0
        with os.scandir(path) as source:
            for child in source:
                if len(children) >= MAX_STAGING_FILES + 1:
                    raise RemoteSetupError("Native pin inventory exceeds its bounded limit.")
                target = path / child.name
                prefix = child.name.split(".", 1)[0]
                if (not re.fullmatch(r"[0-9a-f]{64}", prefix)
                        or child.name != prefix and not is_atomic_write_temporary(child.name)):
                    raise RemoteSetupError("Native owner contains unknown state; no force cleanup is supported.")
                descriptor = private_files.open_private_file(target)
                try:
                    current = os.fstat(descriptor)
                    if current.st_nlink != 1 or current.st_size > MAX_STAGED_BODY_BYTES:
                        raise RemoteSetupError("Native pin metadata is unsafe or oversized.")
                    total += current.st_size
                    if total > MAX_STAGING_BYTES + MAX_STAGED_BODY_BYTES:
                        raise RemoteSetupError("Native pin inventory exceeds its bounded byte limit.")
                    children.append((child.name, _file_signature(current)))
                finally:
                    os.close(descriptor)
        entries.append((entry.name, _file_signature(info), sorted(children)))
    return content_digest(canonical_json({"generation": base, "entries": entries})), managed["process"]


class LocalRemoteSetup(LocalRemoteAdministration):
    """Native local plans over canonical admin, host, certificate and FilePlan owners."""

    def _configuration(self, directory):
        configuration = read_host_configuration(Path(directory))
        if configuration.vault_root != self._root or configuration.root_identity != self._root_identity:
            raise RemoteSetupError("Selected service state belongs to another Brain binding.")
        files = FilePlan()
        files.observe_directory(Path(directory))
        raw = files.read_bytes(Path(directory) / "config.json")
        if HostConfiguration.from_wire(_json(raw)) != configuration:
            raise RemoteSetupError("Private host configuration changed during inspection.")
        return configuration, files, content_digest(raw)

    def plan_setup(self, *, operator_key, service_account, executable, state_directory,
                   endpoint, bind_address, port, confirmed_names, resource_id=None):
        """Preview generated-CA hosting as the chosen existing non-root Linux account.
        Validate paths, names, numeric bind/port and the reviewed unit template
        without creating authority, service state or a listener.
        """
        _linux()
        actor = self.require_local_administrator(operator_key=operator_key)
        account = inspect_service_account(service_account, vault_root=self._root, executable=executable)
        directory = _fresh_path(self._root, state_directory)
        resource = _uuid(str(uuid4()) if resource_id is None else resource_id)
        authority = _fresh_path(self._root, directory.with_name(directory.name + "-authority-" + resource))
        names = tuple(confirmed_names)
        endpoint, _tokens = _confirmed_names(_endpoint(endpoint), names)
        # Existing HostConfiguration owns bind/port validation, but no fake CA is
        # manufactured for preview. These two primitive fields have no profile yet.
        import ipaddress
        if str(ipaddress.ip_address(bind_address)) != bind_address or type(port) is not int or not 1024 <= port <= 65535:
            raise RemoteSetupError("Choose an explicit canonical numeric bind and unprivileged port.")
        unit = render_service_unit(account, resource_id=resource, state_directory=directory, vault_root=self._root)
        return GeneratedSetupPlan(self._root, self._root_identity, actor.revision, actor.operator_id,
            account.name, account.revision, account.executable, directory, _identity(directory.parent),
            authority, resource, endpoint, bind_address, port, names, unit)

    def check_setup(self, plan: GeneratedSetupPlan, *, operator_key):
        """Rebuild the setup preview against the current account, administrator and
        absent destinations, refusing drift before authority staging.
        """
        if not isinstance(plan, GeneratedSetupPlan):
            raise RemoteSetupError("A native generated-CA setup preview is required.")
        current = self.plan_setup(operator_key=operator_key, service_account=plan.account_name,
            executable=plan.executable, state_directory=plan.state_directory, endpoint=plan.endpoint,
            bind_address=plan.bind_address, port=plan.port, confirmed_names=plan.confirmed_names,
            resource_id=plan.resource_id)
        if current != plan:
            raise RemoteSetupError("Setup preview is stale; inspect current account, authority and paths again.")
        return current

    def apply_setup(self, plan: GeneratedSetupPlan, *, operator_key, expected_revision):
        """Create private authority and host state, then export the public profile and
        prepared unit template. Publication failures retain completed stages for
        inspection; success means prepared, never installed, started or remote-
        ready.
        """
        if not isinstance(plan, GeneratedSetupPlan) or expected_revision != plan.revision:
            raise RemoteSetupError("Apply requires the exact native setup preview revision.")
        phase = None
        try:
            with vault_mutation_lock(self._root):
                self.check_setup(plan, operator_key=operator_key)
                completed, phase = [], "authority-staging"
                material = create_generated_authority(plan.authority_directory, vault_root=self._root,
                    resource_id=plan.resource_id, endpoint=plan.endpoint, confirmed_names=plan.confirmed_names)
                completed.append("authority")
                actor = self.require_local_administrator(operator_key=operator_key)
                if actor.revision != plan.configuration_revision or actor.operator_id != plan.administrator_id:
                    raise RemoteSetupError("Administrator configuration changed during staging.")
                phase = "host-state"
                configuration = HostConfiguration.capture(vault_root=self._root, profile=material.profile,
                    bind_address=plan.bind_address, port=plan.port, authority_directory=material.authority_directory,
                    certificate_generation=material.generation_id, confirmed_names=plan.confirmed_names)
                initialize_host_state(plan.state_directory, configuration)
                completed.append("host-state")
                phase = "public-profile"
                profile_output = plan.state_directory / "profile.json"
                private_files.create_secret(profile_output, material.profile.to_json().encode("utf-8"))
                completed.append("public-profile")
                phase = "unit-preparation"
                output = plan.state_directory / unit_name(plan.resource_id)
                private_files.create_secret(output, plan.unit_text.encode("utf-8"))
                completed.append("unit-file")
                # Public installation metadata only; no administrator key or
                # remote token is persisted or exported in this setup result.
                private_files.create_secret(plan.state_directory / "installation.json", _record_bytes({
                    "schema": "brain.remote-installation/1", "resource_id": plan.resource_id,
                    "vault_root": str(self._root), "root_identity": list(self._root_identity),
                    "account": plan.account_name, "account_revision": plan.account_revision,
                    "executable": str(plan.executable), "unit": unit_name(plan.resource_id),
                    "unit_revision": content_digest(plan.unit_text.encode("utf-8"))}))
                return RemoteSetupResult("prepared", plan.state_directory, plan.resource_id,
                    material.profile.fingerprint, material.generation_id, unit_output=output,
                    unit_installation_required=True, profile_output=profile_output)
        except RemoteSetupIncomplete:
            raise
        except Exception:
            if phase is None:
                raise
            raise RemoteSetupIncomplete(state_directory=plan.state_directory, phase=phase,
                completed=completed) from None

    def plan_selection(self, *, operator_key, state_directory, candidate_generation):
        """Verify an immutable leaf candidate against the current generated authority
        and profile before offering a selection preview. No host state is changed.
        """
        _linux()
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        material = load_generated_generation(configuration.authority_directory, candidate_generation,
            vault_root=self._root, expected_profile=configuration.profile, confirmed_names=configuration.confirmed_names)
        return CertificateSelectionPlan(Path(state_directory), actor.revision, actor.operator_id, revision,
            configuration.certificate_generation, material.generation_id, material.profile.fingerprint)

    def check_selection(self, plan: CertificateSelectionPlan, *, operator_key):
        """Revalidate the candidate and current host/administrator binding so selection
        cannot apply a preview made against a different leaf or policy state.
        """
        if not isinstance(plan, CertificateSelectionPlan):
            raise RemoteSetupError("A native certificate selection preview is required.")
        if self.plan_selection(operator_key=operator_key, state_directory=plan.state_directory,
                               candidate_generation=plan.candidate_generation) != plan:
            raise RemoteSetupError("Certificate selection preview is stale.")
        return plan

    def apply_selection(self, plan: CertificateSelectionPlan, *, operator_key, expected_revision):
        """Select the verified candidate only while excluding the serving process and
        inspecting completed drain proofs. Replace the exact observed configuration
        through FilePlan; retain candidate and uncertainty evidence on publication
        failure.
        """
        if not isinstance(plan, CertificateSelectionPlan) or expected_revision != plan.revision:
            raise RemoteSetupError("Apply requires the exact native selection preview revision.")
        phase = None
        try:
            with vault_mutation_lock(self._root), administration_lock(plan.state_directory), stopped_service_lock(plan.state_directory):
                self.check_selection(plan, operator_key=operator_key)
                configuration, files, revision = self._configuration(plan.state_directory)
                if revision != plan.host_revision:
                    raise RemoteSetupError("Selected host configuration changed after preview.")
                # A free process lock is not enough. Crashed/unclosed generations
                # refuse here; only actual completed drain proofs may be removed.
                phase = "obsolete-generation-cleanup"
                _clear_proven_generations(configuration, plan.state_directory / "generations")
                selected = replace(configuration, certificate_generation=plan.candidate_generation)
                files.write_text(plan.state_directory / "config.json", _record_bytes(selected.to_wire()).decode("ascii"))
                def before_write():
                    actor = self.require_local_administrator(operator_key=operator_key)
                    if actor.revision != plan.configuration_revision or actor.operator_id != plan.administrator_id:
                        raise RemoteSetupError("Administrator authority changed before configuration replacement.")
                    private_files.validate_existing_dir(plan.state_directory)
                    descriptor = private_files.open_private_file(plan.state_directory / "config.json")
                    import os
                    os.close(descriptor)
                    files.validate_dependencies()
                phase = "selection-publication"
                files.validate()
                apply_file_changes(files.changes(), before_write=before_write)
                confirmed = read_host_configuration(plan.state_directory)
                if confirmed != selected:
                    raise RemoteSetupError("Selected configuration could not be confirmed.")
                return RemoteSetupResult("selected", plan.state_directory, selected.profile.resource_id,
                    selected.profile.fingerprint, selected.certificate_generation)
        except RemoteSetupIncomplete:
            raise
        except Exception:
            if phase is None:
                raise
            raise RemoteSetupIncomplete(state_directory=plan.state_directory, phase=phase,
                candidate_generation=plan.candidate_generation) from None

    def plan_renewal(self, *, operator_key, state_directory):
        """Capture the current administrator and selected generated host state for a
        later leaf-staging operation; do not generate keys during preview.
        """
        _linux()
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        return CertificateRenewalPlan(Path(state_directory), actor.revision, actor.operator_id,
                                      revision, configuration.certificate_generation)

    def check_renewal(self, plan: CertificateRenewalPlan, *, operator_key):
        """Refuse staging if the administrator, selected host configuration or selected
        leaf changed after the renewal preview.
        """
        if not isinstance(plan, CertificateRenewalPlan) or self.plan_renewal(
                operator_key=operator_key, state_directory=plan.state_directory) != plan:
            raise RemoteSetupError("Certificate renewal preview is stale.")
        return plan

    def apply_renewal(self, plan: CertificateRenewalPlan, *, operator_key, expected_revision):
        """Stage a new immutable leaf pair under current administration guards while
        leaving the selected generation unchanged. A separate stopped/drained
        selection operation is required to use it.
        """
        if not isinstance(plan, CertificateRenewalPlan) or expected_revision != plan.revision:
            raise RemoteSetupError("Apply requires the exact native renewal preview revision.")
        staging_attempted = False
        try:
            with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                self.check_renewal(plan, operator_key=operator_key)
                configuration, _files, _revision = self._configuration(plan.state_directory)
                staging_attempted = True
                material = renew_generated_leaf(configuration.authority_directory, configuration.certificate_generation,
                    vault_root=self._root, expected_profile=configuration.profile,
                    confirmed_names=configuration.confirmed_names)
                # Staging is allowed while the old host runs. Selection is a separate
                # exact preview/apply that refuses until the old generation drains.
                return RemoteSetupResult("staged", plan.state_directory, configuration.profile.resource_id,
                    configuration.profile.fingerprint, configuration.certificate_generation,
                    staged_generation=material.generation_id)
        except RemoteSetupIncomplete:
            raise
        except Exception:
            if not staging_attempted:
                raise
            raise RemoteSetupIncomplete(state_directory=plan.state_directory, phase="leaf-staging") from None


    def plan_reconciliation(self, *, operator_key, state_directory, generation):
        """Inspect an exact abandoned managed generation under serving exclusion.
        Require verified stopped-process and recursive-cgroup evidence and an unused
        quarantine destination; refuse unknown state rather than deleting it.
        """
        _linux()
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        generation = _uuid(generation)
        directory = Path(state_directory) / "generations" / generation
        with stopped_service_lock(Path(state_directory)):
            inventory, process = _generation_inventory(configuration, directory)
            proof = require_stopped_managed_process(process, resource_id=configuration.profile.resource_id)
            marker = directory / "reconciliation.json"
            if marker.exists():
                record = _read_record(marker)
                expected = {"schema": "brain.generation-reconciliation-intent/1",
                    "resource_id": configuration.profile.resource_id, "generation": generation,
                    "vault_root": str(self._root), "root_identity": list(self._root_identity),
                    "inventory_revision": inventory, "source_outcomes": "unknown", "consent_restored": False}
                if record != expected:
                    raise RemoteSetupError("Prior reconciliation intent differs from the actual retained state.")
                intent = content_digest(canonical_json(record))
            else:
                intent = None
            _fresh_path(self._root, Path(state_directory) / "quarantine" / generation)
        return ReconciliationPlan(Path(state_directory), actor.revision, actor.operator_id, revision,
            generation, inventory, proof, intent)

    def check_reconciliation(self, plan: ReconciliationPlan, *, operator_key):
        """Recompute retained inventory, stopped-process proof and prior intent so a
        reconciliation preview cannot outlive the evidence it inspected.
        """
        if not isinstance(plan, ReconciliationPlan) or self.plan_reconciliation(operator_key=operator_key,
                state_directory=plan.state_directory, generation=plan.generation) != plan:
            raise RemoteSetupError("Stopped-generation reconciliation preview is stale.")
        return plan

    def apply_reconciliation(self, plan: ReconciliationPlan, *, operator_key, expected_revision):
        """Reprove exclusion and retained inventory, close old journal admission and
        move the exact generation into quarantine. Preserve pins, receipts and
        unknown source outcomes; partial failure requires inspection rather than
        automatic replay.
        """
        import os
        from .remote_journal import RemoteOperationJournal
        if not isinstance(plan, ReconciliationPlan) or expected_revision != plan.revision:
            raise RemoteSetupError("Apply requires the exact native reconciliation preview revision.")
        phase = None
        try:
            with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                # Recreate the preview before taking the final serving lock, then
                # prove the exact inventory and stopped process AGAIN while excluded.
                self.check_reconciliation(plan, operator_key=operator_key)
                with stopped_service_lock(plan.state_directory):
                    configuration, _files, revision = self._configuration(plan.state_directory)
                    directory = plan.state_directory / "generations" / plan.generation
                    inventory, process = _generation_inventory(configuration, directory)
                    proof = require_stopped_managed_process(process, resource_id=configuration.profile.resource_id)
                    if (revision, inventory, proof) != (plan.host_revision, plan.inventory_revision, plan.stop_proof_revision):
                        raise RemoteSetupError("Generation or stop proof changed before reconciliation.")
                    target = _fresh_path(self._root, plan.state_directory / "quarantine" / plan.generation)
                    phase = "reconciliation-intent"
                    if plan.prior_intent_revision is None:
                        private_files.create_secret(directory / "reconciliation.json", _record_bytes({
                            "schema": "brain.generation-reconciliation-intent/1",
                            "resource_id": configuration.profile.resource_id, "generation": plan.generation,
                            "vault_root": str(self._root), "root_identity": list(self._root_identity),
                            "inventory_revision": inventory, "source_outcomes": "unknown", "consent_restored": False}))
                    phase = "old-journal-admission-closure"
                    journal = RemoteOperationJournal(plan.state_directory / "journal",
                        configuration.profile.resource_id, str(uuid4()))
                    try:
                        journal.close_generation(plan.generation)
                    finally:
                        journal.close()
                    phase = "generation-quarantine"
                    # Exact private directory move, no recursive deletion or pin
                    # parsing. Old receipts/locators/output and unknown truth stay.
                    os.rename(directory, target)
                    for parent in (directory.parent, target.parent):
                        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
                    return RemoteSetupResult("quarantined-outcomes-unknown", plan.state_directory,
                        configuration.profile.resource_id, configuration.profile.fingerprint,
                        configuration.certificate_generation)
        except RemoteSetupIncomplete:
            raise
        except Exception:
            if phase is None:
                raise
            raise RemoteSetupIncomplete(state_directory=plan.state_directory, phase=phase) from None


    def check_configuration(self, *, operator_key, state_directory):
        """Inspect the selected generated certificate and bounded retained-state
        inventory without probing or starting the network service. Report lock
        exclusion separately from certificate validity and remote readiness.
        """
        import os
        from _bootstrap.file_lock import MutationLockError
        from .remote_certificates import CertificateError
        self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        status, due = "valid", None
        try:
            material = load_generated_generation(configuration.authority_directory,
                configuration.certificate_generation, vault_root=self._root,
                expected_profile=configuration.profile, confirmed_names=configuration.confirmed_names)
            due = material.health.renewal_due
        except CertificateError as error:
            status = "expired" if error.code == "expired" else "invalid"
        try:
            with stopped_service_lock(Path(state_directory)):
                exclusion = "available"
        except MutationLockError:
            exclusion = "held"
        def count(path):
            private_files.validate_existing_dir(path)
            result = 0
            with os.scandir(path) as entries:
                for _entry in entries:
                    result += 1
                    if result > 1024:
                        raise RemoteSetupError("Private lifecycle inventory exceeds its inspection bound.")
            return result
        recorded = Path(state_directory) / "installation.json"
        installation = _read_record(recorded) if recorded.exists() else None
        if installation is not None and (installation.get("schema") != "brain.remote-installation/1"
                or installation.get("resource_id") != configuration.profile.resource_id
                or installation.get("vault_root") != str(self._root)
                or installation.get("root_identity") != list(self._root_identity)):
            raise RemoteSetupError("Managed installation metadata does not match this Brain/resource.")
        return RemoteConfigurationInspection(Path(state_directory), configuration.profile.resource_id,
            revision, configuration.profile.fingerprint, configuration.certificate_generation,
            status, due, exclusion, count(Path(state_directory) / "generations"),
            count(Path(state_directory) / "quarantine"), installation is not None)


    def check_unit_generations(self, *, operator_key, state_directory, expected_revision):
        """Read-only final preflight; the root unit owner holds service.lock.

        This method never reacquires that lock and never clears a generation.
        The fixed privileged caller retains exclusion through its file mutation.
        """
        import os
        with vault_mutation_lock(self._root), administration_lock(Path(state_directory)):
            self.require_local_administrator(operator_key=operator_key)
            configuration, _files, revision = self._configuration(state_directory)
            if revision != expected_revision:
                raise RemoteSetupError("Selected host configuration changed after unit preview.")
            directory = Path(state_directory) / "generations"
            private_files.validate_existing_dir(directory)
            names = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if len(names) >= 32:
                        raise RemoteSetupError("Generation inventory exceeds the bounded inspection limit.")
                    names.append(entry.name)
            for name in sorted(names):
                _inspect_drained_generation(configuration, directory / _uuid(name))
            return True

    def _running_generation(self, configuration, state_directory, unit):
        import os
        from .remote_managed import require_running_managed_process
        directory = Path(state_directory) / "generations"
        private_files.validate_existing_dir(directory)
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if names:
                    raise RemoteSetupError("Managed readiness requires exactly one current host generation.")
                names.append(entry.name)
        if not names:
            raise RemoteSetupError("The configured owned service has no current host generation.")
        generation = _uuid(names[0])
        _base, managed = _managed_generation_binding(configuration, directory / generation)
        process = managed["process"]
        if (process["uid"] != unit.uid or process["unit"] != unit.unit
                or process["unit_revision"] != content_digest(unit.unit_text.encode("utf-8"))):
            raise RemoteSetupError("Current generation differs from the configured account or owned unit.")
        proof = require_running_managed_process(process, resource_id=configuration.profile.resource_id)
        return generation, proof

    def plan_readiness(self, *, operator_key, state_directory, connection_id):
        """Preview a self-test only for the configured generated profile, an explicitly
        installed matching connection and its issued CLI credential. Read private
        inputs without opening an owner or granting permissions.
        """
        from _bootstrap.connection_reference import ConnectionReference
        from _bootstrap.connection_installation import load_installed_profile
        from brain_connection import EntrySurface, read_credential
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        reference = ConnectionReference(connection_id)
        profile = load_installed_profile(reference)
        if profile != configuration.profile:
            raise RemoteSetupError("Explicit installed connection does not match this configured host profile.")
        credential = read_credential(reference.credential_path(EntrySurface.CLI),
            resource_id=profile.resource_id, surface=EntrySurface.CLI)
        private_files.validate_existing_dir(reference.recovery_directory)
        unit = self.plan_unit(operator_key=operator_key, state_directory=state_directory, action="start")
        generation, proof = self._running_generation(configuration, state_directory, unit)
        return RemoteReadinessPlan(Path(state_directory), actor.revision, actor.operator_id, revision,
            reference.connection_id, profile.resource_id, profile.fingerprint, credential.credential_id,
            unit.revision, generation, proof)

    def check_readiness(self, plan, *, operator_key):
        """Re-read the configured host, current administrator and explicit connection
        binding; refuse a readiness preview after any relevant state changes.
        """
        if not isinstance(plan, RemoteReadinessPlan):
            raise RemoteSetupError("Use the native readiness preview.")
        current = self.plan_readiness(operator_key=operator_key,
            state_directory=plan.state_directory, connection_id=plan.connection_id)
        if current != plan:
            raise RemoteSetupError("Host, administrator or explicit connection changed after readiness preview.")
        return current

    def apply_readiness(self, plan, *, operator_key, expected_revision):
        """Complete setup only after actual scoped TLS/read/denial/closure proof.

        No vault/admin lock is held across HTTP or native owner work. Existing
        authoritative guards are checked before and after the actual self-test.
        """
        import asyncio
        from _bootstrap.connection_reference import ConnectionReference
        from _command_interface.remote_readiness import installed_connection_startup
        from brain_connection import EntrySurface
        from .remote_readiness import verify_readiness, ReadinessFailure
        if not isinstance(plan, RemoteReadinessPlan) or expected_revision != plan.revision:
            raise RemoteSetupError("Apply requires the exact current native readiness preview.")
        reference = ConnectionReference(plan.connection_id)
        completed, check_started = [], False
        try:
            with installed_connection_startup(reference, EntrySurface.CLI,
                    expected_fingerprint=plan.profile_fingerprint) as startup:
                with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                    self.check_readiness(plan, operator_key=operator_key)
                try:
                    check_started = True
                    observed = asyncio.run(verify_readiness(startup.profile, startup.credential, startup.records,
                        verify_no_grant_denial=True, on_open=startup.opened, effects=completed))
                except ReadinessFailure as error:
                    return RemoteReadinessResult("incomplete", plan.resource_id, plan.profile_fingerprint,
                        plan.connection_id, False, EntrySurface.CLI.value, False, False,
                        error.close_state, error.code, error.unknown, tuple(completed))
                except (OSError, ValueError):
                    raise RemoteSetupIncomplete(state_directory=plan.state_directory, phase="readiness",
                        completed=completed) from None
                with vault_mutation_lock(self._root), administration_lock(plan.state_directory):
                    try:
                        self.check_readiness(plan, operator_key=operator_key)
                    except (PermissionError, ValueError):
                        raise RemoteSetupIncomplete(state_directory=plan.state_directory,
                            phase="readiness-context-changed", completed=completed) from None
                return RemoteReadinessResult("remote-ready", plan.resource_id, plan.profile_fingerprint,
                    plan.connection_id, observed.tls_resource_verified, observed.authenticated_surface,
                    observed.read_verified, observed.no_grant_denial_verified, observed.close_state,
                    None, False, tuple(completed))
        except RemoteSetupIncomplete:
            raise
        except Exception:
            if not check_started:
                raise
            raise RemoteSetupIncomplete(state_directory=plan.state_directory,
                phase="readiness-cleanup", completed=completed) from None

    def plan_unit(self, *, operator_key, state_directory, action) -> UnitInstallationPlan:
        """Fresh unprivileged registered-admin preflight for the narrow root unit owner.

        A privileged component must re-run this as the recorded service account,
        compare its exact preview revision and independently reconstruct/validate
        the non-root unit. This metadata is not itself a root capability.
        """
        _linux()
        if action not in {"install", "enable", "start", "stop", "remove"}:
            raise RemoteSetupError("Choose the exact managed-unit action.")
        actor = self.require_local_administrator(operator_key=operator_key)
        configuration, _files, revision = self._configuration(state_directory)
        installed = _read_record(Path(state_directory) / "installation.json")
        expected = {"schema", "resource_id", "vault_root", "root_identity", "account", "account_revision",
                    "executable", "unit", "unit_revision"}
        if (set(installed) != expected or installed["schema"] != "brain.remote-installation/1"
                or installed["resource_id"] != configuration.profile.resource_id
                or installed["vault_root"] != str(self._root) or installed["root_identity"] != list(self._root_identity)
                or installed["unit"] != unit_name(configuration.profile.resource_id)):
            raise RemoteSetupError("Installation metadata does not match this configured Brain/account.")
        account = inspect_service_account(installed["account"], vault_root=self._root,
                                          executable=Path(installed["executable"]))
        unit = render_service_unit(account, resource_id=configuration.profile.resource_id,
            state_directory=Path(state_directory), vault_root=self._root)
        if content_digest(unit.encode("utf-8")) != installed["unit_revision"]:
            raise RemoteSetupError("Owned unit goal changed; obtain a controlled setup update before privileged apply.")
        if action in {"install", "enable", "start"}:
            # Prove a usable immutable selected pair, never install a unit whose
            # first network startup would need plaintext or unknown trust.
            load_generated_generation(configuration.authority_directory, configuration.certificate_generation,
                vault_root=self._root, expected_profile=configuration.profile, confirmed_names=configuration.confirmed_names)
        return UnitInstallationPlan(action, Path(state_directory), self._root, self._root_identity,
            configuration.profile.resource_id, actor.revision, actor.operator_id, revision,
            account.name, account.revision, account.uid, account.gid, account.group, account.home,
            account.executable, installed["unit"], unit, content_digest(canonical_json(installed)))
