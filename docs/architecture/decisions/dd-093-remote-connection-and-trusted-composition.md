# DD-093: Remote connections and trusted application composition

**Status:** Accepted

## Context

Local tooling can rely on the user's filesystem access and configured default
profile. A remote service must explicitly authenticate even a reader. Network
membership and a trusted TLS certificate establish different facts from Brain
permissions. Merely hiding CLI-only commands from an MCP tool list cannot
prevent a crafted request from asking for them.

Local composition already owns capability preparation, consent, receipt
ownership and private result sessions. Copying that machinery into a remote
adapter would give security and output semantics two implementations.

## Decision

Keep one endpoint-bound connection implementation for remote CLI and stdio MCP
callers. Public immutable profiles bind a service resource UUID, fixed HTTPS
origin/path, method and trust. Pair a generated per-Brain CA in a private client
context, or use system trust for operator/Tailscale HTTPS. Never adopt arbitrary
first-contact trust, modify global CA stores, follow redirects with credentials,
inherit ambient proxy/CA overrides, or replay interrupted mutations. A complete
profile fingerprint supports explicit trusted import. Private credentials are
stored separately using the existing private-file owner.

Keep a shared closed wire codec independent of the network and application
runtimes. Derive per-command request and successful-payload fingerprints from
canonical domain schemas. Correlate accepted work with its sequence, server
invocation ID and complete request digest; selector echoes alone are not
acceptance. Preserve canonical output projections and their adapter flags rather
than inferring navigation success from an originating envelope's status.
Credential-surface headers are untrusted audience hints until authenticated.
Only exact bounded known refusal frames produce fixed actionable diagnostics,
and they never resolve uncertainty about a previous attempt.

Remote credentials have 32 random secret bytes and a server-issued entry-surface
ceiling. Private verifier records map them to existing registered Brain operator
bindings; they do not create another principal or grant model. Require a current
explicit profile, including for reads. Derive effective permissions and initial
authority from current grants, catalogue projection and supported locality.
Apply that same restriction to nested consent targets before their preparation
resolves paths or reads content. A CLI credential deliberately has a broader
surface than an MCP credential; software names, URLs and request fields cannot
attest which client holds it.

Extract the existing trusted invocation composition behind the local and strict
remote wrappers. Preserve local defaults in the local wrapper. The remote wrapper
accepts one verified service-owned authority and private consent owner, admits
the command before providers/output allocation, and offers no caller-local
workspace or maintenance escalation knobs. Reuse the canonical application,
consent, receipt, capability and result owners throughout.

Bind a logical owner once. Its retained authority refreshes current credentials
and grants at ordinary admission, effects and disclosure. Positive identity
revocation ends it; temporarily unavailable authority refuses safely. Replacing
only a composer/channel retains that bound owner, while a new client owner or
full service restart gets fresh exceptional approvals. Serialise authority
resolution with process-cache publication so older calls cannot replace the
current provider generation. Closing a composer releases its private channel;
the service separately owns logical-owner shutdown.

Keep logical owners independent of HTTP connections. Bound open and pending
construction counts globally and per principal. A live proof selects a retained
authority and composer; each invocation still revalidates current credentials
and grants. Retaining the composer also preserves canonical discovery cursors.
Close stops admission and drains actual reservations before destroying consent
and pins. Failed cleanup remains explicit and consumes capacity. Private owner
directories live under the host's validated generation directory outside the
Brain; local owners keep their existing temporary-directory default.

Establish the CLI holder during owner OPEN through the same canonical job
selection, so an allowed ordinary command does not require bootstrap/discovery
permission. Return a newly issued holder once and require client persistence
before retained work. Keep unpublished allocation rollback distinct from ordinary
revocation: retain exact cleanup custody and quota on failure, and preserve
supplied, inherited, winning and used namespaces. MCP OPEN remains unchanged.

Receipt-only control composition may skip output allocation. Its host workflow
still captures the canonical opening disclosure stamp before lookup and checks
that stamp after lookup before emitting data; context composition alone does not
perform that final guard. Rebind only the verified original receipt reader,
preserving current consent and the current effect writer.

Use a private SQLite auxiliary journal for atomic acceptance, monotonic sequence
high-water marks and original receipt selectors. Commit the owner binding and
invocation mapping before allowing dispatch. A retained duplicate never executes
again; an expired or pruned sequence cannot become new work. Keep high-water state
while an owner may invoke, and refuse old service generations. Read-only recovery
requires a separate proof and returns only a locator and original receipt
ownership. The canonical owned receipt store remains the outcome authority;
missing receipts never prove no effects. No payload, result body, raw proof or
consent grant belongs in this journal. Logical quotas and physical database
limits bound retention; corrupt state refuses rather than recreating silently.

For in-flight duplicates, pin only owner metadata and use read-only exact journal
lookup without claiming another effectful slot. Share acceptance identity and
expiry rules, then recheck independently inside the acceptance transaction for
new work. Metadata borrowing exposes no composer. The host separately acquires
the fixed receipt-control reservation and finalizes late journal closure after
real reservations end; lifecycle observation does not grant authority.

The private coordinator owns real workers separately from HTTP receivers. Release
admission only after both finish; accepted work survives timeout, disconnect and
drain. A fixed receipt-control path changes only the verified original reader and
checks canonical disclosure stamps before and after lookup. Keep semantic
application execution serial, with bounded independent recovery/lifecycle work.
The pinned SDK guard owns raw head limits and the deadline handoff; native h11
owns body parsing. Publicly reported limits must match actual admission and
receive bounds. Ownerless CLI lifecycle controls reuse current principal and
registered-administrator rules, so exhausted owner capacity needs no temporary
approval owner or target credential to reclaim safely.

Keep generated certificate pairs immutable and validate them against the pinned
public profile. Ordinary host startup never needs the CA signer. Bind service
state to the canonical Brain path/inode and retain the process lock until native
connections, receivers, real workers and native owners finish. A graceful network
timeout is not that proof: close late protocols and await actual native closure,
including pre-TLS transports. Preserve unmarked or unknown generations for
explicit reconciliation. Cleanup of expired journal metadata runs as bounded
already-admitted INVOKE work with a transaction-fenced owner snapshot; controls
do not acquire a background maintenance obligation.

## Alternatives

Using local keyless composition remotely would inherit privileges that were
intended for local filesystem users. A second dispatcher or copied result and
consent implementation would make local/remote semantics drift. Global CA
environment changes would broaden unrelated clients' trust. Recreating an
unbound refresh callback for each request would forget terminal owner rejection.

## Consequences

The connection, composition and lifecycle foundations can be tested before exposing a
remote command or listener. At the initial internal checkpoint, selection and
registration remained local-only until explicit integration. Those foundations alone did not certify hosted
HTTP ownership, durable interrupted-outcome recovery, CLI/MCP selection/setup,
certificate provisioning, or Ubuntu deployment; each retains its acceptance gate.
The private owner registry and acceptance journal do not themselves provide an
HTTP recovery adapter, current permission admission for receipt disclosure, or
retained-output recovery. Those integrations must preserve the same boundaries.

The client integration now includes installed typed profiles, CLI and stdio MCP
routing, explicit lifecycle workflows and current-permission interrupted-call
recovery. These share the existing application/receipt/result owners and have
actual installed-client/TLS tests. Local administration now includes strong
empty-registry bootstrap, separate credential issue/revoke, generated-CA setup,
controlled certificate activation and explicit stopped-generation reconciliation.
Unit changes use a separate protected root entry; the application remains
non-root. Prepared or started state alone never satisfies actual network
readiness. See [Remote Brains](../../user/remote-brains.md) for supported behavior
and remaining managed-approval, forwarding and native Ubuntu gates; this
implementation note is not release certification.

See [the security model](../security.md#remote-connection-and-composition-foundations)
and [the typed application boundary](dd-061-typed-command-application-boundary.md).
