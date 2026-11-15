"""Strict remote wire contracts, scope hints and truthful acceptance correlation."""

import asyncio
from dataclasses import make_dataclass, replace
import json
from uuid import uuid4

import pytest
import httpx2

from brain_connection import EntrySurface
from brain_connection._secrets import generate_secret
from brain_connection._protocol import (
    CommandContract, ConnectionOperation as Op, InvocationRequest, InvocationTransport,
    OpenRequest, StatusRequest, WireError, decode_request, decode_response,
    encode_object, encode_response, owner_headers, OpenResponse, ResourceResponse,
    ResultResponse, OperationStateResponse, CloseResponse,
)
from _command_interface.remote_contracts import command_contract
from test_brain_connection_responses import ControlledBody, fixture_connection


RESOURCE = str(uuid4())
OWNER = "context-" + uuid4().hex
OLD_OWNER = "context-" + uuid4().hex
LIVE, RECOVERY = generate_secret(), generate_secret()
HOLDER = "a" * 64


def headers(op, *, payload=None, owner=True, recovery=False, surface=EntrySurface.CLI):
    selected = owner_headers(op, owner_id=OWNER if owner else None,
        owner_proof=LIVE if owner else None, recovery_proof=RECOVERY if recovery else None,
        payload=payload)
    selected.update({"Authorization": "Bearer id." + generate_secret(), "Brain-Resource-ID": RESOURCE,
                     "Content-Type": "application/json", "Brain-Credential-Surface": surface.value})
    return [(key.lower().encode(), value.encode()) for key, value in selected.items()]


def request():
    contract = CommandContract("artefact.read", 1, "sha256:" + "1" * 64, "sha256:" + "2" * 64)
    return InvocationRequest.create(1, contract, {"reference": "safe"},
        transport=InvocationTransport(HOLDER, "operation-one"))


@pytest.mark.parametrize("variant", ["argument", "holder", "operation", "dry-run", "schema"])
def test_digest_binds_every_invocation_significant_field(variant):
    original = request()
    values = dict(sequence=1, contract=original.contract, arguments=original.arguments,
                  transport=original.transport, dry_run=False)
    if variant == "argument":
        values["arguments"] = {"reference": "different"}
    elif variant == "holder":
        values["transport"] = InvocationTransport("b" * 64, "operation-one")
    elif variant == "operation":
        values["transport"] = InvocationTransport(HOLDER, "operation-two")
    elif variant == "dry-run":
        values["dry_run"] = True
    else:
        values["contract"] = replace(original.contract, result_schema_digest="sha256:" + "3" * 64)
    assert InvocationRequest.create(**values).request_digest != original.request_digest
    corrupted = original.to_wire()
    corrupted["arguments"]["reference"] = "changed-without-digest"
    with pytest.raises(WireError):
        decode_request(Op.INVOKE, headers(Op.INVOKE), encode_object(corrupted), expected_resource_id=RESOURCE)


def test_captured_arguments_are_immutable_and_private_metadata_not_represented():
    value = request()
    arguments = value.arguments
    arguments["reference"] = "later mutation"
    assert value.arguments == {"reference": "safe"}
    assert HOLDER not in repr(value) and "safe" not in repr(value)
    decoded = decode_request(Op.INVOKE, headers(Op.INVOKE), encode_object(value.to_wire()), expected_resource_id=RESOURCE)
    assert decoded.payload == value


@pytest.mark.parametrize("op", [Op.CATALOGUE, Op.INVOKE, Op.STATUS, Op.CLOSE_OWNER])
def test_live_routes_require_the_owner_selector_and_proof_pair(op):
    for values in ({}, {"owner_id": OWNER}, {"owner_proof": LIVE}):
        with pytest.raises(WireError):
            owner_headers(op, **values)
    assert owner_headers(op, owner_id=OWNER, owner_proof=LIVE)["Brain-Owner-ID"] == OWNER


@pytest.mark.parametrize("op", [Op.RESOURCE, Op.OPEN_OWNER])
def test_public_resource_and_open_never_accept_owner_control_headers(op):
    with pytest.raises(WireError):
        owner_headers(op, owner_id=OWNER, owner_proof=LIVE)


def test_recovery_status_requires_current_live_pair_old_selector_and_separate_proof():
    payload = StatusRequest(sequence=1, recovery_owner_id=OLD_OWNER, result_session=HOLDER).to_wire()
    decoded = decode_request(Op.STATUS, headers(Op.STATUS, payload=payload, recovery=True),
                             encode_object(payload), expected_resource_id=RESOURCE)
    assert decoded.authority.owner_id == OWNER and decoded.payload.recovery_owner_id == OLD_OWNER
    assert decoded.payload.result_session == HOLDER
    for selected in ({"sequence": 1}, {"sequence": 1, "recovery_owner_id": OLD_OWNER}):
        with pytest.raises(WireError):
            owner_headers(Op.STATUS, owner_id=OWNER, owner_proof=LIVE,
                          recovery_proof=RECOVERY if "recovery_owner_id" not in selected else None, payload=selected)
    for op in (Op.CATALOGUE, Op.INVOKE, Op.CLOSE_OWNER):
        with pytest.raises(WireError):
            owner_headers(op, owner_id=OWNER, owner_proof=LIVE, recovery_proof=RECOVERY, payload=payload)


@pytest.mark.parametrize("payload", [
    {}, {"sequence": 1, "invocation_id": "both"}, {"sequence": False},
    {"sequence": 1, "brain_operation": "irrelevant-control"},
    {"sequence": 1, "transport": {"result_session": HOLDER}},
    {"sequence": 1, "result_session": "new"},
])
def test_status_has_one_selector_and_one_existing_holder_location(payload):
    with pytest.raises(WireError):
        decode_request(Op.STATUS, headers(Op.STATUS), encode_object(payload), expected_resource_id=RESOURCE)


@pytest.mark.parametrize("name", [b"authorization", b"brain-resource-id", b"brain-credential-surface", b"brain-owner-id",
                                 b"brain-owner-proof", b"content-type"])
def test_duplicate_singletons_do_not_use_last_value_wins(name):
    pairs = headers(Op.STATUS)
    pairs += [next(pair for pair in pairs if pair[0] == name)]
    with pytest.raises(WireError):
        decode_request(Op.STATUS, pairs, b'{"sequence":1}', expected_resource_id=RESOURCE)


@pytest.mark.parametrize("raw", [b'{"sequence":1,"sequence":2}', b'{"sequence":NaN}',
    b'{"sequence":1,"ignored":"field"}', b'[]', b'{"invocation_id":"\\ud800"}'])
def test_ambiguous_or_unsupported_json_refuses(raw):
    with pytest.raises(WireError):
        decode_request(Op.STATUS, headers(Op.STATUS), raw, expected_resource_id=RESOURCE)


def test_open_surface_and_private_holder_are_explicit():
    raw = encode_object(OpenRequest(EntrySurface.CLI, HOLDER).to_wire())
    assert decode_request(Op.OPEN_OWNER, headers(Op.OPEN_OWNER, owner=False), raw,
                          expected_resource_id=RESOURCE).payload.result_session == HOLDER
    with pytest.raises(WireError):
        OpenRequest(EntrySurface.MCP, HOLDER)
    for extra in ("root", "principal", "profile", "service_generation"):
        payload = {"surface": "cli", extra: "caller-selected"}
        with pytest.raises(WireError):
            decode_request(Op.OPEN_OWNER, headers(Op.OPEN_OWNER, owner=False), encode_object(payload),
                           expected_resource_id=RESOURCE)


def test_actual_schema_helper_detects_request_and_payload_changes():
    payload = make_dataclass("Payload", [("message", str)])
    request_type = make_dataclass("Request", [("title", str)])
    request_type.COMMAND_ID, request_type.COMMAND_VERSION, request_type.RESULT_TYPE = "test.read", 1, payload
    from types import SimpleNamespace
    entry = SimpleNamespace(command_id="test.read", command_version=1, request_type=request_type)
    baseline = command_contract(entry)
    changed_request = make_dataclass("ChangedRequest", [("title", str), ("additional", int)])
    changed_request.COMMAND_ID, changed_request.COMMAND_VERSION, changed_request.RESULT_TYPE = "test.read", 1, payload
    after_request = command_contract(SimpleNamespace(command_id="test.read", command_version=1, request_type=changed_request))
    assert after_request.request_schema_digest != baseline.request_schema_digest
    assert after_request.result_schema_digest == baseline.result_schema_digest
    request_type.RESULT_TYPE = make_dataclass("ChangedPayload", [("message", str), ("count", int)])
    after_result = command_contract(entry)
    assert after_result.result_schema_digest != baseline.result_schema_digest


def test_result_control_frame_preserves_real_navigation_projection_not_origin_status():
    envelope = {"schema": "brain.command-result/1", "command": "test.read", "command_version": 1,
        "status": "error", "warnings": [], "result": None,
        "error": {"code": "conflict", "message": "original execution failed"}}
    response = ResultResponse("result.read", 3, json.dumps(envelope), False, 0,
        "result.read: ok", sequence=2, invocation_id="remote-lookup",
        request_digest=request().request_digest, result_session=HOLDER)
    decoded = decode_response(Op.INVOKE, encode_response(response))
    assert decoded.is_error is False and decoded.exit_code == 0
    assert decoded.concise_text == "result.read: ok" and decoded.envelope == envelope
    assert decoded.result_session == HOLDER and "result_session" not in decoded.envelope
    assert HOLDER not in repr(decoded)


@pytest.mark.parametrize("status,exit_code", [("ok", 0), ("partial", 2), ("error", 1)])
def test_disclosure_ended_projection_preserves_outcome_and_warning_on_wire(status, exit_code):
    from _application.projection import disclosure_ended_envelope

    secret = "withheld-business-subject"
    original = {"schema": "brain.command-result/1", "command": "test.write", "command_version": 1,
        "status": status, "warnings": [{"message": secret}], "result": {"subject": secret},
        "committed_effects": [{"subject": secret}]}
    if status != "ok":
        original["error"] = {"code": "conflict", "message": secret, "effects": "known"}
    envelope = disclosure_ended_envelope(original)
    concise = envelope["delivery"]["message"]
    response = ResultResponse("test.write", 1, json.dumps(envelope), exit_code != 0,
        exit_code, concise, sequence=1, invocation_id="accepted-write",
        request_digest=request().request_digest)
    decoded = decode_response(Op.INVOKE, encode_response(response))
    assert decoded.envelope == envelope and decoded.envelope["status"] == status
    assert decoded.envelope["committed_effects_withheld"] is True
    assert decoded.exit_code == exit_code and decoded.is_error == (exit_code != 0)
    assert decoded.concise_text == concise
    assert secret not in encode_response(response).decode()


def test_control_response_union_rejects_unknown_or_mixed_shapes():
    unknown = OperationStateResponse("unknown", 1, None)
    assert decode_response(Op.STATUS, encode_response(unknown)) == unknown
    with pytest.raises(WireError):
        OperationStateResponse("pending", 1, None)
    for extra in ("result", "envelope", "live_proof", "principal"):
        mixed = {**unknown.to_wire(), extra: "not-this-variant"}
        with pytest.raises(WireError):
            decode_response(Op.STATUS, encode_object(mixed))
    resource = ResourceResponse(RESOURCE)
    assert decode_response(Op.RESOURCE, encode_response(resource)) == resource
    opened = OpenResponse(OWNER, "cli-job", uuid4().hex, LIVE, RECOVERY,
                          holder_state="available", result_session=HOLDER)
    assert decode_response(Op.OPEN_OWNER, encode_response(opened)) == opened
    closed = CloseResponse(OWNER, "draining")
    assert decode_response(Op.CLOSE_OWNER, encode_response(closed)) == closed


def test_endpoint_recovery_uses_current_owner_pair_and_old_proof_only_on_status(monkeypatch):
    from brain_connection import EndpointConnection
    requests = []

    async def handler(request):
        requests.append(request)
        payload = ({"protocol": 1, "resource_id": profile.resource_id}
                   if request.url.path == "/v1/resource" else {"ok": True})
        return httpx2.Response(200, stream=ControlledBody(json.dumps(payload).encode()))

    profile, credential, _limits = fixture_connection(monkeypatch, handler)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            await connection.request(Op.STATUS, {"sequence": 1, "recovery_owner_id": OLD_OWNER},
                owner_id=OWNER, owner_proof=LIVE, recovery_proof=RECOVERY)
    asyncio.run(run())
    assert len(requests) == 2
    assert not any(key in requests[0].headers for key in (
        "authorization", "brain-credential-surface", "brain-owner-id", "brain-owner-proof", "brain-recovery-proof"))
    assert requests[1].headers["brain-owner-id"] == OWNER
    assert requests[1].headers["brain-owner-proof"] == LIVE
    assert requests[1].headers["brain-recovery-proof"] == RECOVERY
    assert requests[1].headers["authorization"] == "Bearer " + credential.bearer
    assert requests[1].headers["brain-credential-surface"] == credential.surface.value


def test_refusal_codec_is_closed_status_bound_and_contract_metadata_is_mismatch_only():
    from brain_connection._protocol import (Refusal, RefusalCode, decode_refusal,
                                            encode_refusal)
    expected = request().contract
    mismatch = Refusal(RefusalCode.CONTRACT_MISMATCH, expected)
    assert decode_refusal(Op.INVOKE, 409, encode_refusal(mismatch)) == mismatch
    assert decode_refusal(Op.INVOKE, 409, encode_refusal(
        Refusal(RefusalCode.CONTRACT_MISMATCH))).expected_contract is None
    for code in RefusalCode:
        refusal = Refusal(code)
        assert decode_refusal(Op.INVOKE, refusal.http_status, encode_refusal(refusal)) == refusal
    with pytest.raises(WireError):
        Refusal(RefusalCode.PERMISSION, expected)
    with pytest.raises(WireError):
        decode_refusal(Op.INVOKE, 403, encode_refusal(mismatch))
    with pytest.raises(WireError):
        decode_refusal(Op.STATUS, 409, encode_refusal(mismatch))
    with pytest.raises(WireError):
        decode_response(Op.INVOKE, encode_refusal(mismatch))  # Not a success frame.


def test_contract_mismatch_is_actionable_without_deciding_prior_invocation_outcome(monkeypatch):
    from brain_connection import EndpointConnection, ConnectionFailure
    from brain_connection._protocol import Refusal, RefusalCode, encode_refusal
    expected = replace(request().contract, command_version=2)
    calls, streams = [], []

    async def handler(http_request):
        calls.append(http_request.url.path)
        if http_request.url.path == "/v1/resource":
            assert "authorization" not in http_request.headers
            return httpx2.Response(200, stream=ControlledBody(json.dumps(
                {"protocol": 1, "resource_id": profile.resource_id}).encode()))
        stream = ControlledBody(encode_refusal(Refusal(RefusalCode.CONTRACT_MISMATCH, expected)))
        streams.append(stream)
        return httpx2.Response(409, headers={"content-type": "application/json"}, stream=stream)

    profile, credential, _limits = fixture_connection(monkeypatch, handler)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            # The caller may retain uncertainty about an earlier lost attempt at
            # this sequence. A refusal now must not turn that into replay authority.
            with pytest.raises(ConnectionFailure) as caught:
                await connection.request(Op.INVOKE, request().to_wire(), owner_id=OWNER, owner_proof=LIVE)
            error = caught.value
            assert error.code == "contract_mismatch" and error.expected_contract == expected
            assert "command.describe" in str(error)
            assert error.outcome_unknown
            assert credential.secret not in str(error) and LIVE not in str(error)
    asyncio.run(run())
    assert calls == ["/v1/resource", "/v1/invocations"]
    assert len(streams) == 1 and streams[0].closed  # No fetch/retry/extra command.


@pytest.mark.parametrize("case", [
    "malformed", "duplicate", "unknown-code", "server-message", "oversize", "declared-oversize",
    "compressed", "duplicate-encoding", "wrong-media", "duplicate-length", "short-length",
    "wrong-status", "wrong-kind", "illegal-contract", "nonfinite", "surrogate", "utf16", "deadline",
])
def test_untrusted_non2xx_body_stays_generic_safe_http_failure_with_uncertainty(monkeypatch, case):
    from brain_connection import EndpointConnection, ConnectionFailure
    from brain_connection import _transport
    from brain_connection._protocol import MAX_ENVELOPE_BYTES
    calls, streams = [], []
    unsafe = "backend-secret-path"
    body = b'{"kind":"refusal","code":"contract_mismatch"}'
    response_headers = [("content-type", "application/json")]
    status = 409
    if case == "malformed":
        body = b'{"kind":'
    elif case == "duplicate":
        body = b'{"kind":"refusal","code":"contract_mismatch","code":"permission"}'
    elif case == "unknown-code":
        body = json.dumps({"kind": "refusal", "code": unsafe}).encode()
    elif case == "server-message":
        body = json.dumps({"kind": "refusal", "code": "contract_mismatch", "message": unsafe}).encode()
    elif case == "oversize":
        body = b" " * (MAX_ENVELOPE_BYTES + 1)
    elif case == "declared-oversize":
        response_headers += [("content-length", str(MAX_ENVELOPE_BYTES + 1))]
    elif case == "compressed":
        response_headers += [("content-encoding", "gzip")]
    elif case == "duplicate-encoding":
        response_headers += [("content-encoding", "identity"), ("content-encoding", "identity")]
    elif case == "wrong-media":
        response_headers = [("content-type", "text/html")]
    elif case == "duplicate-length":
        response_headers += [("content-length", str(len(body))), ("content-length", str(len(body)))]
    elif case == "short-length":
        response_headers += [("content-length", str(len(body) - 1))]
    elif case == "wrong-status":
        status = 403
    elif case == "wrong-kind":
        body = b'{"kind":"result","code":"contract_mismatch"}'
    elif case == "illegal-contract":
        body = encode_object({"kind": "refusal", "code": "permission",
                              "expected_contract": request().contract.to_wire()})
        status = 403
    elif case == "nonfinite":
        body = b'{"kind":"refusal","code":NaN}'
    elif case == "utf16":
        body = body.decode("utf-8").encode("utf-16")
    elif case == "surrogate":
        body = b'{"kind":"refusal","code":"\\ud800"}'

    async def handler(http_request):
        calls.append(http_request.url.path)
        if http_request.url.path == "/v1/resource":
            return httpx2.Response(200, stream=ControlledBody(json.dumps(
                {"protocol": 1, "resource_id": profile.resource_id}).encode()))
        stream = ControlledBody(body, stall=case == "deadline")
        streams.append(stream)
        return httpx2.Response(status, headers=response_headers, stream=stream)

    profile, credential, _limits = fixture_connection(monkeypatch, handler)
    monkeypatch.setattr(_transport, "RESPONSE_DEADLINE_SECONDS", 0.05)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            with pytest.raises(ConnectionFailure) as caught:
                await connection.request(Op.INVOKE, request().to_wire(), owner_id=OWNER, owner_proof=LIVE)
            error = caught.value
            assert error.code == "http" and error.expected_contract is None
            assert str(error) == f"Connection returned HTTP {status}."
            assert error.outcome_unknown
            assert unsafe not in str(error) and credential.secret not in str(error)
    asyncio.run(run())
    assert calls == ["/v1/resource", "/v1/invocations"]
    assert len(streams) == 1 and streams[0].closed


def result_frame(command='test.read', version=1, **correlation):
    envelope = {'schema': 'brain.command-result/1', 'command': command,
        'command_version': version, 'status': 'ok', 'warnings': [], 'result': {}}
    return ResultResponse(command, version, json.dumps(envelope), False, 0,
                          command + ': ok', **correlation)


@pytest.mark.parametrize('op', [Op.INVOKE, Op.STATUS])
def test_verified_acceptance_mapping_carries_original_digest_for_results_and_states(op):
    accepted = dict(sequence=7, invocation_id='original-business-id', request_digest=request().request_digest)
    command, version = ('invocation.read', 1) if op is Op.STATUS else ('test.read', 1)
    result = result_frame(command, version, **accepted)
    decoded = decode_response(op, encode_response(result))
    assert (decoded.sequence, decoded.invocation_id, decoded.request_digest) == (
        7, 'original-business-id', request().request_digest)
    assert decoded.command_id == command  # STATUS remains the requested control.
    assert decoded.envelope['command'] == command
    assert decoded.is_error is False and decoded.exit_code == 0
    for state in ('pending', 'unknown'):
        value = OperationStateResponse(state, **accepted)
        assert decode_response(op, encode_response(value)) == value


@pytest.mark.parametrize('selector', [{'sequence': 7}, {'invocation_id': 'looks-like-a-server-id'}])
def test_unmapped_unknown_echo_does_not_assert_a_server_acceptance_mapping(selector):
    values = {'sequence': None, 'invocation_id': None, **selector}
    unknown = OperationStateResponse('unknown', **values)
    raw = encode_response(unknown)
    assert json.loads(raw)['request_digest'] is None
    decoded = decode_response(Op.STATUS, raw)
    assert decoded.request_digest is None  # Even an invocation-ID echo is no acceptance.
    assert {key: getattr(decoded, key) for key in selector} == selector


@pytest.mark.parametrize('values', [
    {'sequence': None, 'invocation_id': None, 'request_digest': None},
    {'sequence': 7, 'invocation_id': 'unverified-id', 'request_digest': None},
    {'sequence': None, 'invocation_id': 'server-id', 'request_digest': 'sha256:' + '1' * 64},
    {'sequence': 7, 'invocation_id': None, 'request_digest': 'sha256:' + '1' * 64},
    {'sequence': 7, 'invocation_id': 'server-id', 'request_digest': 'not-a-digest'},
])
def test_unknown_does_not_synthesise_partial_or_unverified_accepted_tuple(values):
    with pytest.raises(WireError):
        OperationStateResponse('unknown', **values)


@pytest.mark.parametrize('selector', [{'sequence': 7}, {'invocation_id': 'server-id'}, {}])
def test_pending_without_a_verified_closed_acceptance_mapping_refuses(selector):
    with pytest.raises(WireError):
        OperationStateResponse('pending', **{'sequence': None, 'invocation_id': None, **selector})


@pytest.mark.parametrize('removed', ['sequence', 'invocation_id', 'request_digest'])
def test_partial_correlation_field_sets_refuse_even_when_values_are_null(removed):
    complete = result_frame('invocation.read', 1).to_wire()
    complete.update(sequence=None, invocation_id=None, request_digest=None)
    del complete[removed]
    with pytest.raises(WireError):
        decode_response(Op.STATUS, encode_object(complete))
    state = OperationStateResponse('unknown', 7, None).to_wire()
    del state[removed]
    with pytest.raises(WireError):
        decode_response(Op.STATUS, encode_object(state))


@pytest.mark.parametrize('explicit_nulls', [False, True])
def test_unmapped_controls_can_omit_or_null_the_whole_tuple_but_invoke_cannot(explicit_nulls):
    for op, command in ((Op.CATALOGUE, 'command.list'), (Op.STATUS, 'invocation.read')):
        raw = result_frame(command, 1).to_wire()
        if explicit_nulls:
            raw.update(sequence=None, invocation_id=None, request_digest=None)
        decoded = decode_response(op, encode_object(raw))
        assert decoded.sequence is decoded.invocation_id is decoded.request_digest is None
        assert not {'sequence', 'invocation_id', 'request_digest'} & decoded.to_wire().keys()
    raw = result_frame().to_wire()
    if explicit_nulls:
        raw.update(sequence=None, invocation_id=None, request_digest=None)
    with pytest.raises(WireError):
        decode_response(Op.INVOKE, encode_object(raw))


def test_catalogue_cannot_claim_an_accepted_business_mapping():
    mapped = result_frame('command.list', 1, sequence=1, invocation_id='not-catalogue',
                          request_digest=request().request_digest)
    with pytest.raises(WireError):
        decode_response(Op.CATALOGUE, encode_response(mapped))


def test_status_request_has_no_expected_digest_authority_or_new_operation():
    payload = {'sequence': 1, 'expected_digest': request().request_digest}
    with pytest.raises(WireError):
        decode_request(Op.STATUS, headers(Op.STATUS), encode_object(payload), expected_resource_id=RESOURCE)


@pytest.mark.parametrize('op', [Op.OPEN_OWNER, Op.CATALOGUE, Op.INVOKE, Op.STATUS, Op.CLOSE_OWNER])
@pytest.mark.parametrize('value', [None, b'', b'CLI', b'unknown', b'cli,mcp', b' cli', b'\xff'])
def test_all_authenticated_routes_require_an_exact_credential_audience_hint(op, value):
    payload = (OpenRequest(EntrySurface.CLI).to_wire() if op is Op.OPEN_OWNER else
               request().to_wire() if op is Op.INVOKE else
               {'sequence': 1} if op is Op.STATUS else None)
    pairs = headers(op, owner=op is not Op.OPEN_OWNER, payload=payload)
    pairs = [(name, item) for name, item in pairs if name != b'brain-credential-surface']
    if value is not None:
        pairs.append((b'brain-credential-surface', value))
    raw = encode_object(payload) if payload is not None else b''
    with pytest.raises(WireError):
        decode_request(op, pairs, raw, expected_resource_id=RESOURCE)


@pytest.mark.parametrize('surface', list(EntrySurface))
def test_resource_is_anonymous_and_refuses_credential_surface_even_without_bearer(surface):
    assert decode_request(Op.RESOURCE, [], b'', expected_resource_id=RESOURCE).authority is None
    with pytest.raises(WireError):
        decode_request(Op.RESOURCE, [(b'brain-credential-surface', surface.value.encode())],
                       b'', expected_resource_id=RESOURCE)


def test_wire_values_keep_audience_hint_and_requested_owner_surface_distinct():
    # This stateless codec performs no registry authentication. The service must
    # verify the hint, then compare requested_surface with the verified surface.
    raw = encode_object(OpenRequest(EntrySurface.CLI).to_wire())
    decoded = decode_request(Op.OPEN_OWNER, headers(Op.OPEN_OWNER, owner=False, surface=EntrySurface.MCP),
                             raw, expected_resource_id=RESOURCE)
    assert decoded.authority.credential_surface is EntrySurface.MCP
    assert decoded.payload.requested_surface is EntrySurface.CLI
    assert decoded.payload.to_wire()['surface'] == 'cli'  # Wire body stays unchanged.


def test_unknown_scope_header_spelling_is_not_a_fallback_for_required_hint():
    pairs = headers(Op.STATUS)
    pairs.append((b'brain-auth-surface', b'cli'))
    with pytest.raises(WireError):
        decode_request(Op.STATUS, pairs, b'{"sequence":1}', expected_resource_id=RESOURCE)


def test_endpoint_adds_immutable_credential_surface_only_after_anonymous_verification(monkeypatch):
    from brain_connection import EndpointConnection
    calls = []

    async def handler(http_request):
        calls.append(http_request)
        payload = ({'protocol': 1, 'resource_id': profile.resource_id}
                   if http_request.url.path == '/v1/resource' else {'ok': True})
        return httpx2.Response(200, stream=ControlledBody(json.dumps(payload).encode()))

    profile, credential, _limits = fixture_connection(monkeypatch, handler)

    async def run():
        async with EndpointConnection(profile, credential) as connection:
            for op in (Op.OPEN_OWNER, Op.CATALOGUE, Op.INVOKE, Op.STATUS, Op.CLOSE_OWNER):
                payload = ({'surface': credential.surface.value} if op is Op.OPEN_OWNER else
                           None if op is Op.CATALOGUE else {})
                proof = {} if op is Op.OPEN_OWNER else {'owner_id': OWNER, 'owner_proof': LIVE}
                await connection.request(op, payload, **proof)
    asyncio.run(run())
    assert len(calls) == 6
    assert calls[0].url.path == '/v1/resource'
    assert not {'authorization', 'brain-resource-id', 'brain-credential-surface'} & calls[0].headers.keys()
    for http_request in calls[1:]:
        assert http_request.headers.get_list('brain-credential-surface') == [credential.surface.value]
        assert http_request.headers['authorization'] == 'Bearer ' + credential.bearer
        assert http_request.headers['brain-resource-id'] == profile.resource_id


"""UNRUN additions to tests/test_brain_remote_protocol.py."""

from brain_connection._protocol import (
    ListOwnersRequest, ReclaimOwnerRequest, OwnerScope, OwnerSummary, OwnersListResponse,
)


@pytest.mark.parametrize("op", [Op.LIST_OWNERS, Op.RECLAIM_OWNER])
def test_ownerless_cli_controls_forbid_live_and_recovery_owner_headers(op):
    assert owner_headers(op) == {}
    for supplied in (
        {"owner_id": OWNER}, {"owner_proof": LIVE}, {"recovery_proof": RECOVERY},
        {"owner_id": OWNER, "owner_proof": LIVE},
    ):
        with pytest.raises(WireError):
            owner_headers(op, **supplied)


@pytest.mark.parametrize("scope", list(OwnerScope))
@pytest.mark.parametrize("surface", list(EntrySurface))
def test_ownerless_scope_values_are_closed_requests_not_authentication(scope, surface):
    for op, payload in (
        (Op.LIST_OWNERS, ListOwnersRequest(scope)),
        (Op.RECLAIM_OWNER, ReclaimOwnerRequest(OWNER, scope)),
    ):
        decoded = decode_request(op, headers(op, owner=False, surface=surface),
            encode_object(payload.to_wire()), expected_resource_id=RESOURCE)
        assert decoded.payload == payload
        assert decoded.authority.owner_id is None and decoded.authority.owner_proof is None
        assert decoded.authority.credential_surface is surface
        # Both are untrusted choices. Only manager.resolve(verified CLI) admits
        # the current principal; exact registered admin is required for all.


@pytest.mark.parametrize("scope", ["other-user", "administrator", "", None, True, {}])
def test_ownerless_unknown_scope_never_selects_a_principal_or_profile(scope):
    for op, payload in (
        (Op.LIST_OWNERS, {"scope": scope}),
        (Op.RECLAIM_OWNER, {"owner_id": OWNER, "scope": scope}),
    ):
        with pytest.raises(WireError):
            decode_request(op, headers(op, owner=False), encode_object(payload), expected_resource_id=RESOURCE)


@pytest.mark.parametrize("name", ["principal", "profile", "force", "live_proof", "result_session", "root"])
def test_ownerless_control_bodies_have_no_domain_or_authority_escape_hatches(name):
    for op, base in ((Op.LIST_OWNERS, {}), (Op.RECLAIM_OWNER, {"owner_id": OWNER})):
        with pytest.raises(WireError):
            decode_request(op, headers(op, owner=False), encode_object({**base, name: "untrusted"}),
                           expected_resource_id=RESOURCE)


def test_ownerless_default_scope_is_own_and_reclaim_requires_an_explicit_target():
    decoded = decode_request(Op.LIST_OWNERS, headers(Op.LIST_OWNERS, owner=False), b"{}",
                             expected_resource_id=RESOURCE)
    assert decoded.payload.scope is OwnerScope.OWN
    with pytest.raises(WireError):
        decode_request(Op.RECLAIM_OWNER, headers(Op.RECLAIM_OWNER, owner=False), b"{}",
                       expected_resource_id=RESOURCE)


def test_ownerless_inventory_is_bounded_lifecycle_metadata_not_an_outcome():
    summary = OwnerSummary(OWNER, "mcp-instance", "draining", 2, True)
    response = OwnersListResponse(OwnerScope.OWN, (summary,), 1)
    raw = encode_response(response)
    assert decode_response(Op.LIST_OWNERS, raw) == response
    assert json.loads(raw)["owners"] == [{"owner_id": OWNER, "owner_kind": "mcp-instance",
        "state": "draining", "active_operations": 2, "effectful": True}]
    for private in ("live_proof", "recovery_proof", "principal", "credential", "private_directory", "result"):
        malformed = response.to_wire()
        malformed["owners"][0][private] = "must not be accepted"
        with pytest.raises(WireError):
            decode_response(Op.LIST_OWNERS, encode_object(malformed))
    with pytest.raises(WireError):
        OwnersListResponse(OwnerScope.OWN, (summary, summary), 0)
    with pytest.raises(WireError):
        OwnersListResponse(OwnerScope.ALL, (summary,), 128)
    with pytest.raises(WireError):
        decode_response(Op.STATUS, raw)
    closed = CloseResponse(OWNER, "draining")
    assert decode_response(Op.RECLAIM_OWNER, encode_response(closed)) == closed
    with pytest.raises(WireError):
        decode_response(Op.LIST_OWNERS, encode_response(closed))
