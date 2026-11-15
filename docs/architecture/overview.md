# Architecture Overview

Python package intent, one universal resolution and four exact pip exports form
the [dependency contract](decisions/dd-077-dependency-reproducibility.md).
Bootstrap stays stdlib-only; the installed runtime owner hashes both shipped
exports and records version-verified readiness. Contributor tools never affect
runtime identity unless their resolution changes a shipped export.

## System overview

[Managed client approvals](decisions/dd-080-managed-client-approvals.md) compose
canonical contract facts, native adapters and exact-value ownership under the
machine MCP registration lifecycle. Host policy remains distinct from Brain authority.

Obsidian Brain is a filesystem-first knowledge system with one typed command application shared by agents, CLI users, direct automation and Python callers. Markdown and YAML remain the durable source of truth; generated state is disposable and rebuildable.

The command architecture separates two authorities:

- the **selected-Brain application** owns operations whose meaning belongs to one installed Brain;
- the **machine-global launcher** owns Brain selection, install/upgrade, global CLI replacement, MCP client configuration and machine maintenance.

Neither catalogue imports, copies or manufactures the other's semantic owners.

## Component map

### Vault content

- `_Config/` — user-owned taxonomy, templates, triggers, skills, memories, styles and preferences;
- `_Temporal/` — time-bound artefacts, optionally filed beneath living owner chains;
- living type folders — evolving artefacts and their owner-projected subfolders;
- `_Archive/` — deliberate removals outside the active namespace;
- `_Assets/` — derived and attachment assets;
- `.brain/` — Brain-owned state and machine-local state;
- `.brain-core/` — versioned installed application, immutable to normal vault commands.

### Selected-Brain application

`src/brain-core/scripts/_application/` is the transport-neutral application package. It owns:

- sealed typed request/result payloads;
- immutable command identifiers and command versions;
- `CommandApplication(context).invoke(request)`;
- the authoritative `brain.command-catalogue/1` and dynamic request resolver;
- dependency tier, locality, provider, authority, effect, retry and projection facts;
- structural `ok | partial | error` results and outcome receipts;
- mechanical request/result schemas and minimal examples.

Application executors call lower-level `_bootstrap`, `_portable`, `_common`, `_lifecycle`, `_search` and related domain packages. Those packages do not import back into `_application`. The application package imports no MCP SDK, parser, terminal renderer, implicit environment selector or concrete provisioning owner.

[DD-073](decisions/dd-073-instance-owned-agent-authorisation.md) defines the
instance-owned replacement for timed access leases. The application separates the
application's permission and consent rules from opaque process-owned storage,
private caller transport and immutable input retention. Domain owners prepare
and apply shared validated plans under their existing effect guards. Every ordinary
command has an explicit preparation strategy and initial-authorisation class.
Specific consent binds the exact immutable operation; command consent covers
one command throughout this Brain and owner context. Neither expires on a timer.
Prepared content stays in a private owner directory. One inert machine-local
coordination lock per canonical Brain sits outside that directory, allowing
shutdown to delete private inputs without unlinking an open lock on Windows.
The lock carries no authorisation; consent exists only in the process-owned store.
The application authorisation coordinator binds transport execution options
(including dry-run) alongside the owner-resolved operation. It records durable
intent before the final atomic admission check, then records execution outcome
separately from effects. Successful observations consume specific consent too.
Prepared-input disposal closes admission before reclamation and retains a
retryable cleanup handle until the private bytes have been released.

The MCP proxy owns one private context across application-child replacements.
Trusted entry points capture a non-inheritable owner channel before provider
work, and only deliberate CLI dispatch or exact runtime replacement forwards
it. Providers receive neither the locator nor the descriptor. The `brain session run -- program` CLI
job supervisor authenticates once and closes admission when its root process ends. Native Windows owner-channel
inheritance is not yet supported.

### Machine-global launcher

`cli/_launcher/` owns the independent stdlib-safe `brain.launcher-catalogue/1`. Its typed commands cover Brain registration (the vault registry) and selection, install/uninstall/upgrade, managed-runtime recovery, MCP and agent-skill configuration, operator key generation and machine maintenance.

The launcher cannot invent selected-Brain application commands. The outer CLI composes discovery presentation from the two catalogues while preserving owner and provenance; identity collisions fail closed.

### Adapters

- `brain_mcp/` registers every MCP-eligible application command under its `<noun>_<verb>` wire name, preserving hyphens within each component;
- `cli/_local_cli/` maps the one noun/verb grammar to either a launcher owner or the selected Brain's own `command.py` process;
- `scripts/command.py` is the direct selected-Brain projection;
- typed Python constructs a sealed request and invokes `CommandApplication` with trusted context.

Adapters own parsing, selection, transport and presentation. They do not own semantic branching. Trusted `InvocationContext`—selected Brain, authenticated profile, provider bindings, invocation identity, owned receipt port, tier, clock and dry-run—is composed outside the semantic request and cannot be supplied as request JSON.

## One command grammar

Every public semantic operation has one canonical dot identifier:

```text
artefact.create
artefact.read
vault.check
brain.upgrade
```

The CLI spelling is `brain <noun> <verb>`. MCP replaces the canonical identifier's single dot with an underscore: `document.structured-edit` becomes `document_structured-edit`; result envelopes retain the canonical dot identifier. The direct script uses `<noun> <verb>`, and Python uses the corresponding sealed request type. Alternatives become separate commands when they differ in required fields, results/errors, authority, dependency tier, locality, atomicity, retry or effect behaviour.

`command.list` v5 provides concise, byte-bounded pages and an explicit detailed view; `command.describe` v5 owns full installed contracts. Both expose exact supported MCP/CLI names derived from the existing projection, and search includes those spellings without introducing invocation aliases. Effective access is evaluated without consuming consent and stays distinct from dependency availability. The CLI presents flat entries with page-level catalogue provenance. Static discovery never probes optional providers; explicit refresh creates one bounded capability snapshot. Provider and aggregate deadlines degrade late work to unknown behind a fixed process-wide daemon bound, so refresh cannot accumulate unbounded stuck workers or delay process exit. Documentation and generated fixtures point to catalogue discovery instead of becoming a second operation inventory.

## Result and recovery model

All application projections preserve `brain.command-result/1`:

- `ok` contains a typed result and may enumerate committed effects;
- `partial` contains the known committed effects and a typed error;
- `error` contains no result and declares either no effects or an unknown mutation outcome.

Unexpected execution loss is never replayed automatically, including observations and pre-effect drift. Every ordinary admitted invocation and stateful control records immutable intent and an independent execution/effect outcome in bounded, owned receipts. `invocation.read` resolves a durable reference for the same Brain, principal and context without deleting expired state; absence of a conclusive receipt never proves no effect. Stable exit categories and MCP error projection derive from the same structure.

## Dependency planes

Commands declare an ordered minimum dependency tier:

1. **bootstrap** — stdlib-safe discovery and recovery;
2. **portable** — portable Brain operations;
3. **managed** — operations requiring the managed runtime.

Tier, locality and providers are independent. Selected-Brain and machine-global locality do not imply a tier. Required providers block execution; optional providers can enrich an otherwise complete result. Adapters do not silently provision, hand off, elevate authority or switch the selected Brain.

## Semantic relationships and history

`_application/relationship/` and `_application/history/` expose typed selected-Brain
owners over the lower-level `_relationships/` context. The latter owns graph
records, endpoint continuity, local vocabulary, validation/purpose-owned policies,
projection and publication recovery; it does not own artefact lifecycle authority
or import application executors.

Shared source records use `_Relationships/<kind>/<sha256-of-id>.json`; vault-local predicate,
event-type and capture-policy definitions use `_Config/Relationships/`. Independent
logical identity and revisions are separate from physical packing. The local
`.brain/local/relationships.sqlite` adjacency/locator index is disposable. Current
assertions and selected history events are distinct record/query families; history
is not event-sourced authority for reconstructing current state.

Native parentage, workspace membership/relevance and status project as referenceable
occurrences from their existing owners. Materialising an occurrence records its
identity, not a competing authored structural claim. Native planners compose typed
reference maintenance, dependency dispositions and selected history under admission
coordination. A retired structural fact does not revive its old annotations if its
tuple later reappears.

Publication journals capture admitted inputs and deterministic event identities for
targeted repair. Completed or safely abandoned operations retain only a minimal
receipt, preventing completed recovery payloads from defeating explicit history
cleanup. Body-only edits and no-ops do not create semantic journals. Content,
history and projection can fail at different points and
must report partial effects honestly; the journal does not establish crash-atomic
multi-file commits. Cached queries disclose their projection-only freshness;
explicit checks verify bounded source revisions before positive policy standing.
Neither establishes a coherent whole-graph snapshot. Direct external edits receive
integrity checks without guaranteed events or reconstruction of unseen changes.

The [shipped relationship reference](../../src/brain-core/standards/semantic-relationships.md)
owns command roles, bounds, source layout, policy controls and user recovery.

## Configuration and generated state

Vault configuration merges:

1. `.brain-core/defaults/config.yaml`;
2. `.brain/config.yaml`;
3. `.brain/local/config.yaml` for permitted machine-local defaults.

The shared `vault` zone cannot be overridden locally. Malformed configuration and unknown profile tools fail closed.

`.brain/local/compiled-router.json`, lexical/semantic indexes, session mirrors, registries and other derived state are hash-validated caches. Human-readable config and content remain authoritative. Owners either rebuild stale state or return an explicit unavailable/error result; they do not silently serve known-stale data. Artefact creation and transitions share application-owned router/lexical reconciliation under the mutation lock; known maintenance failures after content effects are partial outcomes. Router admission, explicit checks and repair share content validation, and repair verifies its postcondition. Recorded warm-up status is labelled separately from current cache health.

## Security boundaries

Caller-supplied paths are resolved against explicit roots and checked for traversal, symlinks and protected namespaces before effects. Fixed-destination definition and attachment owners narrow authority rather than broadening general write permissions. Mutating selected-Brain commands share a vault-scoped cross-process lock.

Profile authority is derived from the application catalogue. Built-ins project exact cumulative reader, contributor and operator leaves. The 0.55.0 cutover migrates legacy profile names once; there is no runtime aggregate compatibility fallback.

The MCP proxy and replacement server exchange a strict command-interface header in legacy initialisation and modern discovery. Modern clients may omit discovery; the proxy performs it before forwarding their first request. Proxy-owned status and refresh controls remain available when the child is unavailable. Idle Core drift starts a candidate through the existing recovery worker; the previous child is retired only after negotiation succeeds. In-flight work makes refresh busy. No dispatched semantic call is replayed, including observations; uncertain outcomes use owned receipts. The separate `brain_proxy_restart` control preflights and replaces the installed proxy on POSIX while preserving stdio; it quiesces output, carries bounded unread input and starts fresh exceptional consent. Host replies are correlated to their originating child. See [DD-074](decisions/dd-074-proxy-owned-server-refresh.md) and [DD-075](decisions/dd-075-bounded-proxy-stdio-handoff.md).

Blocked startup uses that same transport and recovery worker. A launcher-safe
session leaf owns stable negotiation and bounded modern subscriptions before a
child exists. Explicit recovery rechecks the pinned target after external repair;
it cannot retarget an unresolved or changed binding. Preparation is asynchronous;
only the input owner performs final image handoff. Standing subscriptions survive
verified child/image replacement without becoming semantic in-flight work.
See [DD-079](decisions/dd-079-unified-proxy-lifecycle.md) for ownership, bounds and
host-rediscovery limitations.

Seamless Core refresh requires an unchanged managed runtime. The proxy checks
both its own and the child's interpreter against the canonical dependency
resolver before new application admission and child launches. Runtime drift
allows in-flight work to finish but blocks new calls with explicit MCP restart
guidance. Status reports the loaded and required runtime even when Core versions
match. POSIX restart preflights and execs the entire proxy into the required
interpreter; failed or unsupported handoff requires a host MCP restart. Private
protocol 5 gates older proxies during rollout. CLI invocations resolve their
runtime afresh and do not share this long-lived transport state.

## Installation and checked cutover

The remote foundations keep client transport in `brain_connection` and strict
hosted admission in `_command_interface/remote_authorisation.py`. Local and
remote wrappers share trusted application composition, including providers,
consent, owned receipts and result sessions. Remote composition requires a
retained verified service authority; it cannot inherit local default identity
or select caller-local maintenance/workspace ports. These internal foundations
include an integrated generated-CA private host and common client, with real TLS,
recovery and shutdown tests. Installed CLI/MCP clients now use typed immutable
profile references, verified client runtimes and the common connection owner.
Managed client lifecycle orchestration belongs in `cli/`; shared stdlib-safe
profile/reference/coordination leaves remain in `_bootstrap`. Known commands need
no remote discovery prerequisite. General launcher/mixed/job forwarding,
remote-aware native approval reconciliation, managed host setup and native Ubuntu
certification remain separate unfinished gates. See
[DD-093](decisions/dd-093-remote-connection-and-trusted-composition.md).

The Brain CLI is a small platform bootloader plus a versioned distribution. A fresh install writes a matching Brain Core, catalogue, launcher, CLI, proxy and installer set.

MCP integration intent and exact ownership are canonical records, separate from
observed client configuration. User records belong to the machine's OS user;
project/local records belong to the Brain. Shared planners compose workspace,
Brain and machine worksets without installing unselected clients. A bounded
migration feeds this canonical model; normal repair does not adopt legacy files.
The user route runs the checked absolute `brain mcp serve` bootloader using an
installation-owned base Python, then resolves the selected Core's own managed
runtime. No dependency provisioning or MCP registration healing occurs at startup.
MCP registration changes and CLI capability replacement share a machine lock.
Destructive maintenance rechecks persisted references, selected runtimes and
live use. See [DD-078](decisions/dd-078-registration-driven-mcp-lifecycle.md).

Upgrade preflights the complete vault registry of local Brains and classifies every local/remote/stale entry before mutation. Other local Brains affected by the machine-global CLI replacement require exact acknowledgement; stale exclusions are explicit. Brain Core and the CLI distribution commit inside one checked transaction. Failure either proves restoration of the old set or retains recovery material and reports uncertainty honestly.

The current CLI refuses application discovery against a pre-cutover Brain but retains launcher-owned discovery and recovery. Old direct Brain scripts remain available only as recovery material in the old installation; the new release does not ship public compatibility aliases.

## Agent bootstrap

`session.start` owns the canonical runtime bootstrap. Agents use these routes in order of available capability:

1. MCP `session_start` is the normal entry point.
2. CLI `brain session start --json` invokes the same selected-Brain command.
3. Supported direct scripts provide tool-backed access without the CLI; `command.py session start` requires an interpreter at the command's managed dependency tier.
4. If none of those tools can be used, `.brain-core/index.md` routes to `.brain/local/session.md` when present. This is a generated Markdown projection of the canonical bootstrap model, not an independently authored source.
5. With no usable tools or generated mirror, `.brain-core/md-bootstrap.md` routes through copied core instructions and authored `_Config/router.md` and taxonomy. This fallback works without code execution or compilation.

The shared CLI/MCP delivery boundary projects continuation coordinates as opaque versioned stateless tokens. Callers pass tokens unchanged; explicit request fields control navigation. Tokens are bound to the result/session using the existing credential, add no per-cursor persistence, and never replace ownership or current disclosure checks.

Complete every tool-backed `session.start` delivery page using `result.read` and `delivery.continuation` before ordinary work. Router and taxonomy are authoritative configuration inputs; routine agents discover them through the bootstrap's tool routes. The authored Markdown path exposes those inputs directly for manual discovery.

This runtime contract is distinct from the repository's [contributor bootstrap](../contributor/agents.md).

The workspace configuration record describes local CLI work and never substitutes server paths for the connecting agent's filesystem. Remote transport and gateway hosting are separate from this local command architecture.

Canonical workspace records are self-scoped roots, independent of structural
parentage. Content stores one primary membership; canonical workspace tags add
relevance without ownership. Creation selects explicit destination, then explicit
parent membership, then validated startup/global context before loading defaults.
Local policy applies only to the bound destination; explicit null parent
suppresses defaults. Cross-destination creation retains the source as relevance.
Discovery defaults to primary-plus-tag relevance, with explicit primary-only
matching; search is active-only and listing can enumerate archives. Historical
tags survive archive/deletion, while permitted rekeys update exact associations
across active and archived content. Hard ownership and registration guards remain
separate from these soft references. See
[DD-088](decisions/dd-088-workspace-destination-and-relevance.md) for the rationale
and [CLI contracts](../functional/cli.md#workspace-discovery-filters) for fields.


## Version policy

- incompatible MCP identity/request projection increments the interface epoch;
- breaking command input, result, stable-code or semantic changes increment that command version;
- result, catalogue, launcher and proxy shapes version independently;
- fingerprints validate one exact static catalogue and are not compatibility versions.

Local calls bind to installed versions rather than accepting caller-supplied command versions.

## Cross-references

- [Bounded contexts](bounded-contexts.md)
- [Security model](security.md)
- [Typed command application boundary](decisions/dd-061-typed-command-application-boundary.md)
- [MCP tools](../functional/mcp-tools.md)
- [CLI](../functional/cli.md)
- [Scripts](../functional/scripts.md)

Bootstrap and document delivery obey the 8,000-byte canonical envelope and
32,768-byte encoded tool-result budgets.
Bootstrap retains mandatory instructions and pages the canonical markdown mirror
when necessary; type definitions and core documents load on demand. Document
pages preserve source revision and Unicode content ranges; opaque delivery
continuations retain the selected navigation view.
