"""Same-user Unix IPC bootstrap for one proxy-owned MCP attachment."""

from array import array
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
from time import monotonic

from _bootstrap.owner_attachment import OwnerAttachment, PROCESS_CONTEXT_ENV, ProcessIdentity, capture_process_identity
from _bootstrap.private_files import validate_existing_dir


SOCKET_ENV = "BRAIN_MCP_LOCAL_SOCKET"
OFFER = b"\x01"
CUSTODY = b"\x02"
READY = b"\x03"
ADMITTED = b"\x04"
BOOTSTRAP_TIMEOUT = 5.0
MAX_BOOTSTRAP_BYTES = 8192


@dataclass(frozen=True)
class AttachmentRequest:
    identity: ProcessIdentity
    initialise_owner: bool
    proxy_protocol: int
    workspace: Path | None
    operator_key: str | None = field(repr=False)

    def encode(self) -> bytes:
        body = json.dumps({
            "attribution": self.identity.launch_value(initialise_owner=self.initialise_owner),
            "proxy_protocol": self.proxy_protocol,
            "workspace": str(self.workspace) if self.workspace is not None else None,
            "operator_key": self.operator_key,
        }).encode("utf-8")
        if len(body) > MAX_BOOTSTRAP_BYTES:
            raise ValueError("local MCP attachment exceeds its bootstrap bound")
        return struct.pack("!I", len(body)) + body

    @classmethod
    def decode(cls, body: bytes):
        try:
            value = json.loads(body)
            if not isinstance(value, dict) or set(value) != {"attribution", "proxy_protocol", "workspace", "operator_key"}:
                raise ValueError
            identity, initialise = capture_process_identity({PROCESS_CONTEXT_ENV: value["attribution"]})
            protocol, workspace, key = value["proxy_protocol"], value["workspace"], value["operator_key"]
            if identity is None or identity.kind != "mcp-instance" or type(protocol) is not int or protocol < 1:
                raise ValueError
            if workspace is not None and (not isinstance(workspace, str) or not Path(workspace).is_absolute()):
                raise ValueError
            if key is not None and not isinstance(key, str):
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError("invalid local MCP attachment bootstrap") from None
        return cls(identity, initialise, protocol, None if workspace is None else Path(workspace), key)


def socket_location(path: Path) -> Path:
    if sys.platform not in {"darwin", "linux"}:
        raise OSError("direct local MCP IPC requires macOS or Linux")
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise ValueError("local MCP socket must name an absolute path in a private directory")
    validate_existing_dir(path.parent)
    return path


def require_same_user(stream: socket.socket) -> None:
    if sys.platform == "linux":
        _, uid, _ = struct.unpack("iII", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    else:
        import ctypes

        user, group = ctypes.c_uint(), ctypes.c_uint()
        if ctypes.CDLL(None).getpeereid(stream.fileno(), ctypes.byref(user), ctypes.byref(group)) != 0:
            raise OSError("could not verify local MCP peer credentials")
        uid = user.value
    if uid != os.geteuid():
        raise PermissionError("local MCP peer must run as the same user")


def connect(path: Path) -> socket.socket:
    path = socket_location(path)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise PermissionError("local MCP endpoint is not a socket owned by this user")
    connecting = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connecting.settimeout(BOOTSTRAP_TIMEOUT)
        connecting.connect(str(path))
        require_same_user(connecting)
        return connecting
    except BaseException:
        connecting.close()
        raise


def offer_attachment(stream: socket.socket, owner, body: bytes) -> None:
    child, server = socket.socketpair()
    with child:
        owner.serve_connection(server)
        stream.sendmsg([OFFER], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", [child.fileno()]))])
        stream.sendall(body)
        # SCM_RIGHTS queues a descriptor. Only a validated native greeting
        # proves that the receiver actually took over the live stream.
        if stream.recv(1) != CUSTODY:
            raise ConnectionError("local MCP runtime did not confirm owner stream custody")


def _read_exact(stream: socket.socket, size: int, deadline: float) -> bytes:
    value = bytearray()
    while len(value) < size:
        _set_remaining_timeout(stream, deadline)
        chunk = stream.recv(size - len(value))
        if not chunk:
            raise ConnectionError("local MCP attachment bootstrap ended early")
        value.extend(chunk)
    return bytes(value)


def _set_remaining_timeout(stream: socket.socket, deadline: float) -> None:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("local MCP attachment bootstrap timed out")
    stream.settimeout(remaining)


def receive_attachment(stream: socket.socket, deadline: float) -> tuple[AttachmentRequest, OwnerAttachment]:
    handles = array("i")
    _set_remaining_timeout(stream, deadline)
    header, ancillary, flags, _ = stream.recvmsg(1, socket.CMSG_SPACE(8 * handles.itemsize))
    try:
        for level, kind, data in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                handles.frombytes(data[:len(data) - len(data) % handles.itemsize])
        for fd in handles:
            os.set_inheritable(fd, False)
        if (header != OFFER or len(handles) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)):
            raise ValueError("local MCP attachment must transfer exactly one owner descriptor")
        size, = struct.unpack("!I", _read_exact(stream, 4, deadline))
        if not 0 < size <= MAX_BOOTSTRAP_BYTES:
            raise ValueError("invalid local MCP attachment bootstrap size")
        request = AttachmentRequest.decode(_read_exact(stream, size, deadline))
        channel = socket.socket(fileno=handles[0])
        handles.pop()
        try:
            if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
                raise ValueError("local MCP owner descriptor must be a Unix stream")
            return request, OwnerAttachment(channel, "stream")
        except BaseException:
            channel.close()
            raise
    finally:
        for fd in handles:
            os.close(fd)
