"""The proxy's socket-backed server connection. No application imports."""

from contextlib import suppress
import json
from pathlib import Path
import socket
from threading import Lock
import time

from ._local_ipc import ADMITTED, AttachmentRequest, READY, connect, offer_attachment
from ._proxy_handoff import HANDOFF_TIMEOUT, RawLineReader


class LocalConnection:
    """Retire one attachment on failure without signalling the shared runtime."""

    pid = None

    def __init__(self, path: Path, proxy_protocol: int, workspace: str | None, operator_key: str | None,
                 *, ready_timeout: float):
        self.path = path
        self._proxy_protocol = proxy_protocol
        self._workspace = Path(workspace) if workspace else None
        self._operator_key = operator_key
        self._ready_timeout = ready_timeout
        self._stream = None
        self._reader = None
        self._state_lock = Lock()
        self._read_lock = Lock()
        self._send_lock = Lock()
        self._closed = False
        self.owner_offered = False
        self.subscription_id = None

    def start(self, *, owner, owner_unavailable_code, transport_identity, owner_initialisation_allowed):
        if owner is None or owner_unavailable_code is not None:
            raise ConnectionError("direct local MCP requires a private proxy owner")
        body = AttachmentRequest(transport_identity, owner_initialisation_allowed, self._proxy_protocol,
                                 self._workspace, self._operator_key).encode()
        stream = connect(self.path)
        with self._state_lock:
            if self._closed:
                stream.close()
                raise ConnectionError("local MCP attachment was cancelled")
            self._stream = stream
        try:
            if stream.recv(1) != ADMITTED:
                raise ConnectionError("local MCP runtime did not admit the attachment")
            self.owner_offered = True
            offer_attachment(stream, owner, body)
            stream.settimeout(self._ready_timeout)
            if stream.recv(1) != READY:
                raise ConnectionError("local MCP runtime did not authenticate and become ready")
            self._reader = RawLineReader(stream.fileno())
        except BaseException:
            self.kill()
            raise

    def send(self, obj):
        self.send_control(obj)

    def send_control(self, obj, *, timeout=HANDOFF_TIMEOUT):
        frame = (json.dumps(obj) + "\n").encode("utf-8")
        deadline = time.monotonic() + timeout
        if not self._send_lock.acquire(timeout=timeout):
            self.kill()
            raise TimeoutError("local MCP socket write lock timed out")
        try:
            if self._closed or self._stream is None:
                raise BrokenPipeError("local MCP socket is closed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("local MCP socket write timed out")
            self._stream.settimeout(remaining)
            self._stream.sendall(frame)
        except OSError:
            self.kill()
            raise
        finally:
            self._send_lock.release()

    def read_reply(self, timeout):
        with self._read_lock:
            if self._closed or self._reader is None:
                return None
            frame = self._reader.readline_timed(timeout)
            return frame if frame.endswith(b"\n") else None

    def poll(self):
        return 1 if self._closed else None

    def wait(self):
        self.kill()
        return 1

    def reap(self, timeout):
        self.kill()

    def kill(self):
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        if stream is not None:
            with suppress(OSError):
                stream.shutdown(socket.SHUT_RDWR)
            # RawLineReader uses the descriptor directly. Keep its number
            # reserved until the shutdown has woken its current read.
            with self._read_lock:
                stream.close()
