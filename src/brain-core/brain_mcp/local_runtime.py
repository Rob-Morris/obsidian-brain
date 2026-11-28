"""Explicitly supervised, opt-in local MCP runtime for one installed Brain."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, suppress
from functools import partial
import logging
import os
from pathlib import Path
import signal
import socket
import sys
from threading import Event, Lock
from time import monotonic

import anyio
from mcp.server.stdio import stdio_server

_CORE = Path(__file__).resolve().parents[1]
_SCRIPTS = str(_CORE / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from _application.registry import current_application_catalogue  # noqa: E402
from _bootstrap.file_lock import exclusive_file_lock  # noqa: E402
from _bootstrap.owned_paths import owned_file  # noqa: E402
from _command_interface.derived_snapshots import FileDerivedSnapshotStore  # noqa: E402
from _command_interface.direct import DirectContextComposer  # noqa: E402
from ._interface_protocol import PROXY_PROTOCOL_ENV  # noqa: E402
from ._local_ipc import (  # noqa: E402
    ADMITTED, BOOTSTRAP_TIMEOUT, CUSTODY, READY, receive_attachment, require_same_user, socket_location,
)
from ._local_projection import build_local_projection, compose_mcp_context  # noqa: E402
from ._session_mirror import SessionMirrorWorker  # noqa: E402


MAX_ATTACHMENTS = 32
_LOG = logging.getLogger("brain.local-runtime")


async def _serve_mcp(stream, server):
    with stream.makefile("r", encoding="utf-8") as reader, stream.makefile("w", encoding="utf-8") as writer:
        async with stdio_server(anyio.wrap_file(reader), anyio.wrap_file(writer)) as (incoming, outgoing):
            low_level = server._lowlevel_server
            await low_level.run(incoming, outgoing, low_level.create_initialization_options())


class LocalRuntime:
    """Share derived state and SDK dependencies across independently owned sessions."""

    def __init__(self, root: Path):
        if not root.is_absolute() or root.is_symlink():
            raise ValueError("local MCP runtime requires an absolute installed Brain root")
        self._root = root.resolve(strict=True)
        if self._root / ".brain-core" != _CORE:
            raise ValueError("load the local MCP runtime from the selected Brain's installed Core")
        self._root_identity = self._identity(self._root)
        self._version = (_CORE / "VERSION").read_text(encoding="utf-8").strip()
        self._require_current()
        self._catalogue = current_application_catalogue()
        self._snapshots = FileDerivedSnapshotStore(self._root)
        self._contexts = set()
        self._context_lock = Lock()

    @staticmethod
    def _identity(path):
        info = path.lstat()
        return info.st_dev, info.st_ino

    def _require_current(self):
        marker = self._root / ".brain-core" / "VERSION"
        if (self._identity(self._root) != self._root_identity or marker.is_symlink()
                or marker.read_text(encoding="utf-8").strip() != self._version):
            raise RuntimeError("local MCP runtime Brain or Core changed; restart the runtime")

    @contextmanager
    def _claim_context(self, context_id):
        with self._context_lock:
            if context_id in self._contexts:
                raise ConnectionError("previous local MCP attachment is still active")
            self._contexts.add(context_id)
        try:
            yield
        finally:
            with self._context_lock:
                self._contexts.remove(context_id)

    def _serve_attachment(self, stream, mirror):
        deadline = monotonic() + BOOTSTRAP_TIMEOUT
        require_same_user(stream)
        self._require_current()
        stream.settimeout(BOOTSTRAP_TIMEOUT)
        stream.sendall(ADMITTED)
        request, attachment = receive_attachment(stream, deadline)
        with closing(attachment), ExitStack() as session:
            store = attachment.connect(self._root, greeting_deadline=deadline)
            composer = session.enter_context(closing(DirectContextComposer(
                vault_root=self._root, catalogue=self._catalogue, operator_key=request.operator_key,
                workspace_dir=request.workspace, derived_snapshots=self._snapshots, session_mirror=mirror,
                owner_attachment=attachment, transport_identity=request.identity,
                owner_initialisation_allowed=request.initialise_owner,
            )))
            # Closing a socket cannot cancel an accepted mutation. Keep the
            # original session's admission until SDK work has quiesced.
            session.enter_context(self._claim_context(request.identity.context_id))
            stream.sendall(CUSTODY)
            with store.bounded_requests(monotonic() + BOOTSTRAP_TIMEOUT):
                identity = composer.identity()
            server = build_local_projection(
                self._catalogue, partial(compose_mcp_context, composer), self._require_current,
                allowed_tools=identity.allowed_tools, environ={PROXY_PROTOCOL_ENV: str(request.proxy_protocol)},
            )
            stream.sendall(READY)
            stream.settimeout(None)
            anyio.run(_serve_mcp, stream, server)

    def serve(self, path: Path, stop: Event) -> None:
        path = socket_location(path)
        lock = owned_file(self._root, ".brain/local/local-mcp-runtime.lock", single_link=True, missing_ok=True)
        with exclusive_file_lock(lock, timeout=0, follow_symlinks=False, create_parent=False,
                                 single_link=True, expected_uid=os.geteuid()):
            self._listen(path, stop)

    def _listen(self, path: Path, stop: Event) -> None:
        active = set()
        admission = Lock()

        def run(stream):
            try:
                with stream:
                    self._serve_attachment(stream, mirror)
            except Exception as error:
                _LOG.debug("local MCP attachment ended (%s)", type(error).__name__)
            finally:
                with admission:
                    active.remove(stream)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ExitStack() as cleanup:
            listener.bind(str(path))
            bound_identity = self._identity(path)

            @cleanup.callback
            def remove_socket():
                with suppress(FileNotFoundError):
                    if self._identity(path) == bound_identity:
                        path.unlink()

            listener.listen(MAX_ATTACHMENTS)
            listener.settimeout(.25)
            mirror = SessionMirrorWorker(self._root)

            @cleanup.callback
            def finish_mirror():
                if not mirror.close():
                    _LOG.warning("local MCP runtime did not finish its final session mirror")

            with ThreadPoolExecutor(max_workers=MAX_ATTACHMENTS) as workers:
                try:
                    while not stop.is_set():
                        try:
                            stream, _ = listener.accept()
                        except TimeoutError:
                            continue
                        with admission:
                            if len(active) == MAX_ATTACHMENTS or stop.is_set():
                                stream.close()
                                continue
                            active.add(stream)
                        try:
                            workers.submit(run, stream)
                        except BaseException:
                            with admission:
                                active.remove(stream)
                            stream.close()
                            raise
                finally:
                    listener.close()
                    with admission:
                        for stream in active:
                            with suppress(OSError):
                                stream.shutdown(socket.SHUT_RDWR)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    args = parser.parse_args()
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    os.environ.pop("BRAIN_OPERATOR_KEY", None)
    LocalRuntime(args.vault).serve(args.socket, stop)


if __name__ == "__main__":
    main()
