"""Observe the real stdlib proxy over the direct Unix attachment path."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from brain_mcp._local_ipc import ADMITTED, SOCKET_ENV, AttachmentRequest, connect, offer_attachment
from brain_mcp._local_proxy import LocalConnection
from brain_mcp._interface_protocol import PROXY_PROTOCOL
from _bootstrap.consent_owner import PROTOCOL, ConsentOwner, _send_frame
from _bootstrap.owner_attachment import ProcessIdentity
from _bootstrap.readiness import read_runtime_status
from _common import hash_key
from _common._yaml import dump_mapping_text
from mcp_server.test_production_proxy_protocols import MODERN_META, SERVER
from proxy_test_support import _finish_proxy_with_diagnostics, _read_until_id


pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="local Unix IPC")
RESOLVE = {"content": "local transport fixture", "type_key": "ideas", "title": "Local transport fixture"}


@contextmanager
def _runtime(clone, path):
    vault = clone.vault_root
    # Prepare once before launching any proxies or the selected runtime.
    prepared = subprocess.run([sys.executable, str(SERVER.with_name("managed_proxy_runtime.py")), str(vault)],
                              env={**os.environ, **clone.environment}, check=True, capture_output=True,
                              text=True, timeout=20)
    env = {
        **os.environ, **clone.environment, "PYTHONPATH": str(vault / ".brain-core"),
        "HOME": str(vault.parent / "proxy-home"), "USERPROFILE": str(vault.parent / "proxy-home"),
    }
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([prepared.stdout.strip(), "-m", "brain_mcp.local_runtime",
                                    "--vault", str(vault), "--socket", str(path)],
                                   cwd=vault, env=env, stdin=subprocess.DEVNULL, stderr=stderr)
        try:
            until = time.monotonic() + 15
            while not path.is_socket() and process.poll() is None and time.monotonic() < until:
                time.sleep(.02)
            if not path.is_socket():
                stderr.seek(0)
                pytest.fail(f"local runtime did not bind: {stderr.read().decode(errors='replace')}")
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise


@contextmanager
def _proxy(clone, *, path=None, modern=False, read_timeout=None, workspace=None, operator_key=None):
    vault = clone.vault_root
    env = {**os.environ, **clone.environment, "BRAIN_CAPTURE_VAULT": str(vault), "BRAIN_PROXY_BACKOFF": "0,1,2,4"}
    env.pop(SOCKET_ENV, None)
    env.pop("BRAIN_WORKSPACE_DIR", None)
    env.pop("BRAIN_OPERATOR_KEY", None)
    if path is not None:
        env[SOCKET_ENV] = str(path)
    if read_timeout is not None:
        env["BRAIN_PROXY_READ_TIMEOUT"] = str(read_timeout)
    if workspace is not None:
        env["BRAIN_WORKSPACE_DIR"] = str(workspace)
    if operator_key is not None:
        env["BRAIN_OPERATOR_KEY"] = operator_key
    frames = []
    sequence = 0
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([sys.executable, str(SERVER)], cwd=vault, env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)

        def send(method, params, *, expect_reply=True):
            nonlocal sequence
            sequence += 1
            envelope = {"jsonrpc": "2.0", "method": method, "params": params}
            if modern:
                envelope["params"] = {**params, "_meta": MODERN_META}
            if expect_reply:
                envelope["id"] = sequence
            process.stdin.write((json.dumps(envelope) + "\n").encode())
            process.stdin.flush()
            if expect_reply:
                replies = _read_until_id(process, sequence, timeout=30)
                frames.extend(replies)
                return next(frame for frame in replies if frame.get("id") == sequence)

        try:
            yield send
        finally:
            process.stdin.close()
            process.stdin = None
            try:
                process.wait(timeout=8)
            finally:
                _finish_proxy_with_diagnostics(process, frames, stderr, phase="local IPC session")


def _initialise(send, modern):
    reply = send("server/discover" if modern else "initialize", {} if modern else {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "local-ipc", "version": "1"},
    })
    assert "result" in reply, reply
    if not modern:
        send("notifications/initialized", {}, expect_reply=False)


def _call(send, name, arguments):
    response = send("tools/call", {"name": name, "arguments": arguments})
    assert "result" in response, response
    return response["result"]["structuredContent"]


@pytest.mark.parametrize("modern", [False, True])
def test_direct_proxy_matches_incumbent_and_detaches_independently(command_vault_clone, modern):
    clone = command_vault_clone
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _proxy(clone, modern=modern) as incumbent:
            _initialise(incumbent, modern)
            tools = incumbent("tools/list", {})["result"]["tools"]
            expected = _call(incumbent, "content_resolve", RESOLVE)["result"]
        with _runtime(clone, path) as runtime, _proxy(clone, path=path, modern=modern) as first:
            _initialise(first, modern)
            assert first("tools/list", {})["result"]["tools"] == tools
            assert _call(first, "brain_proxy_status", {})["result"]["server"]["transport"] == "local_ipc"
            with _proxy(clone, path=path, modern=modern) as second:
                _initialise(second, modern)
                assert _call(second, "content_resolve", RESOLVE)["result"] == expected
            assert runtime.poll() is None
            assert _call(first, "content_resolve", RESOLVE)["result"] == expected
        assert runtime.returncode == 0
        assert not path.exists()


def _inject(clone, module, anchor, lines):
    path = clone.vault_root / ".brain-core" / "brain_mcp" / module
    source = path.read_text()
    assert source.count(anchor) == 1
    path.write_text(source.replace(anchor, anchor + lines))


@contextmanager
def _attachment(path, owner, *, initialise, operator_key=None):
    connection = LocalConnection(path, PROXY_PROTOCOL, None, operator_key, ready_timeout=10)
    try:
        connection.start(owner=owner, owner_unavailable_code=None,
                         transport_identity=ProcessIdentity("mcp-instance", owner.identity.context_id),
                         owner_initialisation_allowed=initialise)
        yield connection
    finally:
        connection.kill()


def test_local_runtime_keeps_operator_and_workspace_per_proxy(command_vault_clone):
    clone = command_vault_clone
    vault = clone.vault_root
    first_key, second_key = "ipc-operator-a", "ipc-operator-b"
    (vault / ".brain/config.yaml").write_text(dump_mapping_text({"vault": {
        "profiles": {"ipc-limited": {"allow": ["session.start", "access.status"]}},
        "operators": [
            {"id": "ipc-a", "profile": "operator", "auth": {"type": "key", "hash": hash_key(first_key)}},
            {"id": "ipc-b", "profile": "ipc-limited", "auth": {"type": "key", "hash": hash_key(second_key)}},
        ],
    }}))
    a_dir, b_dir = vault.parent / "workspace-a", vault.parent / "workspace-b"
    a_dir.mkdir()
    b_dir.mkdir()
    mirror = vault / ".brain/local/session.md"
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _runtime(clone, path), _proxy(clone, path=path, workspace=a_dir, operator_key=first_key) as a, \
                _proxy(clone, path=path, workspace=b_dir, operator_key=second_key) as b, ExitStack() as cleanup:
            _initialise(a, False)
            _initialise(b, False)
            assert _call(a, "access_status", {})["result"]["identity"]["principal"] == "operator:ipc-a"
            assert _call(b, "access_status", {})["result"]["identity"]["principal"] == "operator:ipc-b"
            assert any(tool["name"] == "artefact_create" for tool in a("tools/list", {})["result"]["tools"])
            assert all(tool["name"] != "artefact_create" for tool in b("tools/list", {})["result"]["tools"])
            blocked = b("tools/call", {"name": "artefact_create", "arguments": {"type": "thought", "title": "Refused IPC write"}})
            assert "error" in blocked or blocked["result"]["isError"]
            assert not list(vault.rglob("*Refused IPC write.md"))
            first_session = _call(a, "session_start", {})
            if first_session["status"] == "error":
                assert first_session["error"]["details"]["runtime_status"]["state"] == "warming", first_session
                _wait_for(lambda: read_runtime_status(vault)["state"] in {"ready", "failed"}, "runtime warm-up verdict")
                assert read_runtime_status(vault)["state"] == "ready", read_runtime_status(vault)
            for send, workspace in ((a, a_dir), (b, b_dir)):
                session = _call(send, "session_start", {})
                assert session["status"] == "ok", session
                _wait_for(lambda: str(workspace) in mirror.read_text(), "caller-specific workspace mirror")

            owner = ConsentOwner(vault)
            cleanup.callback(owner.close)
            with pytest.raises(ConnectionError, match="did not authenticate and become ready"):
                with _attachment(path, owner, initialise=True, operator_key="ipc-wrong-key"):
                    pytest.fail("invalid operator key became ready")

            (vault / ".brain-core/VERSION").write_text("99.0.0\n")
            status = _call(a, "brain_proxy_status", {})["result"]
            assert status["next_action"] == "restart_mcp"
            assert "Restart the shared local runtime" in status["diagnostic"]


@pytest.mark.parametrize("seeded", [False, True])
def test_disconnect_between_custody_and_readiness_preserves_native_binding(command_vault_clone, seeded):
    clone = command_vault_clone
    fault = clone.vault_root / "attachment-fault"
    anchor = "                identity = composer.identity()\n" if seeded else "            stream.sendall(CUSTODY)\n"
    indent = " " * (16 if seeded else 12)
    _inject(clone, "local_runtime.py", anchor,
            f"{indent}if not Path({str(fault)!r}).exists():\n"
            f"{indent}    Path({str(fault)!r}).touch()\n"
            f"{indent}    return\n")

    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"

        with _runtime(clone, path), ExitStack() as owner_lifetime:
            owner = ConsentOwner(clone.vault_root)
            owner_lifetime.callback(owner.close)
            with pytest.raises(ConnectionError, match="did not authenticate and become ready"):
                with _attachment(path, owner, initialise=True):
                    pytest.fail("disconnection claimed readiness")
            assert fault.exists()
            if not seeded:
                with pytest.raises(ConnectionError, match="did not authenticate and become ready"):
                    with _attachment(path, owner, initialise=False):
                        pytest.fail("unseeded owner resumed")
                owner = ConsentOwner(clone.vault_root)
                owner_lifetime.callback(owner.close)
            with _attachment(path, owner, initialise=not seeded) as ready:
                assert ready.poll() is None


def test_capacity_refusal_does_not_spend_initial_owner_offer(command_vault_clone):
    clone = command_vault_clone
    _inject(clone, "local_runtime.py", "MAX_ATTACHMENTS = 32\n", "MAX_ATTACHMENTS = 1\n")
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _runtime(clone, path), ExitStack() as cleanup:
            first = ConsentOwner(clone.vault_root)
            second = ConsentOwner(clone.vault_root)
            cleanup.callback(first.close)
            cleanup.callback(second.close)
            with _attachment(path, first, initialise=True):
                refused = LocalConnection(path, PROXY_PROTOCOL, None, None, ready_timeout=10)
                cleanup.callback(refused.kill)
                with pytest.raises(ConnectionError, match="did not admit the attachment"):
                    refused.start(owner=second, owner_unavailable_code=None,
                                  transport_identity=ProcessIdentity("mcp-instance", second.identity.context_id),
                                  owner_initialisation_allowed=True)
                assert not refused.owner_offered


def test_runtime_shutdown_bounds_an_unresponsive_owner_authentication(command_vault_clone):
    clone = command_vault_clone
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _runtime(clone, path) as runtime, ExitStack() as cleanup:
            owner = ConsentOwner(clone.vault_root)
            cleanup.callback(owner.close)
            stream = cleanup.enter_context(connect(path))
            assert stream.recv(1) == ADMITTED
            client_half = []

            def greet_without_answering(stream):
                client_half.append(cleanup.enter_context(stream))
                _send_frame(stream, {"protocol": PROTOCOL, **asdict(owner.identity)})

            attribution = ProcessIdentity("mcp-instance", owner.identity.context_id)
            body = AttachmentRequest(attribution, True, PROXY_PROTOCOL, None, None).encode()
            offer_attachment(stream, SimpleNamespace(serve_connection=greet_without_answering), body)
            client_half[0].settimeout(3)
            assert client_half[0].recv(4), "runtime did not enter the real owner authentication exchange"
            runtime.terminate()
            assert runtime.wait(timeout=8) == 0
            assert not path.exists()


def _wait_for(predicate, label):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.025)
    pytest.fail(f"Timed out waiting for {label}")


def test_local_watchdog_fences_held_owner_and_recovers_committed_receipt(command_vault_clone):
    clone = command_vault_clone
    vault = clone.vault_root
    holding, release, refused = (vault / name for name in ("held-write", "release-write", "reattach-refused"))
    source = vault / ".brain-core/scripts/_application/artefact/create.py"
    signature = "def execute(context: InvocationContext, request: ArtefactCreateRequest):\n"
    original = source.read_text()
    assert original.count(signature) == 1
    source.write_text(original.replace(signature, signature +
        "    from pathlib import Path\n"
        "    from time import monotonic, sleep\n"
        f"    with Path({str(holding)!r}).open('a') as log:\n"
        "        log.write('execution\\n')\n"
        "    deadline = monotonic() + 24\n"
        f"    while not Path({str(release)!r}).exists():\n"
        "        if monotonic() >= deadline:\n"
        "            raise RuntimeError('test write gate was not released')\n"
        "        sleep(.02)\n"))
    _inject(clone, "local_runtime.py", "            if context_id in self._contexts:\n",
            f"                Path({str(refused)!r}).touch()\n")
    _inject(clone, "local_runtime.py", "            stream.sendall(READY)\n",
            "            import mcp_types\n"
            "            async def test_ping(context, params):\n"
            f"                if Path({str(holding)!r}).exists() and not Path({str(release)!r}).exists():\n"
            "                    await anyio.sleep_forever()\n"
            "                return mcp_types.EmptyResult()\n"
            "            server._lowlevel_server.add_request_handler('ping', mcp_types.RequestParams, test_ping)\n")
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _runtime(clone, path) as runtime, _proxy(clone, path=path, read_timeout=1) as first, \
                _proxy(clone, path=path) as other, ThreadPoolExecutor(max_workers=1) as background:
            _initialise(first, False)
            _initialise(other, False)
            result = background.submit(_call, first, "artefact_create",
                                       {"type": "thought", "title": "Local committed response"})
            try:
                _wait_for(holding.exists, "native write owner")
                _wait_for(refused.exists, "watchdog reattachment refusal while write remains held")
                assert not result.done()
                assert _call(other, "content_resolve", RESOLVE)["status"] == "ok"
            finally:
                release.touch()
            evidence = result.result(timeout=25)
            assert evidence["schema"] == "brain.proxy-outcome-resolution/1", evidence
            assert evidence["outcome"]["receipt"]["state"] == "committed", evidence
            assert len(list(vault.rglob("*Local committed response.md"))) == 1
            _wait_for(lambda: _call(first, "brain_proxy_status", {})["result"]["lifecycle"]["phase"] == "ready",
                      "replacement publication after receipt delivery")
            assert _call(first, "content_resolve", RESOLVE)["status"] == "ok"
            assert holding.read_text().splitlines() == ["execution"]
            assert runtime.poll() is None


@pytest.mark.slow
@pytest.mark.parametrize("prewarm", [False, True])
def test_twenty_local_proxies_complete_repeated_real_calls(command_vault_clone, prewarm):
    clone = command_vault_clone
    with tempfile.TemporaryDirectory(prefix="bl-", dir="/tmp") as private:
        path = Path(private).resolve() / "mcp.sock"
        with _runtime(clone, path) as runtime, ExitStack() as cohort, ThreadPoolExecutor(max_workers=20) as pool:
            if prewarm:
                with _proxy(clone, path=path) as warmup:
                    _initialise(warmup, False)
                    for _ in range(3):
                        assert _call(warmup, "content_resolve", RESOLVE)["status"] == "ok"
            clients = [cohort.enter_context(_proxy(clone, path=path)) for _ in range(20)]
            list(pool.map(lambda client: _initialise(client, False), clients))
            results = []
            for _ in range(4):
                round_results = list(pool.map(lambda client: _call(client, "content_resolve", RESOLVE), clients))
                assert all(result["status"] == "ok" for result in round_results)
                results.extend(result["result"] for result in round_results)
            assert all(result == results[0] for result in results)
            assert runtime.poll() is None
