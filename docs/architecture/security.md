# Security Model

Brain-core applies a layered security model to all vault writes. The layers are:
path boundary enforcement, write-guard filtering, privilege-split profiles,
vault-scoped cross-process mutation serialization, and atomic writes.
Each layer is independent; all must pass for a write to succeed.

Configuration parsing accepts one leading UTF-8 byte-order mark before the
first YAML key. Without that tolerance, a marked `.brain/config.yaml` could
silently lose its `vault` section and fall back to template access settings,
including changing `request_policy: denied` to `allowed`. Other decode failures
are named `ConfigError` refusals with a path, diagnosis and manual conversion
remedy; commands cannot run with undecodable config. See
[DD-087](decisions/dd-087-text-files-brain-cannot-read.md).

---

## Path Boundary Model

[Managed host approvals](../functional/approvals.md) do not grant Brain credentials
or consent. Their machine-local receipts authorise exact policy edits only;
derived layout, symlink refusal, dependency checks and three-way comparison protect
unrelated settings. Tightening precedes target exposure and expansion follows
commit. Native overrides and workspace trust are never removed to make a projection
appear effective. Interrupted multi-file writes retain explicit recovery evidence.
Codex CLI approval management is blocked because native executable quoting can
bypass review matching even for space-free paths. MCP support is independent;
existing shell policy is preserved for explicit ownership-safe cleanup, not
silently declared safe. See the managed-approval support and recovery contract.

Content sources and destinations are admitted before their content is opened or
an effect starts. A router entry, derived index path or tool permission is not
filesystem authority. Vault-bound writers use
`resolve_and_check_bounds(path, bounds)`; fixed internal operations additionally
validate their owned directory chain and record type.

**What it does:**

1. Calls `os.realpath()` to resolve the full chain of symlinks to a canonical
   filesystem path.
2. Compares the resolved path against the `bounds` directory — the vault root for
   vault writes. (Intermediate body files are a separate path: they are staged in
   the system temp directory and bounds-checked against it, not the vault root.)
3. Appends `os.sep` before the prefix test so `/vault` never accidentally matches
   `/vault-other`.
4. Raises `ValueError` if the resolved path falls outside bounds, including in
   no-follow mode. `follow_symlinks=False` separately rejects a final symlink;
   it does not permit an ancestor alias to escape the canonical boundary.

**Why it matters:** An agent-supplied path such as `../../etc/passwd` or a symlink
pointing outside the vault would otherwise silently escape the vault tree. Resolving
symlinks before any path test closes that escape route.

The bounds check precedes directory creation, callbacks and temporary writes in
`safe_write()`. Use the returned canonical path rather than reopening the
unchecked spelling. This is path-based protection against unsafe static layouts,
not descriptor-level confinement against hostile concurrent filesystem changes.
Canonical aliases above the selected root remain supported.

### Operation-specific file authority

| Operation | Authority before content access or effects |
|---|---|
| Public content reads, search snippets and content ingestion | Final canonical public namespace, after key/basename/extension resolution; private dot paths and canonical archive components are excluded; explicit public Core resources remain readable |
| Archive-aware owners | Separate canonical archive scope, including supported legacy locations; an archive-looking spelling alone is insufficient |
| Named resources and document edits | Existing named selection plus canonical source admission; readable Core content does not grant Core write access |
| Ordinary artefact writes | Canonical content destination policy through the artefact writer; public readability alone is not edit authority |
| Lock, staging and temporary cleanup | Fixed owned directory components and regular record endpoints, with owner-specific names and lifecycle; no redirection, even within the vault |
| Configuration, receipts and installation metadata | Existing explicit internal capabilities; public-content rules do not apply to every low-level byte read |
| Caller-local file import | Explicit local import authority; modern MCP content inputs do not accept arbitrary server filesystem paths |

Directory/record validation is launcher-safe in `_bootstrap/owned_paths.py`.
It does not impose private ownership/mode rules on ordinary workspace directories;
the stronger private-file owner keeps its own contract. Fixed mutation locks also
reject multiply linked records before permission or content changes. Generic
locks retain their separate defaults, contention and owner-lifetime semantics.

Unsafe internal layouts produce content-safe, non-retryable refusals rather than
busy/retry guidance or automatic repair. Preparation performs no cleanup.
Post-commit staging cleanup failures remain warnings on the committed mutation;
other partial/uncertain effects retain their existing receipts. Read-only scans
must report excluded unsafe candidates as degraded coverage, not a clean complete
inventory. Mutation worksets requiring complete reference inspection refuse before
effects instead of silently skipping candidates.

### Derived content and recovery

Router, lexical and semantic producer-version checks apply before cached content,
tokens or vectors are used, including resident snapshots and reuse paths. Old
content cannot become trusted through a metadata-only version update. Live list
page revisions include current command semantics, so an unchanged dataset cannot
revive a pre-change cached projection.

Reader commands never acquire maintenance authority to repair stale assets.
Recovery uses existing `runtime.refresh-router`, `retrieval.refresh-lexical` and
`retrieval.rebuild-semantic` commands with their current permissions and admission.
Lexical use remains independent of optional semantic provisioning; explicit
semantic/hybrid requests retain their existing unavailable-state behaviour.
Historical owner-bound retained output is not automatically purged or replayed,
and this policy cannot erase information already disclosed.

### Root README

An optional exact root `README.md` is ordinary infrastructure, not an artefact or
a generated Core file. Read it with `vault.read-file`; edit it with existing
document commands using `resource: file`, `reference: README.md` and its read
revision. No other generic file target is admitted. These edits do not attach
artefact identity, workspace defaults or lifecycle behaviour. The same canonical
source/destination guards apply; README support is not arbitrary host file access.

See: [DD-031: Path security model](decisions/dd-031-path-security-model.md)

---

## Write Guards

After bounds checking, `check_write_allowed(rel_path)` and
`check_not_in_brain_core(path, vault_root)` filter which vault locations are writable.

Naming patterns are filenames, not paths. The shared taxonomy parser rejects
literal `/` and `\` separators, dot traversal segments and Windows drive prefixes
in both simple patterns and advanced rule tables. `type.create` and
`type.replace` use that parser before writing their definition bundle. Rendering
applies the same validation to cached contracts; title and field substitutions
continue to be sanitised independently. Dots within filenames, such as version
numbers, remain valid.

The purpose-specific `safe_write_artefact()` entry point requires vault bounds
and applies `check_artefact_write_allowed()` to the fully resolved,
vault-relative destination before creating directories or temporary files.
Creation, shaping outputs, and backlink repairs use this entry point. Document,
lifecycle, and repair updates use `safe_write_active_or_archived_artefact()`, which selects
the ordinary writer or the narrower `safe_write_archived_artefact()` capability
from the existing artefact's lexical scope. The shared move engine applies the
ordinary content policy to resolved destinations and verifies that source
resolution stays in its requested filesystem scope during preflight and again
before any backlink rewrite or move. These final checks also block traversal or
symlinks into protected folders when naming validation is bypassed.
Internal and configuration writers retain their operation-specific destinations;
the general atomic kernel alone provides bounds and atomicity, not authorisation.

### Dot-prefix rejection

Any top-level folder whose name starts with `.` is unconditionally blocked:

- `.obsidian/` — Obsidian application config
- `.brain-core/` — the running brain-core scripts
- `.brain/` — vault-zone config and indexes
- Any other dot-prefixed system directory

This is a default-deny rule: new dot-prefixed directories are automatically protected
without requiring a blocklist update.

### Underscore-folder allowlist

Top-level folders starting with `_` are blocked unless they appear in the explicit
allowlist `{_Temporal, _Config}`:

| Folder | Status | Reason |
|---|---|---|
| `_Archive/` | **blocked** | Managed via `archive` action only |
| `_Assets/` | **blocked generally** | Only `attachment.upload` may create files in a validated scope beneath `_Assets/Attachments/` |
| `_Plugins/` | **blocked** | Plugin data, not agent-written content |
| `_Workspaces/` | **blocked** | Workspace config, not agent-written content |
| `_Temporal/` | **allowed** | User-facing temporary/in-progress artefacts |
| `_Config/` | **configuration operations only** | Definition and named-resource owners may write; ordinary artefact destinations are blocked |

The model is additive: any new underscore-prefixed directory is blocked by default and
must be explicitly added to `_WRITE_ALLOWED_UNDERSCORE` in `_common/_filesystem.py` to become
writable.

Attachment upload is an operation-specific capability, not an allowlist entry.
Brain requires either a resolvable canonical living artefact key or a bare
validated standalone folder key, then constructs
`_Assets/Attachments/<scope>/<filename>` itself. It accepts no destination path,
rejects symlinks throughout the derived namespace, bounds-checks the target,
and uses the same atomic byte-write kernel. General create/edit access to
`_Assets/` and all writes to `_Assets/Generated/` remain blocked. See
[DD-059](decisions/dd-059-attachment-upload-boundary.md).

### Brain-core belt-and-suspenders

`check_not_in_brain_core(path, vault_root)` is an explicit final check that the
resolved path does not fall inside `.brain-core/`. This is belt-and-suspenders:
`check_write_allowed` already blocks `.brain-core` via the dot-prefix rule, but the
explicit check ensures correctness even if paths are constructed with unusual joining.

See: [DD-031: Path security model](decisions/dd-031-path-security-model.md)

---

## Privilege Split

Five cumulative built-in profiles define what each agent can do:

| Profile | Allowed tools |
|---|---|
| `reader` | Observe and discover; inspect and request authorisation within its permissions |
| `contributor` | Reader permissions plus ordinary content creation, editing and lifecycle work |
| `maintainer` | Contributor permissions plus definition, plugin and derived-index maintenance |
| `operator` | Maintainer permissions plus workspace registration and runtime operations |
| `administrator` | Operator permissions plus irreversible artefact deletion |

Profiles are defined in `defaults/config.yaml` under `vault.profiles` and can be
extended or replaced in `.brain/config.yaml`. The default profile when no key is
supplied is `operator` for single-operator local vaults.

**Per-command enforcement:** Credential permissions define the enduring maximum. Current authorisation is checked separately before dynamic resolution and again at guarded operation entry. New configurations initially authorise normal content work within that maximum; explicit read-only or exact command settings can narrow it. Exceptional operations require an explicit `access.request` through the caller's harness. Unknown identities, malformed policy and requests above the maximum fail closed. Custom profiles are preserved, including missing controls; configuration inspection identifies conflicts without widening permissions.

**Design intent:** A read-only summariser gets `reader`; an agent working normally
with content gets `contributor`; a Brain custodian gets `maintainer`; an agent managing
workspace/runtime operations gets `operator`; and only a principal trusted with
irreversible deletion gets `administrator`. The profiles live in the vault zone of
config, so they are shared across all machines and cannot be overridden locally.

See: [DD-033: Operator profiles](decisions/dd-033-operator-profiles.md)

### Authorisation and permission boundaries

`access.request` is a distinct tool so a harness can require manual approval for it or allow automatic execution. Brain does not assert that a human clicked approval. A request authorises one reviewed prepared operation or one exact command within the credential's existing permissions. Brain policy may deny requests entirely. There is no approval queue, timer, renewal or silent request-and-retry path.

Consent belongs to one Brain, principal and private MCP instance or explicit CLI job. The proxy retains its owner across compatible child replacement; a fresh proxy starts without exceptional consent. A job authenticates once, passes a private inherited channel, and closes admission when its root program ends. Children must explicitly preserve that descriptor across subprocess APIs that close inherited descriptors. No environment token or public context identifier substitutes for the channel. Pinned operator registration removal or rotation revokes the owner; current configuration is checked on subsequent use.

Permission changes, initial-policy changes and command/interface changes invalidate existing consent irreversibly. Restoring the old configuration cannot reactivate an observed invalidated grant. Permissions are changed only through the CLI-owned `permission.set-profile`, by an authenticated administrator, with revision-checked preview and audited update. It changes an existing registered operator's profile; it cannot change the anonymous default principal or invent access to a remote Brain.

MCP registers commands within current permissions. `command.list` and `command.describe` also disclose static metadata for above-permission commands without probing providers or resources. Current authorisation does not change tool registration; cached definitions never grant authority. Permission changes require fresh discovery/reconnection where the host caches registrations.

Legacy explicit initial-profile settings are preserved during migration. An old external-approval policy becomes `request_policy: migration_required` until an administrator deliberately selects the new policy. Unsupported legacy access settings are rejected, and custom-profile conflicts are reported for inspection.

---

## Operator Authentication

MCP accepts `BRAIN_OPERATOR_KEY` as trusted server configuration and CLI accepts
`--operator-key` as adapter input. Neither value is a semantic request field.
`authenticate_operator()` in `config.py`:

1. Hashes the supplied key with SHA-256, formatted as `sha256:<hexdigest>`.
2. Compares the hash against `vault.operators[]` entries in config.
3. Returns `(profile_name, operator_id)` on match; raises `ValueError` on mismatch.
4. If no key is supplied, returns the configured default profile with no operator id.

**Local key generation:** The `generate_key.py` script wraps `hash_key()` for operators who
need to create and register a new key. It prints the plaintext key (shown once, to be
passed to the agent) and the `sha256:` hash (to be stored in config). No plaintext
keys are stored in the Brain operator registration.

**Operator registration example (config):**

```yaml
vault:
  operators:
    - id: my-agent
      auth:
        type: key
        hash: "sha256:<hexdigest>"
      profile: contributor
```

SHA-256 hashing means a compromised config file does not expose raw keys.

See: [DD-033: Operator profiles](decisions/dd-033-operator-profiles.md)

### Remote connection and composition foundations

The development connection layer uses explicit 32-byte remote credentials,
separate from friendly local keys. Public profiles contain endpoint/resource
identity and TLS trust only; private client credential files use canonical
ownership/mode/no-follow checks. Scoped CA contexts and system trust ignore
ambient CA/proxy overrides, reject redirects and never replay an interrupted
invocation. A detected service-identity mismatch invalidates that connection.

The shared protocol codec accepts bounded, unambiguous UTF-8 JSON and closed
control frames. Authenticated routes carry a credential-surface audience hint;
only credential verification establishes the surface used for admission. Live
routes require the owner selector and proof together. Recovery STATUS also
requires its separate original-owner selector and recovery proof. No request
field supplies a principal or profile.

Acceptance is a complete sequence, server invocation ID and request-digest tuple.
The digest binds the actual command contract, arguments, dry run and invocation
transport controls. An unknown response echoing a lookup selector establishes no
acceptance. Result frames preserve the canonical application projection, its
actual adapter flags and concise text, including withheld output after disclosure
ends. A successful navigation command can carry an originating error envelope.
Known pre-dispatch refusals use closed codes and fixed local diagnostics; a
refusal now cannot settle an earlier lost invocation response or permit replay.

Private client recovery records retain original-owner scope, recovery proof,
known holder and per-attempt command/digest evidence. Accepted server locators
are create-once and must match the exact stored intent. They contain no live
proof, bearer, request body, outcome or consent snapshot; reopening storage
restores no live owner or sequence allocator. Explicit selection checks resource
and surface. Original key/profile fingerprints are provenance, allowing a
legitimately reissued current credential to recover the same old namespace under
the server's current checks. Local storage bounds records and bytes; publication
uses the existing private-file and cross-process-lock owners. Only explicit
validated forgetting removes an owner family, preserving unrelated records and
charging abandoned stages. The eventual client must complete these writes before
sending effects; the storage primitive alone cannot enforce network ordering.

The shared live client publishes its owner recovery record and each exact intent
before business transport. Only a verified complete acceptance tuple, durably
correlated with that intent, advances its live sequence. Selector-only unknown,
malformed responses and later STATUS refusals preserve uncertainty. A fresh
client always creates a fresh approval owner; an explicitly selected old record
can supply read-only recovery under the current credential. Result navigation
preserves the requested adapter's flags and leaves origin validation to the
canonical CLI/MCP adapter boundary.

One normal operation and at most two control tasks remain strongly owned through
foreground cancellation, including private publication. Disposal stops admission
and joins all three possible tasks before closing the pool; it cannot return
while a control still changes private acceptance state. A third control fails
without queueing. Transport disposal does not implicitly CLOSE a server owner;
the adapter's orderly-exit path separately requests close and reports real drain
state. Neither cleanup nor a successful lookup certifies an original outcome or
authorises replay.

Private hosted composition requires a verified registered identity and explicit
current profile even for reads. A server-issued MCP/CLI ceiling, canonical
projection, supported locality and current Brain permissions jointly constrain
both ordinary calls and nested consent targets. The strict remote wrapper uses
the same application/consent/receipt/result owners as local tooling; remote
requests cannot supply their principal, profile, root or local maintenance ports.
Retain one bound authority per logical owner across channel replacement, checking
revocation/current grants at effects and disclosure. New client owners and full
service restarts start fresh exceptional approvals.

The private remote owner registry retains separate live/recovery proof verifiers
using the same canonical secret encoding as credentials. Current bearer scope
must still match the owner. Observed rejection of its pinned authority is
terminal; an unrelated wrong bearer cannot revoke it. Global owner bookkeeping
does not hold its lock during credential/configuration I/O. Close drains real
reservations, and incomplete private-pin cleanup remains explicit and bounded.

CLI owner OPEN selects its holder through the canonical CLI-job selection path,
without invoking `session.start` or discovery or granting extra permissions.
A new holder is returned once; an existing supplied holder is authenticated and
not re-exported. The client must persist that private state before retained work.
MCP owner OPEN keeps ordinary explicit result-session behaviour. Only a proven
new-allocation capacity/busy refusal may leave an owner available for
storage-optional diagnostics; invalid supplied holders and unsafe or corrupt
storage fail closed.

Result issuance keeps custody of its own unpublished allocation across directory
creation and accounting finalisation. Setup rollback accepts no caller path or
namespace selector and refuses a namespace with source tickets. Supplied,
inherited and concurrent-winning namespaces are preserved. Failed cleanup keeps
its exact private endpoints and lifecycle quota; charged orphan bytes do not
count as completed cleanup. Ordinary explicit result revocation retains its
existing contract.

Receipt-only context composition can omit result storage for holderless STATUS,
but it is not a complete disclosure workflow. The host must capture the canonical
`result_delivery_stamp("invocation.read")` before lookup and pass that opening
stamp to `check_result_delivery` after lookup, before serializing or emitting any
receipt data. This checks current authority and generation stability even when
permissions were changed and restored during the read. Existing-holder lookup
uses ordinary authenticated result delivery and paging. The host STATUS route
binds only the verified original receipt reader in the private coordinator;
production host and client setup remain separate integration gates.

An auxiliary private SQLite journal records accepted invocation selectors and
sequence high-water marks atomically before dispatch. It stores no request or
result bodies and grants no permission. Recovery proof selects only the original
receipt namespace; the eventual service adapter must separately admit current
permissions and canonical disclosure. Canonical receipts own outcomes. An
accepted mapping without a final receipt remains unknown and cannot authorise
replay, including after expiry pruning or service restart.

Authenticated duplicate inspection can pin owner metadata without taking its
effectful slot or exposing a composer. Read-only journal lookup repeats the same
binding, expiry and high-water rules as acceptance; an admissible next-sequence
observation is not acceptance or permission to replay. Receipt disclosure still
requires a separate fixed control reservation and the canonical opening/closing
stamp checks. The host observes lifecycle state after releasing real work to
close late-created journal metadata; that observation is neither authentication
nor an atomic acceptance fence.

The private service admits bounded real workers and retains their owner and
quota until both worker and receiver finish. Canonical composition, invocation
and final projection remain serial per Brain. A separately bounded control lane
admits fixed STATUS and lifecycle operations. A thin pinned Uvicorn/h11 guard
bounds raw headers and preserves one absolute header/body deadline; the ASGI
receiver bounds cumulative body bytes before complete decoding and admission.
Native h11 still parses body framing and trailers. Raw duplicate framing and
obsolete folds refuse before h11 can normalise away that evidence. These bounds
do not certify raw TCP/TLS socket counts or a domain execution deadline.

An unmapped receiver timeout signals pending cancellation without releasing its
receiver quota before sending completes. Acceptance can race that signal, so the
response still cannot establish no effects. Accepted workers drain after a sent
acceptance frame, disconnect or close. Attached pre-acceptance shutdown returns a
fixed unavailable refusal; detached receiver state does not escape as an HTTP 500.

Ownerless CLI list/reclaim works at owner capacity with a current registered CLI
credential and explicit profile. Own scope spans that principal's lifetimes;
other principals require the existing registered-administrator predicate.
Reclaim uses actual drain/cleanup rather than the target's lost or revoked proof.
Failed cleanup remains charged. Inventory discloses bounded lifecycle metadata
only, and current authority is rechecked after the snapshot. These controls
allocate no temporary consent owner and expose no arbitrary command bypass.

Generated certificates use a private per-service Ed25519 CA and separate leaf
key, with only operator-confirmed DNS/IP SANs. Authority and leaf generations are
create-once; renewal stages a new pair under the pinned CA and leaves the old
pair unchanged. Ordinary loading validates constraints, keys, names and expiry
without reading the CA signer. Health derives renewal/replacement dates from
immutable certificates. Selecting a staged generation remains a controlled
host/setup operation, requiring fresh consent after a full restart.

The private host binds configuration to the Brain's canonical path and filesystem
identity and holds an exclusive process lock through real network, worker,
receiver and native owner drain. Its scoped TLS context requires TLS 1.2+, and
Host/Origin must match the configured HTTPS authority before body or domain
admission. Shutdown closes late protocols and awaits native listener closure
even when Uvicorn's graceful wait expires; pending TLS handshakes cannot outlive
claimed cleanup. Hosting requires Python 3.12.1+ for those native wait semantics.
Idle-owner cleanup makes progress without artificial inter-owner waits. Unknown
or undrained generation state is preserved and startup refuses it. Explicit local
reconciliation requires matching managed-unit identity, a stopped original
process and an empty recursive cgroup before closing old-generation admission
and quarantining exact known state. It never restores consent or turns unknown
operation outcomes into success or no effects.

After current owner, command and contract admission, INVOKE may perform one
bounded expired-journal cleanup per minute, at most 256 items. Its actual worker
owns this maintenance through shutdown. The retained-owner snapshot is taken
inside the SQLite write fence, preserving live/closing high-water state even
against another journal instance. No owner mutex spans SQLite I/O. Controls do
not initiate cleanup; failures stop that request before acceptance/effects.
Expired backlog can temporarily consume capacity, and unexpired recovery
evidence is never evicted to make a new invocation succeed.

Installed CLI/MCP selection now pins a typed profile reference and complete
fingerprint through a verified managed handoff before credential use. The two
surfaces use separate private slots. Known commands need no discovery grant;
transport uncertainty never fabricates an application result or triggers replay.
Client import/check/remove has explicit private-file and owner-cleanup boundaries;
managed-approval transitions without remote-aware reconciliation refuse. Local
host administration uses current registered-administrator authority, private
files and revision-bound previews. The isolated protected root entry changes only
the exact owned system unit; selected Brain code runs as its non-root account.
Certificate selection requires actual drain, and readiness requires actual TLS,
permitted-read, denial and closure evidence. Wider parity and native Ubuntu
acceptance remain pending. See [Remote Brains](../user/remote-brains.md) and
[DD-093](decisions/dd-093-remote-connection-and-trusted-composition.md).

---

## Safe Write Pattern

Vault writes use a shared atomic-write kernel exposed through
`safe_write(path, content, *, bounds, ...)` and
`safe_write_via(path, writer, *, bounds, ...)`, which implements the
tmp-fsync-rename pattern:

1. **Bounds check** — `resolve_and_check_bounds()` runs first; no I/O begins for
   out-of-bounds paths.
2. **Artefact write policy** — Purpose-specific artefact writers check the
   canonical relative destination against protected-folder rules, including
   `_Config/` rejection.
3. **Write to a unique sibling temp file** — Content is written to a fresh
   `mkstemp()` path in the same directory as the target. Keeping the temp file on
   the same filesystem guarantees that `os.replace()` is a single `rename(2)`
   syscall — atomic on POSIX.
4. **`f.flush()` + `os.fsync(f.fileno())`** — Flushes the OS page cache to stable
   storage before the rename, so a crash after the rename cannot produce an empty file.
5. **`os.replace(tmp, target)`** — Atomically replaces the target. The old content
   remains intact until the rename completes. If the rename fails, the original file
   is untouched.
6. **Cleanup on any exception** — A `BaseException` handler unlinks the tmp file if
   any step fails, preventing orphan temp files in the vault.

**Unique temp names:** Because each call gets its own sibling temp path, two
threads in the same process no longer collide on a shared temp filename when they
target the same file.

The same sibling-tempfile pattern is used directly in self-contained upgrade
and historical migration paths so those paths stay atomic without depending on
`_common` during early upgrade flows.

The new `repair.py` bootstrap path is deliberately narrower: it repairs or
creates the central managed runtime at `~/.brain/venvs/py<X.Y>-<sha16>/` and
then hands off into that runtime for packageful work. Brain installs its
dependencies into that shared local runtime, never into the user's wider
Python environment. The role-named interpreter links that name Brain processes
(`bin/brain-mcp-python`, `bin/brain-cli-python`) also live only inside that
managed venv: they link to its base interpreter, are published only by
lifecycle commands after a probe confirms canonical identity, and are never
written into a vault or the user's Python installation. Current-vault repair
scopes such as `registry` are scoped
to machine-local files under the vault (`.brain/local/...`) and do not
broaden into user-home config or cross-vault registries by default. See
[DD-048: Central managed runtime](decisions/dd-048-central-managed-runtime.md).

Durable command outcomes are a separate fixed internal write capability under
`.brain/local/command-outcomes/`. Callers supply an opaque invocation ID, never
a path: the store hashes it to a fixed hexadecimal filename. It refuses
symlinked directory components and non-regular records, bounds atomic writes to
the selected Brain, serialises cross-process updates, and retains only command
identity, outcome state, timestamp and compact effect references. Request
bodies, credentials and provider values are not representable in the receipt
schema. A privacy-minimal compact index maps only hashed receipt filenames to
timestamps, so ordinary writes do not inventory every durable record. Index
publication is atomic, its endpoint must be a regular non-symlink file, and a
missing or malformed index is rebuilt from the authoritative receipt files;
explicit maintenance remains the full-inventory repair path. Proven no-effect
results are not persisted.

The DD-073 internal receipt foundation uses a separate owned namespace until
public cutover. Each invocation has immutable admission intent and a separate
immutable final outcome, retained as one unit in a globally bounded index.
Ownership includes Brain, authenticated principal and MCP/job context;
standalone CLI recovery has a separate Brain/principal namespace. Legacy
receipts cannot confer ownership. Intent precedes final guarded admission, and
failure to persist it prevents entry. Missing final outcomes remain unknown;
they never refund entered consent. Execution state is independent of effects:
an observation can succeed or become uncertain without mutating content.
Bodies, credentials and prepared review text are excluded from durable records.

The private owner channel is an inherited OS capability, not a public context
identifier or environment token. Entry points remove its locator and mark its
descriptor non-inheritable before executing providers; trusted CLI handoffs
forward it explicitly. Each replacement MCP child receives a fresh stream to
the same proxy-owned state. Closing the proxy or CLI job ends admission even
when descendants survive. A failed established channel never becomes a new
standalone context or permission to retry an uncertain invocation.

The opt-in direct Unix MCP transport verifies the local user at both ends of a
private socket. It passes the same proxy-owned capability as a live descriptor.
The sender holds its copy until the runtime validates the native owner greeting
and confirms custody. Canonical owner authentication controls seeding and resume
before MCP becomes ready. The runtime keeps each context exclusive until its
previous session's accepted work has settled, even after the proxy closes the
socket. Other owner sessions can continue and the proxy recovers uncertain work
through the existing receipt path.

`invocation.read` is a strictly non-mutating lookup. Missing receipt storage
returns no receipt without creating directories or lock files; expired records
are logically absent without deletion. Atomic publication lets readers avoid a
cross-process write lock, while receipt writes and explicit maintenance retain
serialised retention cleanup.

### Retained result security

Retained bodies live separately from privacy-minimal receipts, under private
`.brain/local/results/` storage outside synced content. The namespace is bound
to Brain/root, authenticated principal and a distinct result-session owner;
slots are per canonical originating command. Latest means admission order, so
a late completion cannot replace newer output. There is no time expiry or
account-wide fallback. Superseded IDs cannot alias replacement output. Storage
ceilings (256 MiB per result, 1 GiB per owner, 4 GiB per Brain by default) bound
capacity, including metadata/staging; they do not impose page-count limits.
Explicit `result.clear` clears only the caller's verified namespace and keeps
its credential, source files, independent receipts and other owners' output.
It is a Reader control available through MCP, CLI, script and composed Python
contexts. MCP `result_clear` requires an existing `brain_session` proof, outside
the empty domain request; it never creates a namespace for cleanup. Deliberate
cleanup provides capacity recovery without transferring a holder credential
between transports.

`result.read` can select exactly one result ID or originating invocation ID.
Invocation lookup reads only bounded slot metadata inside the authenticated
holder namespace; it cannot enumerate another namespace or substitute a newer
invocation. The existing disclosure checks still govern the concrete result.
Missing, pending, cleared, superseded or ambiguous output remains unavailable,
independently of durable outcome receipts. Recovery neither replays source work
nor restores an ended exceptional-consent owner.

The server issues an opaque holder credential once, keeping only its digest
in the result registry. MCP delivers it separately as
`result_session.credential`; the reserved `brain_session` adapter argument
selects/resumes the namespace and is stripped before domain dispatch and
operation preparation. Explicit `"new"` is accepted only for `session.start`.
An omitted credential opens an ephemeral context, not a principal-shared slot.
Distinct agents must use distinct sessions. The one-time issuance is excluded
from retained business-result bodies, request digests, receipts and operational
logs; losing it does not permit recovery by result ID or account identity.
A model-visible argument or issuance is visible to that model/host history;
this does not promise universal host redaction. A copied complete credential
selects the same namespace: the boundary is logical-agent isolation, not hostile
same-OS-user process or filesystem attestation.

CLI/direct scripts keep the caller credential in a private owned regular file
selected by `--result-session-file`. Standalone automatic issuance reports a
new private client-file path for explicit reuse. Managed CLI jobs share their
private result credential through the inherited owner channel; conflicting
explicit contexts fail closed. Neither the file nor its credential confers
permissions, renews consent, impersonates the original consent owner or admits
a source mutation. Without explicit result-session selection, diagnostic
`runtime.status` and `runtime.read-environment` skip retention and result-cache
write attempts. Public result IDs are selectors, not credentials. Relocated
or replaced Brain/root bindings and foreign principals fail closed.

Delivery continuations are opaque versioned stateless navigation tokens, with
no per-cursor files. Their MAC binds coordinates to the result ID and result
session using a key derived from the existing session credential. This detects
mixed-up or altered tokens; it is neither disclosure authority nor proof of
exclusive server issuance: a credential holder can construct tokens. Independent
result ownership and current permission checks remain authoritative.

Every page, detail and literal search validates ownership and current
permission/disclosure authority before emitting output. Eligible exceptional
output carries a narrow delivery entitlement bound to that result, result
session and original consent-owner generation. Spending one-shot execution
consent does not prevent subsequent delivery, but owner end, revocation or
incompatible authority change ends the entitlement. Stored bytes and a resume
credential cannot recreate it. Delivery never authorises another result or
source execution. Dynamic query refresh separately requires current source-query
authority. Secret-bearing output requires domain-owned retention eligibility;
generic delivery is not blanket permission to retain credentials or secret bodies.
The domain entry declares `retain_output` and `output_owner_bound`. Consent
inspection/preparation replies are owner-bound; grant/revocation replies opt out.
Without an explicit result-session selector, those non-retained controls do not
open the optional cache; cache capacity cannot block revocation.
Ordinary bootstrap and command discovery can resume through a new process with
the same private result credential and current permissions. Their result session
does not preserve exceptional execution consent.

Result retention follows source outcome finalisation. Failed retention/final
encoding preserves execution status and committed effects with unavailable
delivery; it must never cause mutation replay. MCP final guards measure an
8,000-byte canonical UTF-8 envelope and a 32,768-byte encoded tool-result value,
including duplication and notices, excluding JSON-RPC correlation. They do not
slice JSON, discard mandatory bootstrap guidance, or weaken complete consent
review admission. Generic continuation must be consumed before semantic payload
or owner-cursor handling. These encoding contracts are not evidence of a native
host upgrade or refreshed host tool inventory.

Operational diagnostics are another fixed internal write capability, under
`.brain/local/diagnostics/` (0700 directory, 0600 files, per-family sidecar
locks). The stream is content-free by construction: its record schema has no
message field, rejects unknown events/fields, projects protocol methods into a
closed vocabulary, and reduces errors to a closed class vocabulary plus the
exception type name — request bodies, vault content, paths and exception text
are unrepresentable. Directory components reject symlinks; lock and log
endpoints use no-follow, same-regular-file verification before append,
truncation or export.
Callers pass typed records, never paths; storage is hard-capped per family by
rotation; writers never block or unwind a command. The only content-bearing
surface is the opt-in `BRAIN_LOG_BODIES` wire capture, which is confined to
its own `debug-bodies.log` family and flagged on the operational stream. See
[DD-067](decisions/dd-067-operational-diagnostics-logging.md) and
[Diagnostics](../functional/diagnostics.md).

Proxy lifecycle controls accept no target, executable, environment or permission
arguments. They observe or refresh only the selected Brain's installed child
server, outside the application command catalogue. Refresh is refused while
requests are in flight; candidate validation precedes retirement of the old
child. It preserves the same proxy owner and does not renew or add consent.
`brain_proxy_restart` replaces only the selected Brain's installed proxy in its
canonically resolved managed interpreter on POSIX, preserving
stdio through a bounded private descriptor. Its state excludes credentials,
consent and owner channels; existing trusted launch authentication stays in the
private process environment. It preflights public protocol continuity, quiesces
output and retires the old owner before replacement. Exceptional consent resets
even though PID and stdio persist. Bounded cleanup failure ends state/channels
and explicitly reports pending private-directory cleanup. Proxy replacement and
release installation remain separate operations. A transport
refresh response never claims an application receipt or authorises replay.

These same boundaries apply to reachable blocked startup. An unresolved target
cannot become a different Brain through retry; known target selection is
revalidated before publication and handoff. Candidate cancellation/EOF prevents
late publication. Modern subscriptions are bounded transport state, not semantic
requests or grants; only events from the current child/private stream are routed
to active host stream generations. Their private handoff state contains filters
and request identifiers, never exceptional consent. No recovery path edits
MCP registration or client approval policy. See [DD-079](decisions/dd-079-unified-proxy-lifecycle.md).

The MCP proxy/server protocol marker is a local compatibility assertion, not an
authentication credential. The long-lived proxy sets it only in the child
environment; a replacement server with a missing, malformed or incompatible
marker completes initialisation but refuses every tool call before lookup or
effects. Proxy 0.6.0 then validates the catalogue-derived interface header and
owns the invocation identifier inserted into forwarded call metadata. Caller
metadata cannot replace that identifier at the proxy boundary. After unexpected
semantic call loss the proxy queries only the fixed `invocation.read` command and
validates the returned reference, command identity/version, state, timestamp
and bounded effect records before reporting a known outcome. Any absent or
contradictory fact remains non-retryable and outcome-unknown; the proxy never
uses receipt absence as proof of no effect and never replays the command.

The staged direct `command.py` adapter keeps semantic request data separate
from trusted locality. `--vault` must resolve to a regular installed Brain with
non-symlinked Brain Core identity files. `--workspace` is accepted as invocation
context only after the existing read-only binding resolver proves that exact
workspace belongs to the selected Brain; request JSON cannot inject a caller
filesystem path. Profile authentication and granular allow-list evaluation run
before command execution. The adapter probes capabilities but never provisions
dependencies, changes runtimes or hands execution to another process.

Canonical orphan-runtime pruning is launcher-owned and fail-closed. It includes
the current Brain from trusted launcher context, compares derived machine state
without rewriting it, and removes only runtimes classified as unselected with a
successful live-process scan. A recursive-deletion error is outcome-unknown
rather than a retryable no-effect failure because part of the directory may
already be gone.

Canonical legacy Brain migration is also launcher-owned and requires the
machine-local caller-filesystem provider. It passes a typed selector to
read-only machine discovery, delegates repair only through version-matched
target-Brain processes and removes the legacy runtime only after repair and
live-process checks succeed. A child spawn failure proves no effect; timeout,
invalid child output or recursive-delete failure is outcome-unknown. A
child-reported partial result is retained as known partial with the affected
repair scope receipted.

Canonical managed-runtime repair is a bootstrap-tier launcher operation over a
Brain selected through trusted context. It does not accept a host path as
semantic request data and does not hand off into the managed runtime. An
existing unusable runtime is not automatically deleted or replaced because it
may still be live. Runtime creation or dependency-sync interruption is
outcome-unknown; a completed dependency mutation followed by failed verification
is known partial at the managed-runtime scope.

Client skill adapters are an explicit global or canonically resolved project
exception to ordinary vault write bounds. `skill.expose` writes only the named
skill beneath the selected client's `.claude/skills/` or `.codex/skills/`
directory. It
uses atomic writes with the skill directory as the bound, refuses symlinked
targets, and records an expected content hash in a Brain ownership marker.
Unmanaged or modified content is preserved; `--replace` archives an unmanaged
directory under the client-root `.brain-skill-backups/` directory before
installing, keeping executable skill discovery separate from recoverable data.
The backup root is also symlink-refused, and removal applies only to an
unmodified managed adapter. Vault upgrades never mutate these client-global
locations implicitly. See [DD-058](decisions/dd-058-active-brain-skill-adapters.md)
and [DD-068](decisions/dd-068-git-backed-skill-sources-and-managed-exposure.md).
The canonical launcher owner receives the home directory as trusted context,
not request data, and preflights every selected client through a no-write path
before applying the first change. Dry-run therefore exercises the real
ownership and destination checks without creating client directories.

Git-backed skill acquisition fetches into a temporary repository and extracts a
bounded `git archive`. It never checks out repository content, runs hooks, or
invokes configured checkout filters. Package validation rejects links and
special files, traversal and case-folding collisions, missing or mismatched root
metadata, and over-limit trees before installation.

The application boundary accepts only closed HTTPS, SSH URL, or SCP-style SSH
repository grammars and safe literal refs. HTTPS remotes cannot contain user
information; SSH identities use a bounded safe-character grammar. The boundary
rejects malformed authority escapes before Git invocation, along with local
paths, `file://` and Git remote-helper transports, query/fragment suffixes,
option-shaped refs and Git revision expressions. Git-backed status and mutation
commands declare their external Git provider and publish an open-world MCP
annotation; local-repository imports are not part of the remote application
surface.

**Exclusive mode:** `safe_write(exclusive=True)` (used by `artefact.create`) checks file
existence before writing, providing a lightweight create-or-fail guarantee.

**`safe_write_json()`** is a thin wrapper over the same kernel, and
callback-driven serializers can use `safe_write_via()` without bypassing the
atomic replacement path.

**Guarantees provided:** A crash at any point leaves either the complete old content or
the complete new content on disk — never a partial write. This is essential because
Obsidian has no crash recovery, and a corrupted artefact may not be noticed immediately.

**What it does not guarantee:** `safe_write()` is an atomic replacement primitive,
not a transaction manager. If two independent callers both read-modify-write the
same target concurrently, the later replace still wins. Higher-level coordination
is required for multi-file rewrite flows and concurrent writers in multiple
processes.

The launcher-owned MCP configuration flow supplies that higher-level fixed-file
coordination for its own bounded machine-local targets. It rejects symlinks in
each destination chain, strictly decodes every affected file before writing,
records its original bytes, checks again for concurrent change, then applies
sibling-temp atomic replacements. A caught failure or interruption attempts to
restore written files and removes transaction-created empty
directories before the interruption is re-raised. If restoration cannot
be proven complete, the command returns a known-partial receipt naming each
surviving path. This transaction does not expand ordinary vault content write
permissions: it is limited to the trusted selected Brain, caller workspace and
user-home MCP configuration paths owned by `mcp.configure`/`mcp.repair`.
Existing fixed-file replacements retain the destination permission mode, so
self-replacing `brain.upgrade` does not turn the global CLI into a non-executable
data file.

Canonical MCP registration operations serialise host changes and revalidate target
directory identity, binding/registry evidence and exact native configuration at
admission and write boundaries. Higher repair breadth selects registered
targets; it does not grant arbitrary filesystem access from stored paths.
User claims live in the machine ledger independently of a selected Brain.
Modified/unowned entries and incomplete coverage block repair.
Client-owned approval policy is not transport ownership: Codex's documented
tool approval overrides and tool allow/deny lists are preserved separately;
Claude permissions and Grok permission/UI tables remain untouched. Only these
recognised policy fields are excluded from transport comparison. Changed
commands, arguments, environment, routing and unrecognised server fields still
block admission; Brain never grants or rewrites client approval policy.

Migration persists exact before/after evidence before changing projections.
This enables conflict-checked resumption, not cross-repository crash-atomicity.
Treat journals with the same care as native client configuration: they may
contain credentials. Retired runtime references remain protected until a normal
MCP read verifies the persisted command. Pruning also requires complete coverage
and a live-process scan. Stdio startup cannot provision or heal MCP registrations;
it isolates ambient Python/development overrides while retaining supported
authenticated owner context.

Upgrade recovery is owned by `upgrade.py` and `_bootstrap/upgrade_journal.py`.
Before a journalled vault write, the journal records the original bytes or
absence under `<state-home>/brain/upgrade-journals/<vault-path-digest>/`.
The state home is an absolute `XDG_STATE_HOME`, or `~/.local/state` otherwise.
Recovery runs under the vault mutation lock. If readable bytes changed since
journalling, recovery preserves them with a manifest under
`<state-home>/brain/upgrade-recovery/<vault-path-digest>/`; copies of the
original bytes can also remain after a failed restore. These stores can contain
authored content, configuration and credentials. Treat their access, backups
and sync policy like those of the source files. The state-home location does not enforce a
sync exclusion; check its configured location and any separate sync policy. See
[DD-085](decisions/dd-085-upgrade-rollback-journal.md).

Application-owned `workspace.register` observes the existing active canonical
hub, selected path registry and caller manifest/scaffold before admission.
It needs operator permission and exceptional caller-local consent, and never
creates a missing hub. Same-binding registration is idempotent; a changed
identity requires separate `workspace.rebind` with fresh consent. Registration
locks the Brain then folder; cross-Brain rebind orders Brain locks by canonical
path before the folder. Observations are revalidated before writing and partial
effects are reported through existing receipts/recovery owners.

Multiple folders may share one Brain/slug; folder operations select a path or
validated current context. MCP cannot invoke caller-local register/rebind or
supply arbitrary folder selectors to list/read. Canonical creation and shared
policy remain contributor/content operations in the selected Brain.
Unregister retains integration guards and never rewrites a missing, malformed
or differently bound manifest. Schema upgrade is separately admitted locally;
read-only discovery never registers or creates identities.

Permission migration removes historical register/bind grants before narrowed
replacement mappings and preserves restrictive settings. Command versioning
alone cannot distinguish stored command-ID grants. No old consent or force
approval is transferred to rebind; managed host approvals continue exact-contract
reconciliation. A current registered path is inventory, not filesystem authority.

Workspace-aware create, lifecycle and semantic document owners accept only a symbolic
`workspace_context` (`workspace/{key}` or `global`). The trusted adapter's
filesystem workspace remains separate and its binding must validate even for an
explicit selector. Preparation binds the selected hub revision, local manifest
digest and chosen parent revision, so changing policy requires fresh admission.
Local overrides apply only to the locally bound workspace. Membership is
handler-owned: semantic edits preserve it and apply selected policy tags only
to their intentional subject, never to incidental link-maintenance rewrites.
Preparation reviews and typed results expose the effective context; generic
receipts retain their privacy-minimal committed-subject contract.

The shared semantic inventory excludes link fixes, artefact repairs, naming
migrations and cache maintenance from policy tagging. Lifecycle preparation
validates same-workspace edges against the pending write set and observes
discoverable guard references before admission. Guard scans include active,
terminal, temporal and archived artefacts plus the active local manifest, never
disconnected caller files. A newly discovered reference prevents a previously
prepared identity-breaking operation. Known partial transitions report observed
changed subjects and their original effective context; maintenance reconciliation
does not manufacture policy-applied effects.

Launcher-owned uninstall is constrained to the Brain selected in trusted
context. Before any cleanup it requires a regular `.brain-core/VERSION` and
rejects symlinks or non-directory values at `.brain-core/`, `.brain/` and
legacy `.venv/`. It removes only exact recorded project/local MCP entries and
the matching registry row before those three system directories. Vault notes,
shared managed runtimes, user-scope MCP state and the global CLI are never
recursive-deletion targets. A recursive failure is reported as unknown rather
than asserting a retry-safe partial deletion.

During MCP `session_start`, the non-critical session-mirror refresh is
dispatched to a single long-lived daemon worker via a `maxsize=1` coalescing
queue (see dd-036 "Session-mirror write path"). The request only enqueues, so a
stalled markdown-mirror write cannot block mandatory bootstrap; the single-worker
invariant also means two concurrent mirror writes can never interleave on
disk, and an `atexit` drain with a bounded cap lets any in-flight write
finish cleanly on normal shutdown. An orphaned `session.md.*.tmp` left
behind by a killed worker is swept when the MCP mirror worker is composed.
Direct CLI/script calls retain synchronous persistence, and both policies avoid
byte-identical rewrites.

`upgrade.py` carries its own self-contained sibling-temp write helper because it
cannot import `_common` while replacing `.brain-core/` in place. Its rollback
snapshot path now stores raw bytes and restores them through the same temp +
fsync + replace shape, so binary or non-UTF-8 files under `.brain/` and
`_Config/` do not break pre-compile rollback. Post-compile migrations also
snapshot the affected artefact roots before mutating them. A migration that may
write any additional root, project or machine file declares each exact path
through `prospective_effects()` before its first write; upgrade snapshots those
paths and verifies their restoration alongside vault content and `.brain-core/`.
Rollback records both file bytes and the original directory topology, attempts
every independent restoration, and retains original bytes plus exact recovery
paths when any file or introduced directory cannot be restored.
The coordinated CLI replacement commits once the new binary/distribution pair
is verified. Failure to remove an old backup is post-commit recovery work, not a
reason to roll Brain Core back underneath the installed CLI.

`rename.py` now also fails closed on unsafe move sets before any wikilink
rewrite begins: existing-destination collisions, duplicate/cyclic batch moves,
symlink endpoints, and destination parent components that are files or broken
symlinks all raise during preflight. That keeps a path-valid but unsafe rename
or ownership move plan from clobbering an existing artefact or rewriting links
to a path that will not be created.

Application mutation owners refuse stale or unreadable compiled state before
writing. MCP, CLI, direct `command.py` and typed Python therefore share the same
precondition: stale derived state is repaired through an explicit command or
surfaced as an actionable error, never used to drive a mutation.

Document mutation owners also require the SHA-256 revision of the exact bytes
returned by the preceding editable read. They compare it while holding the
vault mutation lock immediately before effects; a mismatch consumes no staged
content and returns a conflict with re-read guidance. This prevents lost updates
across agents, humans, and adapters without relying on timestamps.

See: [DD-036: Safe write pattern](decisions/dd-036-safe-write-pattern.md)

---

## MCP Mutation Serialization

Mutating selected-Brain commands across MCP, CLI, direct script and typed Python
are serialised behind a vault-scoped cross-process lock. This includes granular
artefact/content/definition mutations, attachment upload, shaping/rendering,
link repair and runtime/index mutations.

**Why it exists:** some script paths that look single-file can trigger broader
vault mutations, such as status-driven moves and vault-wide wikilink rewrites.
Serializing mutations prevents these flows from interleaving across agents,
MCP servers, and CLI processes sharing one vault.

The canonical lock lives below the application boundary, with bounded
acquisition and owner diagnostics. It coordinates processes sharing one vault;
machine-global launcher transactions use their own fixed-state locking and
checked rollback boundaries.

Mutation outcome classification also occurs while that lock is held. A
post-effect failure whose commit state cannot be proven is reported as
`command_outcome_unknown`; public command adapters keep stderr bounded and send
full exception diagnostics through the trusted diagnostic sink with correlation
metadata once trusted invocation context exists.

---

## Cross-references

Workspace reassignment admits a complete filesystem-derived ownership snapshot,
the exact semantic write/move set, destination policy, and selected parent
revisions. New descendants or changed ownership before admission conflict;
ambiguous active/archive identities fail closed. The same single vault mutation
lock covers planning, admission, writes, index reconciliation, and partial-effect
observation. Archive locations are not interpreted as ownership. Only living
canonical identities can own children; temporal keys are vestigial. Workspace
checks inspect shared vault policy and the trusted active local manifest, not
disconnected caller files. Adoption is never inferred from relationship tags.

- [DD-031: Path security model](decisions/dd-031-path-security-model.md)
- [DD-033: Operator profiles](decisions/dd-033-operator-profiles.md)
- [DD-036: Safe write pattern](decisions/dd-036-safe-write-pattern.md)
- [MCP tools — tool permission recommendations](../functional/mcp-tools.md)

## MCP invocation ownership

Proxy protocol 4 requires a validated child command-interface header before
forwarding any tool call. The proxy rejects caller-supplied `brainInvocation`
metadata and records each accepted invocation itself. Legacy initialization
and modern request-scoped discovery establish the same contract; replacement
re-establishes it before protocol replay or receipt lookup. Receipt queries also carry
a new proxy-owned invocation identity in the negotiated protocol era.

## Vault-local branch eligibility

Branch guarding supplements operation-specific file authority and consent.
The selected vault's ignored local configuration is the sole authority; caller
bindings, shared defaults and compiled routers cannot widen it. Eligibility
never grants permission, and permission never waives eligibility. Explicit
Maintainer guard configuration is the narrow policy-recovery exception.

`_bootstrap.branch_guard` owns bounded Git observation, local-policy evaluation
and typed operation continuity. Protected and mixed-effect application invocations
capture context after permission preflight; ordinary reads and support-only
commands avoid unused Git observations. Native effect owners reuse that context and
checkpoint immediately before meaningful durable apply/delete/recovery phases.
Fresh children receive private exported context; recovery uses persisted bounded
evidence. Context variables provide nesting without intercepting filesystem I/O.
Local-file patches share the vault lock and compare whole-file revisions, while
continuity pins the logical guard subsection so support-marker changes do not
invalidate themselves.

`_application/branch_effects.py` declares every registered owner. Registry
assembly rejects missing/stale declarations. Mixed render and maintenance
commands gate actual durable phases, while caches, receipts, consent, result
retention and binding/registry mechanisms remain available. Caller-local
`workspace.update-metadata` changes workspace manifest defaults and descriptive
links and remains allowed; workspace hub creation and shared
`workspace.update-policy` changes are protected. Native checkpoints
are still required: application classification alone does not guard direct
Python/script effects. Known partial effects are enumerated; uncertain outcomes
retain the existing invocation-inspection contract. Observed context loss is
sticky and must escape blind snapshot restoration.

This sampled guard provides workflow accident prevention, not external-writer
coordination or a security boundary against local edits. Allowed-A to allowed-B
changes refuse the next protected phase; an away-and-back switch between
samples can escape detection. Older binaries without enforcement and
cross-branch migration/version compatibility remain outside the guarantee.
