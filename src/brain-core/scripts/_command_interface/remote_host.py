"""Generated-CA host state, exclusive generations and real worker/receiver shutdown."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import ipaddress
import json
import logging
import os
from pathlib import Path
import stat
import sys
import threading
import time
from uuid import UUID, uuid4

import uvicorn

from _application.registry import current_application_catalogue
from _bootstrap import private_files
from _bootstrap.consent_owner import validate_private_parent
from _bootstrap.file_lock import exclusive_file_lock
from _common import is_brain_vault
from brain_connection import ConnectionProfile
from brain_connection._profile import _json
from _command_interface.remote_authorisation import RemoteAuthorisationResolver
from _command_interface.remote_certificates import load_generated_generation
from _command_interface.remote_credentials import CredentialRegistry
from _command_interface.remote_http import RemoteHTTPApplication
from _command_interface.remote_http_protocol import BrainH11Protocol, MAX_HTTP_HEAD_BYTES
from _command_interface.remote_journal import RemoteOperationJournal
from _command_interface.remote_owners import RemoteOwners
from _command_interface.remote_service import RemoteService


_LOG = logging.getLogger(__name__)
_SCHEMA = "brain.remote-host/1"
_GENERATION_SCHEMA = "brain.remote-host-generation/1"
_DRAINED_SCHEMA = "brain.remote-host-drained/1"
_MAX_RECORD_BYTES = 32 * 1024


class HostStateError(ValueError):
    """Fixed host diagnosis; private state, paths and exception bodies stay local."""


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise HostStateError("Service state contains an invalid identity.")
    return value


def _root_identity(root: Path):
    if not root.is_absolute() or root.is_symlink() or root.resolve(strict=True) != root:
        raise HostStateError("The configured Brain must remain at its canonical path.")
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or not is_brain_vault(root):
        raise HostStateError("The configured Brain root is unavailable or invalid.")
    return info.st_dev, info.st_ino


def _file_signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_record(path):
    private_files.validate_existing_dir(path.parent)
    descriptor = private_files.open_private_file(path)
    try:
        before = _file_signature(os.fstat(descriptor))
        if before[4] > _MAX_RECORD_BYTES:
            raise HostStateError("Private service record exceeds its size limit.")
        data = bytearray()
        while len(data) <= _MAX_RECORD_BYTES:
            chunk = os.read(descriptor, min(4096, _MAX_RECORD_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if (before != _file_signature(os.fstat(descriptor))
                or before != _file_signature(path.stat(follow_symlinks=False))):
            raise HostStateError("Private service record changed while loading.")
    finally:
        os.close(descriptor)
    value = _json(bytes(data))
    if not isinstance(value, dict):
        raise HostStateError("Private service record must be an object.")
    return value


def _record_bytes(value):
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > _MAX_RECORD_BYTES:
        raise HostStateError("Private service record exceeds its size limit.")
    return raw


@dataclass(frozen=True, slots=True)
class HostConfiguration:
    vault_root: Path
    root_identity: tuple[int, int]
    profile: ConnectionProfile
    bind_address: str
    port: int
    authority_directory: Path
    certificate_generation: str
    confirmed_names: tuple[str, ...]

    def __post_init__(self):
        if (not isinstance(self.profile, ConnectionProfile)
                or self.profile.method != "generated-ca"):
            raise HostStateError("This managed host supports generated-CA configuration only.")
        if (not isinstance(self.root_identity, tuple) or len(self.root_identity) != 2
                or any(type(value) is not int or value < 0 for value in self.root_identity)
                or _root_identity(self.vault_root) != self.root_identity):
            raise HostStateError("Configured Brain identity changed; explicit rebind is required.")
        if (not isinstance(self.bind_address, str)
                or str(ipaddress.ip_address(self.bind_address)) != self.bind_address):
            raise HostStateError("An explicit canonical numeric listen address is required.")
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise HostStateError("An explicit unprivileged listen port is required.")
        if not isinstance(self.authority_directory, Path) or not self.authority_directory.is_absolute():
            raise HostStateError("The selected authority directory must be absolute.")
        _uuid(self.certificate_generation)
        if (not isinstance(self.confirmed_names, tuple) or not self.confirmed_names
                or any(not isinstance(name, str) or not name for name in self.confirmed_names)):
            raise HostStateError("Explicit confirmed certificate names are required.")

    @classmethod
    def capture(cls, *, vault_root, profile, bind_address, port,
                authority_directory, certificate_generation, confirmed_names):
        """Setup captures identity once; startup never recaptures a replacement root."""
        root = Path(vault_root)
        if not root.is_absolute() or root.is_symlink():
            raise HostStateError("Setup requires an explicit absolute Brain root.")
        root = root.resolve(strict=True)
        return cls(root, _root_identity(root), profile, bind_address, port,
            Path(authority_directory), certificate_generation, tuple(confirmed_names))

    def to_wire(self):
        return {"schema": _SCHEMA, "vault_root": str(self.vault_root),
            "root_identity": list(self.root_identity), "profile": json.loads(self.profile.to_json()),
            "bind_address": self.bind_address, "port": self.port,
            "authority_directory": str(self.authority_directory),
            "certificate_generation": self.certificate_generation,
            "confirmed_names": list(self.confirmed_names)}

    @classmethod
    def from_wire(cls, value):
        fields = {"schema", "vault_root", "root_identity", "profile", "bind_address", "port",
                  "authority_directory", "certificate_generation", "confirmed_names"}
        if (set(value) != fields or value["schema"] != _SCHEMA
                or not isinstance(value["root_identity"], list)
                or not isinstance(value["confirmed_names"], list)):
            raise HostStateError("Private service configuration fields are invalid.")
        return cls(Path(value["vault_root"]), tuple(value["root_identity"]),
            ConnectionProfile.from_json(json.dumps(value["profile"])), value["bind_address"], value["port"],
            Path(value["authority_directory"]), value["certificate_generation"], tuple(value["confirmed_names"]))


def initialize_host_state(directory: Path, configuration: HostConfiguration):
    """Create a fresh explicit service state; publish configuration only after its owners.

    This does not adopt/repair an existing directory or issue a credential. On
    partial failure, caller-owned setup must report the actual partial result.
    """
    if not isinstance(configuration, HostConfiguration):
        raise HostStateError("Setup requires a validated fixed service configuration.")
    directory = Path(directory)
    if not directory.is_absolute():
        raise HostStateError("Service state must be an explicit absolute path.")
    directory = Path(os.path.abspath(directory))
    validate_private_parent(configuration.vault_root, directory.parent)
    private_files.create_dir(directory)
    validate_private_parent(configuration.vault_root, directory)
    for name in ("credentials", "journal", "generations", "quarantine"):
        private_files.create_dir(directory / name)
    private_files.create_secret(directory / "service.lock", b"")
    private_files.create_secret(directory / "administration.lock", b"")
    private_files.create_secret(directory / "config.json", _record_bytes(configuration.to_wire()))


def read_host_configuration(directory: Path) -> HostConfiguration:
    """Read the exact private configured Brain; never discover or rebind a target."""
    directory = Path(directory)
    if not directory.is_absolute():
        raise HostStateError("Service state must be an explicit absolute path.")
    private_files.validate_existing_dir(directory)
    configuration = HostConfiguration.from_wire(_read_record(directory / "config.json"))
    validate_private_parent(configuration.vault_root, directory)
    return configuration


@contextmanager
def administration_lock(directory: Path):
    """Serialize local administrators without taking the long-lived serving lock."""
    directory = Path(directory)
    if not directory.is_absolute():
        raise HostStateError("Service state must be an explicit absolute path.")
    private_files.validate_existing_dir(directory)
    path = directory / "administration.lock"
    descriptor = private_files.open_private_file(path)
    os.close(descriptor)
    with exclusive_file_lock(path, timeout=1, follow_symlinks=False,
                             create_parent=False, single_link=True):
        yield


def _generation_record(configuration, generation):
    return {"schema": _GENERATION_SCHEMA, "resource_id": configuration.profile.resource_id,
        "vault_root": str(configuration.vault_root), "root_identity": list(configuration.root_identity),
        "generation": generation}


def _drained_record(record):
    return {**record, "schema": _DRAINED_SCHEMA}


def _inspect_drained_generation(configuration, directory):
    generation = _uuid(directory.name)
    validate_private_parent(configuration.vault_root, directory)
    record = _generation_record(configuration, generation)
    if (_read_record(directory / "generation.json") != record
            or _read_record(directory / "drained.json") != _drained_record(record)):
        raise HostStateError("An obsolete generation has no matching completed drain proof.")
    with os.scandir(directory) as entries:
        names = set()
        for entry in entries:
            if entry.name not in {"generation.json", "drained.json", "managed-process.json"}:
                raise HostStateError("An obsolete generation retains unknown or unclosed owner state.")
            names.add(entry.name)
    expected_names = {"generation.json", "drained.json"}
    if "managed-process.json" in names:
        from .remote_managed import validate_managed_process_record
        managed = _read_record(directory / "managed-process.json")
        if set(managed) != set(record) | {"process"} or {
                key: value for key, value in managed.items() if key != "process"} != {
                **record, "schema": "brain.remote-host-managed-generation/1"}:
            raise HostStateError("Managed generation binding changed before cleanup.")
        validate_managed_process_record(managed["process"], resource_id=configuration.profile.resource_id)
        expected_names.add("managed-process.json")
    if names != expected_names:
        raise HostStateError("An obsolete generation retains unknown or unclosed owner state.")
    return names


def _remove_drained_generation(configuration, directory):
    names = _inspect_drained_generation(configuration, directory)
    # Delete only the exact inventory whose completed drain proof was checked.
    # Partial failures preserve evidence and never authorize unknown cleanup.
    for name in sorted(names):
        (directory / name).unlink()
    directory.rmdir()


def _clear_proven_generations(configuration, directory):
    private_files.validate_existing_dir(directory)
    names = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(names) >= 32:
                raise HostStateError("Obsolete generation inventory exceeds its bounded repair limit.")
            names.append(entry.name)
    for name in sorted(names):
        # A held process lock proves no cooperating host is active, but NOT that
        # crashed native owners or pins drained. A marker alone never grants it.
        _remove_drained_generation(configuration, directory / _uuid(name))


class RemoteHost:
    """Hold one service lock through real workers, receivers and native owner cleanup."""

    def __init__(self):
        self._finish_lock = threading.Lock()
        self._closed = False

    @classmethod
    def open(cls, directory: Path, *, managed_unit: str | None = None):
        if sys.version_info < (3, 12, 1):
            raise HostStateError("Managed hosting requires Python 3.12.1 or newer for complete network drain.")
        directory = Path(directory)
        if not directory.is_absolute():
            raise HostStateError("Service state must be an explicit absolute path.")
        directory = Path(os.path.abspath(directory))
        private_files.validate_existing_dir(directory)
        descriptor = private_files.open_private_file(directory / "service.lock")
        os.close(descriptor)  # Prove privacy before generic locking may chmod it.
        stack = ExitStack()
        generation_directory = None
        service = None
        journal = None
        try:
            stack.enter_context(exclusive_file_lock(directory / "service.lock", timeout=0,
                follow_symlinks=False, create_parent=False, single_link=True))
            configuration = read_host_configuration(directory)
            validate_private_parent(configuration.vault_root, directory)
            for name in ("credentials", "journal", "generations"):
                private_files.validate_existing_dir(directory / name)
            material = load_generated_generation(configuration.authority_directory,
                configuration.certificate_generation, vault_root=configuration.vault_root,
                expected_profile=configuration.profile, confirmed_names=configuration.confirmed_names)
            _clear_proven_generations(configuration, directory / "generations")
            generation = str(uuid4())
            generation_directory = directory / "generations" / generation
            private_files.create_dir(generation_directory)
            record = _generation_record(configuration, generation)
            private_files.create_secret(generation_directory / "generation.json", _record_bytes(record))
            if managed_unit is not None:
                from .remote_managed import capture_managed_process, unit_name
                if managed_unit != unit_name(configuration.profile.resource_id):
                    raise HostStateError("Managed unit does not name this fixed Brain resource.")
                process = capture_managed_process(resource_id=configuration.profile.resource_id)
                private_files.create_secret(generation_directory / "managed-process.json", _record_bytes({
                    **record, "schema": "brain.remote-host-managed-generation/1", "process": process}))
            credentials = CredentialRegistry(directory / "credentials")
            resolver = RemoteAuthorisationResolver(vault_root=configuration.vault_root,
                resource_id=configuration.profile.resource_id, service_generation=generation,
                catalogue=current_application_catalogue(), credentials=credentials)
            owners = RemoteOwners(resolver=resolver, private_parent=generation_directory)
            journal = RemoteOperationJournal(directory / "journal", configuration.profile.resource_id, generation)
            service = RemoteService(resolver=resolver, owners=owners, journal=journal)
            host = cls()
            host.directory, host.configuration, host.material = directory, configuration, material
            host.generation, host._generation_directory, host._generation_record = generation, generation_directory, record
            host.credentials, host.owners, host.journal, host.service = credentials, owners, journal, service
            host.application = RemoteHTTPApplication(service, profile=configuration.profile)
            host._lock_owner = stack.pop_all()
            return host
        except BaseException:
            # Nothing is published to a listener before open returns. No caller
            # can have submitted a worker or created a native consent owner here.
            if service is not None:
                service.stop()
                if not service.wait_drained(0):
                    raise RuntimeError("Unpublished host unexpectedly owns active requests.")
                service.shutdown_executors()
            if journal is not None:
                journal.close()
            # Failed preparation is not silently presented as a running service.
            # Retain any generation evidence for explicit repair, rather than
            # guessing which partial files are safe to remove on this error path.
            stack.close()
            raise

    def stop_admission(self):
        self.service.stop()

    def finish(self, timeout: float = 1.0) -> bool:
        """Off-loop bounded wait; False keeps this generation and process lock owned.

        One native cleanup attempt can additionally take its existing lock wait.
        A slow or blocked real worker is never killed. Repeated calls continue
        the same drain; they do not start a replacement service generation.
        """
        if type(timeout) not in (int, float) or not 0 <= timeout <= 60:
            raise ValueError("Host drain wait must be between zero and 60 seconds.")
        with self._finish_lock:
            if self._closed:
                return True
            self.stop_admission()
            if not self.service.wait_drained(timeout):
                return False
            attempted = self.owners.drain_idle(limit=1)
            if not self.owners.wait_drained(0 if attempted else timeout):
                return False
            self.service.shutdown_executors()
            self.journal.close()
            marker = self._generation_directory / "drained.json"
            expected = _drained_record(self._generation_record)
            try:
                private_files.create_secret(marker, _record_bytes(expected))
            except private_files.PrivateFileError as error:
                if error.errno != errno.EEXIST or _read_record(marker) != expected:
                    raise
            _remove_drained_generation(self.configuration, self._generation_directory)
            self._lock_owner.close()
            self._closed = True
            return True

    def server_configuration(self):
        """Select audited pinned SDK seams; no socket or listener is opened here."""
        import ssl
        host = self
        class HostedProtocol(BrainH11Protocol):
            def connection_made(self, transport):
                super().connection_made(transport)
                if host.service.is_stopping:
                    self.shutdown()
        def tls_context(_config, default):
            context = default()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            return context
        return uvicorn.Config(self.application, host=self.configuration.bind_address,
            port=self.configuration.port, http=HostedProtocol, http2=False,
            ws="none", interface="asgi3", lifespan="off", loop="asyncio",
            workers=1, reload=False, proxy_headers=False, forwarded_allow_ips="",
            limit_concurrency=64, backlog=128, timeout_keep_alive=5,
            timeout_graceful_shutdown=10, h11_max_incomplete_event_size=MAX_HTTP_HEAD_BYTES,
            ssl_certfile=str(self.material.certificate_path),
            ssl_keyfile=str(self.material.private_key_path), ssl_context_factory=tls_context,
            log_config=None, log_level=None, access_log=False)


async def _drain_until_finished(host):
    next_report = time.monotonic() + 30
    while True:
        # Exactly one shutdown step is outstanding, outside the event loop. Even
        # repeated cancellation cannot drop ownership of that step or the host.
        step = asyncio.create_task(asyncio.to_thread(host.finish, 1.0))
        while True:
            try:
                finished = await asyncio.shield(step)
                break
            except asyncio.CancelledError:
                _LOG.warning("Remote shutdown is still owning real work and private state.")
        if finished:
            return
        if time.monotonic() >= next_report:
            _LOG.warning("Remote shutdown remains pending; no replacement generation was started.")
            next_report = time.monotonic() + 30


class _OwnedServer(uvicorn.Server):
    def __init__(self, host):
        self._host = host
        self._network_closed = False
        super().__init__(host.server_configuration())
        self.servers = []

    async def shutdown(self, sockets=None):
        self._host.stop_admission()
        if not self._network_closed:
            # Config/TLS loading can fail before native _serve creates lifespan.
            # In that audited startup branch no listener has been created yet.
            if hasattr(self, "lifespan"):
                await super().shutdown(sockets=sockets)
            # Pinned Uvicorn cancels timed-out tasks without joining them; its
            # force_exit branch can also skip waiting. These are native ASGI
            # receivers, not service workers. Finish their detach/finally paths
            # before certifying generation cleanup, including pre-admission ones.
            receivers = tuple(self.server_state.tasks)
            for receiver in receivers:
                receiver.cancel()
            if receivers:
                await asyncio.gather(*receivers, return_exceptions=True)
            for server in self.servers:
                server.close()
            for server in self.servers:
                await server.wait_closed()
            self._network_closed = True
        await _drain_until_finished(self._host)


async def serve_host(host: RemoteHost):
    """Own native serving plus shutdown; cancellation is not permission to lose workers."""
    server = _OwnedServer(host)
    try:
        await server.serve()
    finally:
        # Native serve can leave startup/shutdown through an exception or caller
        # cancellation. Its host ownership must still finish before unwinding.
        cleanup = asyncio.create_task(server.shutdown())
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                _LOG.warning("Remote shutdown cannot abandon accepted work or private state.")
