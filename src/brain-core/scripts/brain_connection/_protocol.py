"""Closed protocol-1 values for endpoint-bound clients and hosted admission."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
import hashlib
import json
import re

from ._credentials import EntrySurface
from ._profile import _object, _resource_id
from ._secrets import validate_secret


PROTOCOL = 1
MAX_HEADERS_BYTES = 16 * 1024
MAX_ENVELOPE_BYTES = 1024 * 1024
RECEIVE_DEADLINE_SECONDS = 30
MAX_LIVE_OWNERS = 128
RESULT_SCHEMA = "brain.command-result/1"
_MAX_INTEGER = (1 << 63) - 1
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_HOLDER = re.compile(r"[0-9a-f]{64}\Z")
_OWNER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SECURITY = {b"authorization", b"brain-resource-id", b"brain-credential-surface", b"brain-owner-id",
             b"brain-owner-proof", b"brain-recovery-proof"}
_SINGLETONS = _SECURITY | {b"content-length", b"content-type", b"content-encoding",
                           b"transfer-encoding", b"host"}


class ConnectionOperation(StrEnum):
    """Fixed endpoint suffixes; callers cannot select arbitrary URLs or methods."""

    RESOURCE = "v1/resource"
    OPEN_OWNER = "v1/owners"
    CATALOGUE = "v1/catalogue"
    INVOKE = "v1/invocations"
    STATUS = "v1/status"
    CLOSE_OWNER = "v1/owners/close"
    LIST_OWNERS = "v1/owners/list"
    RECLAIM_OWNER = "v1/owners/reclaim"

    @property
    def http_method(self):
        """Keep client sending and exact server routing on the same fixed methods."""
        return "GET" if self in {ConnectionOperation.RESOURCE, ConnectionOperation.CATALOGUE} else "POST"


class WireError(ValueError):
    """Safe protocol refusal; never include a supplied value or backend path."""

    def __init__(self, code="invalid_request"):
        self.code = code
        super().__init__({"invalid_request": "Remote protocol request is invalid.",
            "protocol": "Remote protocol response is invalid or unsupported.",
            "capacity": "Remote protocol envelope exceeds its byte limit.",
            "resource_mismatch": "Endpoint serves a different Brain resource."}[code])


def _integer(value, *, minimum=1):
    if type(value) is not int or not minimum <= value <= _MAX_INTEGER:
        raise WireError()
    return value


def _text(value, *, limit=128):
    if not isinstance(value, str) or not value:
        raise WireError()
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError:
        raise WireError() from None
    if size > limit:
        raise WireError()
    return value


def _owner(value):
    if not isinstance(value, str) or not _OWNER.fullmatch(value):
        raise WireError()
    return value


def _holder(value, *, allow_new=False):
    if allow_new and value == "new":
        return value
    if not isinstance(value, str) or not _HOLDER.fullmatch(value):
        raise WireError()
    return value


def _digest(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise WireError()
    return value


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - set(optional):
        raise WireError()


def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WireError() from None


def _invalid_constant(_value):
    raise WireError()


def decode_object(raw: bytes):
    """Parse only a complete already-bounded UTF-8 object; never stream effects."""
    if not isinstance(raw, bytes):
        raise WireError()
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise WireError("capacity")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise WireError() from None
    if not isinstance(value, dict):
        raise WireError()
    _canonical(value)  # JSON escapes must not introduce lone Unicode surrogates.
    return value


@dataclass(frozen=True, slots=True)
class CommandContract:
    """Installed domain schemas identify compatibility independently of discovery."""

    command_id: str
    command_version: int
    request_schema_digest: str
    result_schema_digest: str

    def __post_init__(self):
        _text(self.command_id)
        _integer(self.command_version)
        _digest(self.request_schema_digest)
        _digest(self.result_schema_digest)

    def to_wire(self):
        """Expose only command identity and the two schema fingerprints."""
        return {"command_id": self.command_id, "command_version": self.command_version,
            "request_schema_digest": self.request_schema_digest,
            "result_schema_digest": self.result_schema_digest}

    @classmethod
    def from_wire(cls, value):
        """Require the complete contract without accepting catalogue substitutes."""
        _fields(value, {"command_id", "command_version", "request_schema_digest", "result_schema_digest"})
        return cls(**value)


class RefusalCode(StrEnum):
    """Recognised control failures; arbitrary backend messages are never codes."""

    INVALID_REQUEST = "invalid_request"
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    UNSUPPORTED_REMOTE = "unsupported_remote"
    CONTRACT_MISMATCH = "contract_mismatch"
    RESOURCE_MISMATCH = "resource_mismatch"
    OWNER_UNAVAILABLE = "owner_unavailable"
    SEQUENCE_CONFLICT = "sequence_conflict"
    BUSY = "busy"
    CAPACITY = "capacity"
    UNAVAILABLE = "unavailable"


# One local diagnostic and one status per code; no server message is accepted.
_REFUSALS = {
    RefusalCode.INVALID_REQUEST: (400, "Remote request is invalid; check the connection protocol."),
    RefusalCode.AUTHENTICATION: (401, "Remote authentication was refused; check the installed credential."),
    RefusalCode.PERMISSION: (403, "Current remote permissions deny this operation."),
    RefusalCode.UNSUPPORTED_REMOTE: (404, "This command is unavailable on the selected remote surface."),
    RefusalCode.CONTRACT_MISMATCH: (409, "Remote command contract differs; explicitly inspect command.describe and update the client before a new invocation."),
    RefusalCode.RESOURCE_MISMATCH: (409, "Endpoint serves a different Brain resource; check the selected profile."),
    RefusalCode.OWNER_UNAVAILABLE: (409, "The selected remote owner is unavailable; recover uncertain work before opening a fresh owner."),
    RefusalCode.SEQUENCE_CONFLICT: (409, "This sequence conflicts with retained remote state; inspect status and do not replay it."),
    RefusalCode.BUSY: (409, "The remote owner already has an effectful operation; inspect its status."),
    RefusalCode.CAPACITY: (429, "The remote service has reached its operation or owner capacity."),
    RefusalCode.UNAVAILABLE: (503, "Remote service authority or state is unavailable; contact its operator."),
}


@dataclass(frozen=True, slots=True)
class Refusal:
    """Closed pre-dispatch control frame; never evidence an older attempt did not run.

    Only the authorised, permitted INVOKE contract-check path may supply an
    expected contract. The pure codec cannot establish that permission ordering.
    """

    code: RefusalCode
    expected_contract: CommandContract | None = None

    def __post_init__(self):
        if not isinstance(self.code, RefusalCode):
            raise WireError("protocol")
        if self.expected_contract is not None and (
                self.code is not RefusalCode.CONTRACT_MISMATCH
                or not isinstance(self.expected_contract, CommandContract)):
            raise WireError("protocol")

    @property
    def http_status(self):
        return _REFUSALS[self.code][0]

    @property
    def message(self):
        return _REFUSALS[self.code][1]

    def to_wire(self):
        return {"kind": "refusal", "code": self.code.value,
            **({"expected_contract": self.expected_contract.to_wire()}
               if self.expected_contract is not None else {})}


def decode_refusal(operation: ConnectionOperation, status: int, raw: bytes) -> Refusal:
    """Recognise only complete bounded known refusals with their exact HTTP status."""
    try:
        if not isinstance(operation, ConnectionOperation) or type(status) is not int:
            raise WireError("protocol")
        value = decode_object(raw)
        _fields(value, {"kind", "code"}, {"expected_contract"})
        if value["kind"] != "refusal":
            raise WireError("protocol")
        code = RefusalCode(value["code"])
        expected = (CommandContract.from_wire(value["expected_contract"])
                    if "expected_contract" in value else None)
        refusal = Refusal(code, expected)
        if refusal.http_status != status:
            raise WireError("protocol")
        if code is RefusalCode.CONTRACT_MISMATCH and operation is not ConnectionOperation.INVOKE:
            raise WireError("protocol")
        return refusal
    except (ValueError, TypeError, UnicodeError):
        raise WireError("protocol") from None


def encode_refusal(refusal: Refusal) -> bytes:
    """The shell sets this value's fixed status and application/json content type."""
    if not isinstance(refusal, Refusal):
        raise WireError("protocol")
    return encode_object(refusal.to_wire())


@dataclass(frozen=True, slots=True)
class InvocationTransport:
    """Private controls participate in request identity but never business arguments."""

    result_session: str | None = field(default=None, repr=False)
    brain_operation: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.result_session is not None:
            _holder(self.result_session, allow_new=True)
        if self.brain_operation is not None:
            _text(self.brain_operation)

    def to_wire(self):
        return {name: value for name, value in (("result_session", self.result_session),
                ("brain_operation", self.brain_operation)) if value is not None}

    @classmethod
    def from_wire(cls, value):
        _fields(value, set(), {"result_session", "brain_operation"})
        return cls(**value)


@dataclass(frozen=True, slots=True)
class OpenRequest:
    """Request a credential-bounded surface, optionally reusing an existing CLI holder."""

    requested_surface: EntrySurface
    result_session: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.requested_surface, EntrySurface):
            raise WireError()
        if self.result_session is not None:
            if self.requested_surface is not EntrySurface.CLI:
                raise WireError()
            _holder(self.result_session)  # Invalid supplied holders never create replacements.

    def to_wire(self):
        return {"surface": self.requested_surface.value, **({"result_session": self.result_session}
            if self.result_session is not None else {})}


@dataclass(frozen=True, slots=True)
class InvocationRequest:
    """Freeze canonical arguments and bind every execution-significant control.

    The sequence selects a journal entry separately; neither credentials nor
    live/recovery proofs contribute to this stable request digest.
    """

    sequence: int
    contract: CommandContract
    arguments_json: str = field(repr=False)
    transport: InvocationTransport = field(default_factory=InvocationTransport, repr=False)
    dry_run: bool = False
    request_digest: str = field(init=False)

    def __post_init__(self):
        _integer(self.sequence)
        if not isinstance(self.contract, CommandContract) or not isinstance(self.transport, InvocationTransport):
            raise WireError()
        if type(self.dry_run) is not bool or not isinstance(self.arguments_json, str):
            raise WireError()
        try:
            arguments = decode_object(self.arguments_json.encode("utf-8"))
        except UnicodeError:
            raise WireError() from None
        if _canonical(arguments).decode("utf-8") != self.arguments_json:
            raise WireError()
        material = {**self.contract.to_wire(), "arguments": arguments,
                    "dry_run": self.dry_run, "transport": self.transport.to_wire()}
        object.__setattr__(self, "request_digest", "sha256:" + hashlib.sha256(_canonical(material)).hexdigest())

    @property
    def arguments(self):
        """Return a detached object so later caller edits cannot change the digest."""
        return json.loads(self.arguments_json)

    @classmethod
    def create(cls, sequence, contract, arguments, *, transport=None, dry_run=False):
        """Capture an object as canonical JSON before computing its request identity."""
        if not isinstance(arguments, dict):
            raise WireError()
        return cls(sequence, contract, _canonical(arguments).decode("utf-8"),
                   InvocationTransport() if transport is None else transport, dry_run)

    def to_wire(self):
        return {**self.contract.to_wire(), "sequence": self.sequence,
                "arguments": self.arguments, "request_digest": self.request_digest,
                "dry_run": self.dry_run, "transport": self.transport.to_wire()}


@dataclass(frozen=True, slots=True)
class StatusRequest:
    """Select one operation; recovery and existing output storage grant no permissions."""

    sequence: int | None = None
    invocation_id: str | None = None
    recovery_owner_id: str | None = None
    result_session: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if (self.sequence is None) == (self.invocation_id is None):
            raise WireError()
        if self.sequence is not None:
            _integer(self.sequence)
        if self.invocation_id is not None:
            _text(self.invocation_id)
        if self.recovery_owner_id is not None:
            _owner(self.recovery_owner_id)
        if self.result_session is not None:
            _holder(self.result_session)  # STATUS never issues a new holder.

    def to_wire(self):
        return {name: value for name, value in (("sequence", self.sequence),
            ("invocation_id", self.invocation_id), ("recovery_owner_id", self.recovery_owner_id),
            ("result_session", self.result_session))
            if value is not None}


class OwnerScope(StrEnum):
    """Requested lifecycle extent; all still requires current administrator authority."""
    OWN = "own"
    ALL = "all"


@dataclass(frozen=True, slots=True)
class ListOwnersRequest:
    """Ask for lifecycle metadata without allocating a consent or output owner."""
    scope: OwnerScope = OwnerScope.OWN

    def __post_init__(self):
        if not isinstance(self.scope, OwnerScope):
            raise WireError()

    def to_wire(self):
        return {"scope": self.scope.value}


@dataclass(frozen=True, slots=True)
class ReclaimOwnerRequest:
    """Select a lifetime to drain; its ID carries no principal or reclaim authority."""
    owner_id: str
    scope: OwnerScope = OwnerScope.OWN

    def __post_init__(self):
        _owner(self.owner_id)
        if not isinstance(self.scope, OwnerScope):
            raise WireError()

    def to_wire(self):
        return {"owner_id": self.owner_id, "scope": self.scope.value}


@dataclass(frozen=True, slots=True)
class ReclaimOwnersRequest:
    """Reclaim one bounded explicit selector set under the ordinary owner control."""

    owner_ids: tuple[str, ...]
    scope: OwnerScope = OwnerScope.OWN

    def __post_init__(self):
        if (not isinstance(self.owner_ids, tuple) or not 1 <= len(self.owner_ids) <= MAX_LIVE_OWNERS
                or not isinstance(self.scope, OwnerScope)):
            raise WireError()
        for owner_id in self.owner_ids:
            _owner(owner_id)
        if len(set(self.owner_ids)) != len(self.owner_ids):
            raise WireError()

    def to_wire(self):
        return {"owner_ids": list(self.owner_ids), "scope": self.scope.value}


@dataclass(frozen=True, slots=True)
class RequestAuthority:
    """Unverified request controls; credential_surface is only an audience hint.

    CredentialRegistry.verify must authenticate that hint and return the trusted
    surface used for manager calls. No field here grants authority by itself.
    """

    resource_id: str
    bearer: str = field(repr=False)
    credential_surface: EntrySurface
    owner_id: str | None = None
    owner_proof: str | None = field(default=None, repr=False)
    recovery_proof: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class DecodedRequest:
    """Parsed transport data awaiting credential verification and domain admission."""

    operation: ConnectionOperation
    authority: RequestAuthority | None = field(repr=False)
    payload: OpenRequest | InvocationRequest | StatusRequest | ListOwnersRequest | ReclaimOwnerRequest | ReclaimOwnersRequest | None = field(repr=False)


def owner_headers(operation, *, owner_id=None, owner_proof=None, recovery_proof=None, payload=None):
    """Validate proof placement before either HTTP or domain work; IDs are selectors."""
    if not isinstance(operation, ConnectionOperation):
        raise WireError()
    if operation in {ConnectionOperation.RESOURCE, ConnectionOperation.OPEN_OWNER,
                     ConnectionOperation.LIST_OWNERS, ConnectionOperation.RECLAIM_OWNER}:
        if any(value is not None for value in (owner_id, owner_proof, recovery_proof)):
            raise WireError()
        return {}
    _owner(owner_id)
    try:
        validate_secret(owner_proof)
        if recovery_proof is not None:
            validate_secret(recovery_proof)
    except ValueError:
        raise WireError() from None
    old = payload.get("recovery_owner_id") if isinstance(payload, dict) else None
    if recovery_proof is not None or old is not None:
        if operation is not ConnectionOperation.STATUS or recovery_proof is None or old is None:
            raise WireError()
        _owner(old)
    return {"Brain-Owner-ID": owner_id, "Brain-Owner-Proof": owner_proof,
            **({"Brain-Recovery-Proof": recovery_proof} if recovery_proof is not None else {})}


def _headers(pairs):
    values = {}
    size = 2
    for name, value in pairs:
        if not isinstance(name, bytes) or not isinstance(value, bytes):
            raise WireError()
        size += len(name) + len(value) + 4
        if size > MAX_HEADERS_BYTES:
            raise WireError("capacity")
        name = name.lower()
        if name in _SINGLETONS:
            if name in values:
                raise WireError()
            values[name] = value
        elif name.startswith(b"brain-") or name == b"cookie":
            raise WireError()
    if (values.get(b"content-encoding", b"identity").lower() != b"identity"
            or values.get(b"transfer-encoding", b"chunked").lower() != b"chunked"
            or b"content-length" in values and b"transfer-encoding" in values):
        raise WireError()
    return values


def _content_length(headers):
    declared = headers.get(b"content-length")
    if declared is None:
        return None
    if not declared.isdigit() or len(declared) > 20:
        raise WireError()
    length = int(declared)
    if length > MAX_ENVELOPE_BYTES:
        raise WireError("capacity")
    return length


def request_body_length(pairs):
    """Validate parsed framing before body receive; unknown/chunked length is None."""
    return _content_length(_headers(pairs))


def _ascii(value):
    if not isinstance(value, bytes):
        raise WireError()
    try:
        return value.decode("ascii")
    except UnicodeError:
        raise WireError() from None


def decode_request(operation, pairs, raw: bytes, *, expected_resource_id: str):
    """Decode a complete application envelope; ingress streaming/deadlines are external."""
    if not isinstance(operation, ConnectionOperation) or not isinstance(raw, bytes):
        raise WireError()
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise WireError("capacity")
    headers = _headers(pairs)
    declared = _content_length(headers)
    if declared is not None and declared != len(raw):
        raise WireError()
    if operation in {ConnectionOperation.RESOURCE, ConnectionOperation.CATALOGUE}:
        if raw:
            raise WireError()
        payload = None
    else:
        if raw and headers.get(b"content-type", b"").lower() != b"application/json":
            raise WireError()
        payload = decode_object(raw) if raw else {}
    if operation is ConnectionOperation.RESOURCE:
        if _SECURITY & headers.keys():
            raise WireError()
        return DecodedRequest(operation, None, None)
    resource = _ascii(headers.get(b"brain-resource-id"))
    try:
        _resource_id(resource)
    except ValueError:
        raise WireError() from None
    if resource != expected_resource_id:
        raise WireError("resource_mismatch")
    authorization = headers.get(b"authorization", b"")
    if not authorization.startswith(b"Bearer ") or not 1 <= len(authorization[7:]) <= 108:
        raise WireError()
    bearer = _ascii(authorization[7:])
    try:
        credential_surface = EntrySurface(_ascii(headers.get(b"brain-credential-surface")))
    except ValueError:
        raise WireError() from None
    # The audience hint is untrusted. Only CredentialRegistry.verify establishes
    # its scope; actual owner/manager calls must use VerifiedRemoteCredential.surface.
    owner_id = _ascii(headers[b"brain-owner-id"]) if b"brain-owner-id" in headers else None
    live = _ascii(headers[b"brain-owner-proof"]) if b"brain-owner-proof" in headers else None
    recovery = _ascii(headers[b"brain-recovery-proof"]) if b"brain-recovery-proof" in headers else None
    owner_headers(operation, owner_id=owner_id, owner_proof=live,
                  recovery_proof=recovery, payload=payload)
    authority = RequestAuthority(resource, bearer, credential_surface, owner_id, live, recovery)
    if operation is ConnectionOperation.OPEN_OWNER:
        _fields(payload, {"surface"}, {"result_session"})
        try:
            surface = EntrySurface(payload["surface"])
        except (ValueError, TypeError):
            raise WireError() from None
        decoded = OpenRequest(surface, payload.get("result_session"))
        # The service must compare requested_surface with the verified scope,
        # not grant scope from this body or the credential audience hint.
    elif operation is ConnectionOperation.INVOKE:
        names = {"command_id", "command_version", "request_schema_digest", "result_schema_digest"}
        _fields(payload, names | {"sequence", "request_digest", "arguments"}, {"dry_run", "transport"})
        contract = CommandContract.from_wire({name: payload[name] for name in names})
        decoded = InvocationRequest.create(payload["sequence"], contract, payload["arguments"],
            transport=InvocationTransport.from_wire(payload.get("transport", {})),
            dry_run=payload.get("dry_run", False))
        if _digest(payload["request_digest"]) != decoded.request_digest:
            raise WireError()
    elif operation is ConnectionOperation.STATUS:
        _fields(payload, set(), {"sequence", "invocation_id", "recovery_owner_id", "result_session"})
        decoded = StatusRequest(**payload)
    elif operation in {ConnectionOperation.LIST_OWNERS, ConnectionOperation.RECLAIM_OWNER}:
        selector = "owner_ids" if "owner_ids" in payload else "owner_id"
        required = {selector} if operation is ConnectionOperation.RECLAIM_OWNER else set()
        _fields(payload, required, {"scope"})
        try:
            scope = OwnerScope(payload.get("scope", "own"))
        except (ValueError, TypeError):
            raise WireError() from None
        if operation is ConnectionOperation.LIST_OWNERS:
            decoded = ListOwnersRequest(scope)
        elif selector == "owner_id":
            decoded = ReclaimOwnerRequest(payload[selector], scope)
        else:
            if not isinstance(payload[selector], list):
                raise WireError()
            decoded = ReclaimOwnersRequest(tuple(payload[selector]), scope)
    elif operation is ConnectionOperation.CLOSE_OWNER:
        _fields(payload, set())
        decoded = None
    else:
        decoded = None
    return DecodedRequest(operation, authority, decoded)


def encode_object(value):
    """Encode fixed protocol values without allowing non-finite or oversize JSON."""
    if not isinstance(value, dict):
        raise WireError()
    raw = _canonical(value)
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise WireError("capacity")
    return raw


@dataclass(frozen=True, slots=True)
class ProtocolLimits:
    """Reported finite ingress and admission ceilings, not execution deadlines."""

    max_headers_bytes: int = MAX_HEADERS_BYTES
    max_envelope_bytes: int = MAX_ENVELOPE_BYTES
    receive_deadline_seconds: int = RECEIVE_DEADLINE_SECONDS
    max_application_operations: int = 16
    max_principal_application_operations: int = 4
    max_control_operations: int = 8
    max_principal_control_operations: int = 2
    max_live_owners: int = MAX_LIVE_OWNERS
    max_principal_live_owners: int = 16

    def __post_init__(self):
        for value in asdict(self).values():
            _integer(value)
        if (self.max_principal_application_operations > self.max_application_operations
                or self.max_principal_control_operations > self.max_control_operations
                or self.max_principal_live_owners > self.max_live_owners):
            raise WireError()


@dataclass(frozen=True, slots=True)
class ResourceResponse:
    """Anonymous endpoint identity and limits contain no Brain content or grants."""

    resource_id: str
    limits: ProtocolLimits = field(default_factory=ProtocolLimits)

    def __post_init__(self):
        _resource_id(self.resource_id)
        if not isinstance(self.limits, ProtocolLimits):
            raise WireError()

    def to_wire(self):
        return {"protocol": PROTOCOL, "resource_id": self.resource_id, "limits": asdict(self.limits)}


@dataclass(frozen=True, slots=True)
class OpenResponse:
    """Return distinct live/recovery proofs and any once-issued CLI holder.

    A fresh owner always starts at sequence one; this response never resumes
    persisted consent or a prior process's live sequence allocator.
    Available storage omits a proof when OPEN supplied an existing holder;
    the client must correlate that omission with its original request.
    """

    owner_id: str
    owner_kind: str
    service_generation: str
    live_proof: str = field(repr=False)
    recovery_proof: str = field(repr=False)
    holder_state: str = "unselected"
    result_session: str | None = field(default=None, repr=False)
    next_sequence: int = 1

    def __post_init__(self):
        _owner(self.owner_id)
        _owner(self.service_generation)
        if self.owner_kind not in {"cli-job", "mcp-instance"} or type(self.next_sequence) is not int or self.next_sequence != 1:
            raise WireError()
        try:
            validate_secret(self.live_proof)
            validate_secret(self.recovery_proof)
        except ValueError:
            raise WireError() from None
        if self.live_proof == self.recovery_proof:
            raise WireError()
        if self.owner_kind == "mcp-instance":
            if self.holder_state != "unselected" or self.result_session is not None:
                raise WireError()
        elif self.holder_state == "available":
            if self.result_session is not None:
                _holder(self.result_session)
        elif self.holder_state != "unavailable" or self.result_session is not None:
            raise WireError()

    def to_wire(self):
        return {"kind": "owner", "owner_id": self.owner_id, "owner_kind": self.owner_kind,
            "service_generation": self.service_generation, "live_proof": self.live_proof,
            "recovery_proof": self.recovery_proof, "next_sequence": self.next_sequence,
            "holder_state": self.holder_state,
            **({"result_session": self.result_session} if self.result_session is not None else {})}


def _envelope(raw):
    value = decode_object(raw)
    _fields(value, {"schema", "command", "command_version", "status", "warnings", "result"},
        {"committed_effects", "error", "delivery", "committed_effect_summary", "outcome_reference",
         "outcome", "result_ref", "metadata_unavailable", "committed_effects_withheld", "effects"})
    if value["schema"] != RESULT_SCHEMA or value["status"] not in {"ok", "error", "partial"}:
        raise WireError("protocol")
    _text(value["command"])
    _integer(value["command_version"])
    if not isinstance(value["warnings"], list):
        raise WireError("protocol")
    # Domain result/error/delivery owners retain their own payload contracts.
    return value


def _accepted_mapping(sequence, invocation_id, request_digest):
    """Validate the journal's closed acceptance tuple; selectors alone are not it."""
    values = (sequence, invocation_id, request_digest)
    if all(value is None for value in values):
        return False
    if any(value is None for value in values):
        raise WireError("protocol")
    _integer(sequence)
    _text(invocation_id)
    _digest(request_digest)
    return True


@dataclass(frozen=True, slots=True)
class ResultResponse:
    """Carry the requested adapter's flags alongside its canonical output projection.

    Navigation may return an originating command's error envelope while the
    requested read succeeded. A complete optional tuple identifies acceptance,
    not final execution outcome; result_session is a separate private control.
    """

    command_id: str
    command_version: int
    envelope_json: str = field(repr=False)
    is_error: bool
    exit_code: int
    concise_text: str = field(repr=False)
    sequence: int | None = None
    invocation_id: str | None = None
    request_digest: str | None = None
    result_session: str | None = field(default=None, repr=False)

    def __post_init__(self):
        _text(self.command_id)
        _integer(self.command_version)
        if type(self.is_error) is not bool or type(self.exit_code) is not int or self.exit_code not in range(5):
            raise WireError("protocol")
        if self.is_error != (self.exit_code != 0):
            raise WireError("protocol")
        _text(self.concise_text, limit=MAX_ENVELOPE_BYTES)
        if not isinstance(self.envelope_json, str):
            raise WireError("protocol")
        try:
            _envelope(self.envelope_json.encode("utf-8"))
        except UnicodeError:
            raise WireError("protocol") from None
        _accepted_mapping(self.sequence, self.invocation_id, self.request_digest)
        if self.result_session is not None:
            _holder(self.result_session)

    @property
    def envelope(self):
        """Return a detached canonical projection without folding transport controls into it."""
        return json.loads(self.envelope_json)

    def to_wire(self):
        return {"kind": "result", "command_id": self.command_id, "command_version": self.command_version,
            "envelope": self.envelope, "is_error": self.is_error, "exit_code": self.exit_code,
            "concise_text": self.concise_text,
            **({"sequence": self.sequence, "invocation_id": self.invocation_id,
                "request_digest": self.request_digest} if self.request_digest is not None else {}),
            **({"result_session": self.result_session} if self.result_session is not None else {})}


@dataclass(frozen=True, slots=True)
class OperationStateResponse:
    """Pending requires acceptance; unmapped unknown may echo one lookup selector.

    The digest comes only from an authenticated journal mapping, never from the
    request or lookup invocation. Presence does not assert any execution outcome.
    """

    state: str
    sequence: int | None
    invocation_id: str | None
    request_digest: str | None = None

    def __post_init__(self):
        if self.state not in {"pending", "unknown"}:
            raise WireError("protocol")
        if self.request_digest is not None:
            _accepted_mapping(self.sequence, self.invocation_id, self.request_digest)
        else:
            if self.state != "unknown" or (self.sequence is None) == (self.invocation_id is None):
                raise WireError("protocol")
            if self.sequence is not None:
                _integer(self.sequence)
            else:
                _text(self.invocation_id)

    def to_wire(self):
        return {"kind": "operation-state", "state": self.state,
                "sequence": self.sequence, "invocation_id": self.invocation_id,
                "request_digest": self.request_digest}


@dataclass(frozen=True, slots=True)
class CloseResponse:
    """Distinguish proven closure from actual work draining or failed cleanup."""

    owner_id: str
    state: str

    def __post_init__(self):
        _owner(self.owner_id)
        if self.state not in {"closed", "draining", "cleanup_required"}:
            raise WireError("protocol")

    def to_wire(self):
        return {"kind": "owner-close", "owner_id": self.owner_id, "state": self.state}


    @classmethod
    def from_wire(cls, value):
        """Share one closed-observation schema across singular and batch replies."""
        _fields(value, {"kind", "owner_id", "state"})
        if value["kind"] != "owner-close":
            raise WireError("protocol")
        return cls(value["owner_id"], value["state"])


@dataclass(frozen=True, slots=True)
class OwnersReclaimResponse:
    """An ordered bounded closure observation, never an original business outcome."""

    scope: OwnerScope
    owners: tuple[CloseResponse, ...]

    def __post_init__(self):
        if (not isinstance(self.scope, OwnerScope) or not isinstance(self.owners, tuple)
                or not 1 <= len(self.owners) <= MAX_LIVE_OWNERS
                or any(not isinstance(owner, CloseResponse) for owner in self.owners)
                or len({owner.owner_id for owner in self.owners}) != len(self.owners)):
            raise WireError("protocol")

    def to_wire(self):
        return {"kind": "owners-reclaim", "scope": self.scope.value,
                "owners": [owner.to_wire() for owner in self.owners]}


@dataclass(frozen=True, slots=True)
class OwnerSummary:
    """Project actual lifecycle counts without credentials, names or business output."""
    owner_id: str
    owner_kind: str
    state: str
    active_operations: int
    effectful: bool

    def __post_init__(self):
        _owner(self.owner_id)
        if self.owner_kind not in {"cli-job", "mcp-instance"}:
            raise WireError("protocol")
        if self.state not in {"open", "draining", "finalising", "cleanup_required"}:
            raise WireError("protocol")
        _integer(self.active_operations, minimum=0)
        if type(self.effectful) is not bool:
            raise WireError("protocol")

    def to_wire(self):
        return asdict(self)

    @classmethod
    def from_wire(cls, value):
        _fields(value, {"owner_id", "owner_kind", "state", "active_operations", "effectful"})
        return cls(**value)


@dataclass(frozen=True, slots=True)
class OwnersListResponse:
    """Bound the whole lifecycle snapshot, including constructors not yet published."""
    scope: OwnerScope
    owners: tuple[OwnerSummary, ...]
    opening_count: int

    def __post_init__(self):
        if (not isinstance(self.scope, OwnerScope) or not isinstance(self.owners, tuple)
                or any(not isinstance(owner, OwnerSummary) for owner in self.owners)):
            raise WireError("protocol")
        _integer(self.opening_count, minimum=0)
        if (len(self.owners) + self.opening_count > MAX_LIVE_OWNERS
                or len({owner.owner_id for owner in self.owners}) != len(self.owners)):
            raise WireError("protocol")

    def to_wire(self):
        return {"kind": "owners", "scope": self.scope.value,
                "owners": [owner.to_wire() for owner in self.owners],
                "opening_count": self.opening_count}


Response = ResourceResponse | OpenResponse | ResultResponse | OperationStateResponse | CloseResponse | OwnersListResponse | OwnersReclaimResponse


def _decode_response(operation: ConnectionOperation, raw: bytes) -> Response:
    """Decode the closed control-frame union without inferring business outcomes."""
    if not isinstance(operation, ConnectionOperation):
        raise WireError("protocol")
    value = decode_object(raw)
    if operation is ConnectionOperation.RESOURCE:
        _fields(value, {"protocol", "resource_id", "limits"})
        if type(value["protocol"]) is not int or value["protocol"] != PROTOCOL:
            raise WireError("protocol")
        _fields(value["limits"], set(ProtocolLimits.__dataclass_fields__))
        return ResourceResponse(value["resource_id"], ProtocolLimits(**value["limits"]))
    kind = value.get("kind")
    if operation is ConnectionOperation.OPEN_OWNER:
        _fields(value, {"kind", "owner_id", "owner_kind", "service_generation", "live_proof",
            "recovery_proof", "next_sequence", "holder_state"}, {"result_session"})
        if kind != "owner":
            raise WireError("protocol")
        return OpenResponse(**{key: item for key, item in value.items() if key != "kind"})
    if operation is ConnectionOperation.LIST_OWNERS:
        _fields(value, {"kind", "scope", "owners", "opening_count"})
        if kind != "owners" or not isinstance(value["owners"], list):
            raise WireError("protocol")
        if len(value["owners"]) > MAX_LIVE_OWNERS:
            raise WireError("protocol")
        return OwnersListResponse(OwnerScope(value["scope"]),
            tuple(OwnerSummary.from_wire(owner) for owner in value["owners"]), value["opening_count"])
    if operation is ConnectionOperation.RECLAIM_OWNER and kind == "owners-reclaim":
        _fields(value, {"kind", "scope", "owners"})
        if not isinstance(value["owners"], list) or not 1 <= len(value["owners"]) <= MAX_LIVE_OWNERS:
            raise WireError("protocol")
        return OwnersReclaimResponse(OwnerScope(value["scope"]),
            tuple(CloseResponse.from_wire(owner) for owner in value["owners"]))
    if operation in {ConnectionOperation.CLOSE_OWNER, ConnectionOperation.RECLAIM_OWNER}:
        return CloseResponse.from_wire(value)
    if kind == "operation-state" and operation in {ConnectionOperation.INVOKE, ConnectionOperation.STATUS}:
        _fields(value, {"kind", "state", "sequence", "invocation_id", "request_digest"})
        return OperationStateResponse(value["state"], value["sequence"], value["invocation_id"],
                                      value["request_digest"])
    if kind != "result":
        raise WireError("protocol")
    required = {"kind", "command_id", "command_version", "envelope", "is_error", "exit_code", "concise_text"}
    correlation = {"sequence", "invocation_id", "request_digest"}
    _fields(value, required, {"result_session"} | correlation)
    present = correlation & value.keys()
    if present and present != correlation:
        raise WireError("protocol")
    mapped = _accepted_mapping(value.get("sequence"), value.get("invocation_id"), value.get("request_digest"))
    if operation is ConnectionOperation.INVOKE and not mapped:
        raise WireError("protocol")
    if operation is ConnectionOperation.CATALOGUE and mapped:
        raise WireError("protocol")
    if operation is ConnectionOperation.CATALOGUE and value["command_id"] != "command.list":
        raise WireError("protocol")
    if operation is ConnectionOperation.STATUS and value["command_id"] != "invocation.read":
        raise WireError("protocol")
    fields = {key: item for key, item in value.items() if key not in {"kind", "envelope"}}
    return ResultResponse(envelope_json=_canonical(value["envelope"]).decode("utf-8"), **fields)


def decode_response(operation: ConnectionOperation, raw: bytes) -> Response:
    """Treat malformed remote control frames as protocol errors, never caller faults."""
    try:
        return _decode_response(operation, raw)
    except WireError as error:
        if error.code == "capacity":
            raise
        raise WireError("protocol") from None
    except (ValueError, TypeError, UnicodeError):
        raise WireError("protocol") from None


def encode_response(response: Response) -> bytes:
    """Encode only a validated response variant within the complete-envelope limit."""
    if not isinstance(response, (ResourceResponse, OpenResponse, ResultResponse,
                                 OperationStateResponse, CloseResponse, OwnersListResponse, OwnersReclaimResponse)):
        raise WireError("protocol")
    return encode_object(response.to_wire())
