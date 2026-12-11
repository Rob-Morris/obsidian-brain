# Brain CLI

The `brain` CLI is the machine-local projection of the Brain command architecture. CLI 3 keeps canonical command IDs in predictable noun/verb form while giving launcher-owned machine operations concise, domain-explicit entry points. It removes machine-implementation names and duplicate commands rather than carrying compatibility aliases.

## Command grammar

The launcher exposes `approvals inspect` and `approvals configure` for
[managed client policy](approvals.md), with explicit client/scope/surface selection.
These are host-local operations, not MCP tools. Doctor reports approval drift and
recovery; install offers a separate optional approval opt-in.

Successful no-effect launcher dry-runs do not require durable outcome receipt
storage. Reported actual, partial or uncertain effects still retain receipts,
including when a caller requested a preview; dry-run does not hide recovery evidence.

```text
brain [selection] <launcher-entry-point> [--request-json JSON|-] [--json] [--dry-run]
brain [selection] <noun> <verb> [--request-json JSON|-] [--json] [--dry-run]
brain [selection] session run [--operator-key KEY] -- <program> [args...]
brain [selection] <noun> <verb> --operation ID [--request-json JSON|-] [--json]
brain command list [discovery filters] [--json]
brain command describe <command-id> [--owner application|launcher|all] [--json]
brain --version
brain --help
```

Command IDs use `<noun>.<verb>`. Selected-Brain application commands use the same noun and verb as two CLI words. Launcher commands own an explicit entry point: the redundant `brain` noun is collapsed (`brain.doctor` → `brain doctor`), while other nouns remain visible (`runtime.inspect` → `brain runtime inspect`). For example:

```bash
brain artefact read --request-json '{"reference":"Designs/Example.md"}' --json
brain artefact create --request-json '{"type":"living/wiki","title":"Example","content":{"source":"inline","content":"Body"}}' --json
brain doctor --request-json '{}' --json
brain runtime inspect --vault /path/to/brain --request-json '{}' --json
```

There are no compatibility aliases, aggregate action buckets, parser spelling aliases or legacy-mode translations. Request fields are passed in one JSON object so MCP, CLI, direct script and typed Python use the same semantic request where those projections are eligible.

The CLI 3 launcher break is deliberate:

| Removed command | Replacement | Purpose |
|---|---|---|
| `brain machine migrate-legacy` | `brain migrate-legacy-installations` | Migrate legacy Brain installations on this machine. |
| `brain machine prune-runtimes` | `brain runtime remove-orphans` | Remove orphaned managed runtimes. |
| `brain backfill` | `brain register` | Register an installed Brain; the removed command duplicated this operation. |
| `brain prune` | `brain registry remove-stale` | Remove stale vault registry rows (version 2): rows that name no installed Brain, or that are no longer their own canonical path (a symlink left at an old path). It removes every stale row or none, and refuses while any stale row still owns MCP integrations (a drifted row's at the path it resolves to), while managed approvals hold records and a row has drifted, or while the approval state itself needs recovery. `brain list` and `brain doctor` name it as a row's guidance only where it would succeed. While another row blocks it, a canonical row is named for `brain unregister` instead, unless approvals hold records; otherwise the explanation says what blocks it. After removing a moved Brain's drifted row, register the Brain again with `brain register` and its old `brain_id`. |
| `brain runtime resolve` and `brain runtime resolve-runnable` | `brain runtime inspect` | Report the expected managed runtime and the selected runnable Python source together. |

`brain resolve` remains the direct vault registry lookup from Brain ID to vault path; version 2 refuses a stale row with its recovery. These launcher commands are CLI-only; the MCP catalogue is unchanged.

A vault registry row that is no longer its own canonical path never selects a Brain. `brain register` (version 2) registers only an installed Brain and never gives the Brain a drifted row resolves to a second ID, whatever ID is passed. `brain unregister` (version 2) accepts an ordinary path through a symlink and refuses only when a drifted row makes it ambiguous: the path is a drifted row's stored value, or a drifted row also resolves to the Brain it names. `brain list` (version 2) reports each stale row's `stale_reason`, `stale_guidance` and `stale_explanation`, and `brain doctor` carries the same `reason`, `guidance` and `explanation` for each stale row. The guidance is empty when no command recovers the row; the explanation then says why.

`--request-json -` reads the object as UTF-8 from standard input, accepting leading UTF-8 byte-order marks, including repeated marks emitted by Windows PowerShell. It does not depend on the console locale. Unknown fields, malformed JSON, unknown launcher entry points and application commands with anything other than one noun and one verb fail as request errors.

## Reusable result sessions

Use a private credential file for one logical agent's reusable output context:

```bash
brain session start --result-session-file /private/path/brain-result-session --json
brain artefact list --result-session-file /private/path/brain-result-session --json
brain result read --result-session-file /private/path/brain-result-session \
  --request-json '{"result_id":"<returned-id>","continuation":"<returned-token>"}' --json
```

The parent directory must exist. `session start` creates a missing file
atomically with mode 0600; existing files must be private, owned regular files,
not symlinks. Reuse the same path on every bootstrap continuation, source call
and result retrieval. The file contains a holder credential, not permissions
or consent; do not put it in request JSON, synced content or logs. JSON output
reports `result_session_file`, not the credential.

Except for result navigation, cleanup, non-retained controls and the diagnostic
reads below, a standalone call without an explicit
file creates a new private client file
under `.brain/local/result-clients/` and reports its path. Save that path and
pass `--result-session-file` on later calls to reuse the output namespace;
a new standalone call must not be assumed to share it. Managed CLI jobs inherit
their private result context through the owner channel. Conflicting explicit
credentials are refused. Launcher-owned machine commands do not accept this
flag; it selects selected-Brain application output, not machine policy.

`result.read`, `result.search` and `result.clear` require an existing private
credential file or a managed job's already selected owner-channel namespace.
They never create a new namespace when selection is omitted. Initialise a job's
result namespace with `session start` before navigating or clearing it.
Non-retained controls and diagnostic reads without an explicit file also skip
automatic client-directory and job-file-lock selection; an optional cache cannot
block revocation through that path. Explicit files are always verified.

Without explicit result-session selection, `runtime.status` and
`runtime.read-environment` remain read-only diagnostic observations: they skip
result retention and do not attempt result-cache writes. An explicit existing
`--result-session-file` opts those calls into retention.

Text is returned once in `result.content`, with an exact character `content_range`
(start inclusive, end exclusive, total characters) and stable source revision.
Initial calls and successful `result read` continuations expose the same
originating command payload. Pass `delivery.result_id` and its returned
`delivery.continuation` unchanged to `brain result read` with the same credential file. The continuation is an opaque versioned string, not an editable object; use the explicit navigation fields to change the view or selection.
There is no second text/source cursor. Consume every bootstrap page before
ordinary work. A retained read remains the original snapshot even if the file
changes; a new originating read creates a new invocation.

Eligible output is retained without time expiry, latest invocation per command
per result session per Brain. New admission of the same command replaces its
slot; unrelated commands and navigation do not, so parallel callers need
separate result sessions. Navigating a replaced or cleared result, or another
session's result, is refused with reason `result_unavailable`; for new output,
run a read-only originating command again, never a mutation. Each call emits at
most one page. `page: 0` means get-all intent within that bound. Query selections default
to 10 pages across calls; retained output has no default page-count cap.
`max_pages` changes the selection, not the response cap; `"all"` selects the
complete set across bounded calls. Use
`outside_continuation` for output beyond it. An absolute read of an existing
page outside the selection opens a new selection there, keeping `max_pages`;
relative navigation does not. Pages beyond the total remain out of range.
Omitting `page` (or passing null) follows the continuation or starts at 1;
explicit `page: 1` returns page 1 even with a continuation, including `@outcome`.
Ordinary text defaults to bytes (4,000 UTF-8 content bytes, also the current
maximum). Choose `page_unit: "lines"` on `result read` for lines (default 100,
maximum 500). Records/fields default to 25 (maximum 100). All modes obey the
final encoded-response caps, which can fit fewer units.
Changing mode or size requires an explicit zero-based `anchor` (text character offset
or record/field position). See the
[full result request and delivery contract](mcp-tools.md#result-sessions-and-delivery).

For an existing text result, explicitly request a line view and restart it:

```bash
brain result read --result-session-file /private/path/brain-result-session \
  --request-json '{"result_id":"<returned-id>","page_unit":"lines","page":0}' --json
```

This returns up to the default 100 lines, subject to the byte cap. Follow its
continuation for the remainder; omitted mode/size preserve that view. To switch
back to the default byte view, use `page_unit: "bytes", page: 0`. Record queries
remain record views; asking for lines on them returns a corrective error.


`brain result search` takes `result_id`, `literal`, `start_page`, `start_offset`,
`limit` and `scan_pages` in request JSON. Resume with both `next_page` and
`next_offset` until `scan_complete`. Coverage is retained body units, excluding
envelope metadata and contextual extras; detail bodies are not traversed.
`complete` can remain false when `details_skipped` reports unsearched references.
It does not run live search.
Dynamic cursor-free active-list pages refresh current projection data with
independent per-page change notices; traversal across revisions may repeat or
skip items. Archived/all lists retain the opening snapshot with an explicit
freshness limitation; page size and the ten-page list selection still apply.

For a retention-capacity refusal, deliberately clear this result session:

```bash
brain result clear --result-session-file /private/path/brain-result-session --json
```

`result.clear` takes no request fields, removes only the verified session's
retained output and keeps its credential usable. MCP callers can use
`result_clear` with their existing `brain_session` credential; no CLI credential
file is needed. Source files, receipts and other owners remain untouched.
Clearing loses those outputs: check pending recovery needs
first. Do not re-execute a mutation to recover text after clearing or a delivery
failure. Preserve its outcome and committed effects; use `invocation.read`
where execution is uncertain. Capacity limits are separate from page counts
and time expiry.

The shared layout uses byte-aware pages. MCP final delivery enforces an
8,000-byte canonical UTF-8 envelope and a 32,768-byte encoded result-value
ceiling, excluding JSON-RPC correlation. CLI final guards include session-file
metadata in the same canonical and encoded limits, and bound concise output
to 32,768 bytes. Unavailable delivery
does not change source execution truth. Resuming a result
session cannot revive exceptional output's entitlement after its original
consent owner ends or is revoked, nor authorise dynamic source refresh.

### Mutation body normalisation

Inline mutation content (including direct typed Python requests) and newly staged
bodies lose all leading U+FEFF byte order marks before content pins or staged
storage are created.
Marks within the body are preserved. Staging measures the normalised UTF-8 body.

Direct scripts accepting `--body-file`, including `stage.py`, classify the file
bytes before decoding. Unmarked strict UTF-8 retains the existing text-reading
semantics (CRLF and CR become LF). Marked UTF-8, UTF-16 and UTF-32 are converted
only when the classifier identifies a lossless BOM conversion. Ambiguous damage,
Windows-1252 and truncated UTF-8 are refused with the source path and diagnosis
code; input files are never repaired in place. Existing path bounds and temporary
file cleanup policies still apply; `stage.py` leaves its source file intact.

## Discover commands instead of memorising them

The installed catalogues are authoritative. Use discovery for the exact command set, request schema, version, owner, safety class, dependency tier, authority and current availability:

```bash
brain command list --owner all --json
brain command list --owner application --view detailed --page-size 8 --json
brain command list --owner application --query artefact --json
brain command describe artefact.create --owner application --json
brain command describe brain.upgrade --owner launcher --json
```

List entries and descriptions expose `cli_argv`, the exact arguments after
`brain`, and `mcp_tool`, the raw MCP tool name or null when unsupported.
Launcher-owned commands have no MCP mapping; their existing `entry_point`
includes the `brain` executable. Search accepts canonical IDs, summaries and
supported transport spellings, for example `--query 'document_structured-edit'`
or `--query 'brain permission set-profile'`. These mappings describe support,
not authorisation; inspect `access` separately for application commands.

CLI 3.2 emits `brain.local-command-list/2`: flat entries and one `catalogues`
record per owner. The default is 25 brief entries per requested owner. An
explicit `--view detailed` retains complete summary metadata; application
schema detail still belongs to `command describe`. The application page's
16,000-byte limit is enforced by Brain Core 0.65; the composed CLI view also
includes launcher entries and is not itself an MCP result.

`--request-json` is accepted for discovery, using the same fields as the
flags, and cannot be mixed with discovery flags. It is no longer silently
ignored. Continue application pages with `--application-cursor '<JSON>'`
or request JSON `cursor`; continue launcher pages with
`--launcher-cursor '<JSON>'`. Retain the original filters. A null next cursor
means that owner has finished; request only the unfinished owner on later
pages. Detailed application views require Core 0.65 or newer; default brief
CLI rendering also works with earlier command-interface Brains.

`application` commands are owned by the selected Brain. `launcher` commands are machine-global and owned by the installed CLI distribution. The composed view preserves that owner and each catalogue's fingerprint; it does not create a third semantic catalogue.

## Semantic relationships and history

These are selected-Brain application commands, with the same JSON contracts as
MCP. For example, using an existing artefact and its previously exposed native
occurrences:

```bash
brain command describe relationship.query --owner application --json
brain relationship query --request-json '{"subject":{"kind":"artefact","reference":"design/example"},"include_native":true}' --json
brain history policy --request-json '{}' --json
brain relationship check --request-json '{"work_budget":5000}' --json
```

Normal Brain selection and access rules apply. `--dry-run` previews supported
mutations, including `relationship.batch` and `history.cleanup`; it is an adapter
option rather than a field in their JSON requests. Inspect nested findings and
`complete` as well as the outer status: exit 0 does not certify source completeness.
Use the [shipped relationship reference](../../src/brain-core/standards/semantic-relationships.md)
for registration, authoring, native setters, history corrections and the distinct
`relationship.refresh` versus `history.repair` recovery paths.

## Select a Brain

Selection options are global and mutually constrained:

- `--vault PATH` selects an installed local Brain explicitly.
- `--brain ID` resolves one registered local Brain.
- `--workspace PATH` supplies the caller-local workspace used by normal workspace binding resolution.
- With no explicit selector, the CLI uses the canonical local resolution ladder.
- `--operator-key KEY` authenticates the application command against the selected Brain's profiles.

When the ladder cannot resolve a Brain for a folder (from `--workspace`,
`BRAIN_WORKSPACE_DIR` or the nearest bound folder), the command refuses before
any Brain runs, with the same no-effect `conflict` and `details` a composed
command returns for an invalid folder (see below): `manifest_unreadable` or
`malformed_manifest` for a manifest it cannot read, `malformed_binding` for a
link with no valid Brain, `brain_unregistered`, `brain_stale` or
`brain_mismatch` for a Brain ID with no row, a stale row or a row that is not a
local Brain, `vault_registry_unreadable`, and `unbound` for an explicitly
selected folder with no binding when nothing else selects a Brain. No Brain is
selected yet, so `brain_unregistered` names no command; its manual fix gives the
`brain register` request for that Brain's folder. A folder whose named Brain
resolves is left to that Brain, which reports any other fault in check order.
The MCP proxy's startup and recheck, `brain mcp serve` (on stderr, with the
details as JSON) and project skill exposure report these reasons the same way.

`brain doctor` (version 4) checks the vault of the Brain this selection names: `--vault`, `--brain`, `--workspace` or `BRAIN_WORKSPACE_DIR`, running inside a vault or a bound workspace folder, or `BRAIN_VAULT_ROOT`. Inside a `brain session run` job, that is the job's Brain. When the ladder reaches only its machine fallbacks (the default Brain, even one that no longer resolves, or nothing at all), Doctor stays machine-wide and reports no vault in scope. A selection that fails before then, such as an unknown `--brain`, a stale workspace binding or a `BRAIN_WORKSPACE_DIR` with no binding, fails Doctor as it fails any application command: a folder's binding with the typed refusal above, anything else with that selection's own message. The ladder passes over a `BRAIN_VAULT_ROOT` that names no installed Brain, for Doctor as for every command; inside a job it is the job's own selection, so it fails there. Its request carries only `actionable` and `severity`; it has no vault field.

Doctor's vault section reads the selected Brain's `.brain-core/VERSION` before it runs anything. A Brain below the CLI's support floor is reported with vault state `recovery_only`: Doctor runs neither its `vault.check` nor its `check.py`, and its `next_commands` name `brain upgrade --dry-run` for that Brain, which diagnoses the upgrade with this CLI's own Core, and then `brain upgrade`, which fixes it. A `VERSION` that is not a readable semantic version leaves the vault diagnosis unavailable, naming the file and its manual fix, and its checks do not run either. Either makes Doctor unhealthy. Doctor's commands select a Brain by its registry ID when it has one, else by its path, the same way in the vault and machine sections.

The machine section reports each discovered Brain's `core_version` and `support` (`full`, `recovery_only` or `no_command_interface`; both null when its `VERSION` cannot be read) and `newer_than_cli`, which is true when the Brain's Core is newer than the Core the CLI bundles. Each Brain outside the CLI's supported range makes the machine unhealthy and says how to fix it. A Brain below the floor names the upgrade's dry run and the upgrade in `next_commands`. A Brain newer than the CLI names `brain upgrade` with `force: true` and that Brain's own `version`, which re-applies its Core from its own release and refreshes the CLI with it; that works only when the Brain's version is a published release. A Brain whose `VERSION` cannot be read has no `next_commands`, because the upgrade refuses it; its `manual_fix` names the file to restore from a backup or whose permissions to repair.

The CLI section reports `bundled_core_version`, the Core each Brain is compared with. When the CLI's own version metadata cannot be read, it is null, `metadata_problem` says why and to reinstall the brain CLI, Doctor is unhealthy, and no Brain is judged newer than the CLI.

Doctor recovers every retained page and nested finding detail from a fully supported Brain's `vault.check` result before interpreting it. Recovery reuses that invocation's private result session and does not repeat the check or increase public response limits. The check and its recovery share a 120-second deadline. Unavailable, incomplete or unsupported result delivery makes the vault diagnosis unavailable with recovery guidance; it cannot produce an empty healthy diagnosis.

Launcher commands may run without a selected Brain when their schema permits it. Application commands always execute through the selected Brain's own `.brain-core/scripts/command.py`; the machine-global CLI does not import or emulate another Brain's application semantics.

### Workspace registration and policy

Create the canonical workspace, then register a folder against it:

```bash
brain workspace create --brain my-brain --request-json '{"key":"example","title":"Example Workspace"}' --json
brain workspace register --brain my-brain --workspace /absolute/repo --request-json '{"brain_id":"my-brain","slug":"example"}' --json
```

`workspace.create` accepts an explicit `key` and optional `title`; it is an
idempotent contributor/content operation in the selected Brain. It refuses a
key that an archived hub still holds; unarchive that hub instead. Registration
requires an existing active workspace and never creates one. A missing hub
returns no effects and an exact creation command pinned to the selected Brain.
Projects, project hubs, default parents and default tags are optional.

`--workspace` selects a local folder; `brain_id` and `slug` identify its target.
First registration requires an explicit slug. Repeat registration may omit the
slug and retain a validated existing binding. Registering the same binding is
idempotent; a different binding refuses and supplies a `workspace.rebind`
command. Rebind requires the target Brain and slug, preserves both canonical
hubs and other folders, and refuses incompatible defaults or owned integrations.
There is no force-based rebind or compatibility alias.

Two folders may share one Brain/slug. The manifest stores `schema_version: 1`,
`brain` and canonical `slug`; the derived registry records each folder path.
Folder operations select an explicit path or validated current folder context,
never an arbitrary path from a shared slug. Moving a folder requires explicit
registration at its new path and cleanup of the old registration.

Register and rebind require operator permission and exceptional consent. When
not initially authorised, start one local CLI job, inspect the prepared review,
request its exact consent, and invoke the operation in that same job:

```bash
brain --brain my-brain session run -- sh
brain access prepare --workspace /absolute/repo --request-json '{"preparation":{"kind":"operation","command_id":"workspace.register","arguments":{"brain_id":"my-brain","slug":"example"}}}' --json
brain access request --workspace /absolute/repo --request-json '{"consent":{"scope":"operation","operation_id":"<returned ID>","digest":"<returned digest>","review":"<exact returned review>"}}' --json
brain workspace register --workspace /absolute/repo --request-json '{"brain_id":"my-brain","slug":"example"}' --operation '<returned ID>' --json
exit
```

Continue only after an authorised decision. JSON-encode returned review values;
MCP consent does not transfer to a CLI job and cannot raise its permission
ceiling. An explicit selection must agree with the registration target.

A folder selected with `--workspace` (or by the MCP server's workspace) must be
a valid workspace of the selected Brain: its manifest readable and current, its
Brain the selected one, its hub present, active and valid, its policy and local
defaults valid, and the Brain's registry recording the folder for its key. Every
command refuses in an invalid folder, reads included, with one no-effect
`conflict` whose `details` are:

- `reason`: the first check the folder fails, in check order:
  `manifest_unreadable`, `malformed_manifest`, `malformed_binding`,
  `invalid_version`, `future_version`, `unbound`, `brain_unregistered`,
  `brain_stale`, `brain_mismatch`, `vault_registry_unreadable`, `hub_missing`,
  `hub_invalid`, `hub_inactive`, `hub_policy_invalid`, `local_defaults_invalid`,
  `unregistered`, `registration_mismatch`, `claimed_elsewhere`,
  `claims_incomplete`, `workspace_registry_invalid`,
  `workspace_registry_unreadable` or `upgrade_required`;
- `folder`, `field` (the first failing manifest key or hub field) and `fields`;
- `next_commands`: the runnable commands that fix this state, in order, or
  none; `manual_fix` is set exactly when there are none;
- `compatibility`, `detected_version` and `supported_version` for the manifest
  schema, and `remediation_command`: the first next command, or the empty
  string. The message of an `upgrade_required` refusal starts with
  `Workspace metadata schema`.

After a fix, the next call names the next unmet check or succeeds. When this
machine's Brain registry cannot be read, every command refuses with
`vault_registry_unreadable`, because the selected Brain's identity cannot be
read. When the compiled router cannot be read, no check can run: the folder is
`unclassified`, and every command outside the recovery routes refuses with
reason `router_unavailable`, whose next command is `brain runtime
refresh-router --vault <vault>`.

The recovery routes run in an invalid or unclassified folder and receive its
verdict. There are 26:
`session.start`, `command.list`, `command.describe`, `access.*`,
`workspace.register`, `workspace.rebind`, `workspace.unregister`,
`workspace.create`, `workspace.list`, `workspace.read`,
`workspace.update-policy`, `workspace.update-metadata`,
`workspace.repair-registry`, `runtime.refresh-router`, `vault.check`,
`result.read`, `result.search` and `result.clear`, and the commands those
routes name as their next step: `invocation.read`, `vault.read-config`,
`runtime.status`, `runtime.warmup` and `retrieval.refresh-lexical`. In an
invalid or unclassified folder, guidance never names a command that would
refuse there: a refusal whose next command is not a recovery route, such as
`vault.repair-text` for non-standard text, gives it as a manual fix (an
instruction, not a runnable next action) naming the `brain` command to run from
the vault or a session with no workspace. A live query's `result.read` that
would refresh its source refuses with the folder's details instead.
`session.start` reports the same details in its workspace configuration, in
place of the generic registration guidance, including for a manifest it cannot
read, and `vault.check` reports the reason as a finding. Commands that write
Brain content, such as hub status changes, unarchiving and `vault.repair-text`,
are not recovery routes: run them from the vault or a session with no
workspace. The launcher's `workspace upgrade` and `workspace discover` do not
pass through this check; they run the same classifier from the CLI's bundled
Core and report its verdict (below). Reads never upgrade a manifest.

Observed plans, admission and receipts cover the registry and folder boundaries.
Registration locks the Brain before the folder; cross-Brain rebind locks Brains
in deterministic canonical-path order, then the folder. Partial completion names
committed effects and recovery; inspect it before retrying.

`workspace.unregister` selects one folder registration, optionally checking its
slug, and retains integration guards. A matching reachable manifest loses only
`brain` and canonical `slug`; schema version, defaults and descriptive links
remain. Missing, unreadable, malformed or differently bound manifests are not
rewritten: remove only the explicitly selected stale row and report
`follow_up_required`. Unverifiable integration guards refuse without effects.
An actual write failure after a committed boundary reports partial completion.
Other folders, the shared hub and implicit embedded location remain intact.

`workspace.upgrade` (version 2) is a caller-local CLI operation with explicit
folder, selected-Brain or machine scope. Preview is read-only; apply requires
operator permission and exceptional consent. It preserves verified legacy
canonical identity, writes a missing derived row together with the current
schema, and never creates a missing hub or downgrades a future schema. Ordinary
bound use of outdated metadata returns an exact local upgrade command instead of
rewriting it. Machine scope covers registered locations in compatible Brains;
unreachable or unverifiable coverage is reported as follow-up, not success.
Each folder is judged by the workspace classifier against the Brain it is
upgraded in, and its outcome reports that verdict: `before` (its `state`,
`reason` and `details`, as a composed command would report them) and, once it
has run, `after`. The upgrade refuses a folder (`blocked`, with `reason` and the
first fixing `command`, or none and a manual fix) on any metadata, Brain or hub
reason (`unbound` included), `hub_policy_invalid`, `registration_mismatch`,
`claimed_elsewhere`, `workspace_registry_invalid` and
`workspace_registry_unreadable`. It acts on `unregistered`, `upgrade_required`
and `claims_incomplete`, and on `local_defaults_invalid` without refusing, so a
`brain upgrade` workspace phase is not blocked by them: it still refuses a
reason after the defaults, and its `after` verdict names
`workspace update-metadata`. A registered, current folder of an inactive
workspace is valid and left alone; an upgrade that would write its metadata
refuses until the workspace is reactivated. A Brain below this CLI's full-support
floor is not written: its folders are blocked, naming `brain upgrade`.

`workspace.discover` (version 2) is a read-only local CLI scan of explicitly
selected roots. It does not follow directory symlinks, register folders or infer
workspace keys from repo names. Each folder is judged as if selected, against
the Brain its manifest names: its `verdict` carries the reason and details, and
`command` is the first command that reason's fix names, or none. When that Brain
is not live, the verdict is the Brain reason, as on the resolution ladder; a
manifest that states no link is `unbound`.
Use `brain command describe workspace.upgrade` or `workspace.discover` for the
exact scope fields and preview/apply contract.

`workspace.update-policy` owns optional shared parent/tag defaults;
`workspace.update-metadata` owns local defaults and descriptive links, never
binding identity. Parents must be non-terminal living artefacts in the same
workspace. Tags and links express association without adoption.

Local metadata updates remain available when the selected vault's branch guard
blocks durable vault mutations: they change the caller's workspace manifest.
Workspace hub creation and shared policy updates remain protected. Existing
permissions and admission requirements apply to all of these operations.

Create and shared policy support MCP, CLI, script and Python projections.
Register, rebind, unregister and local metadata require local filesystem access
and have no MCP projection. MCP list/read return canonical metadata and zero,
one or many known registrations without arbitrary caller-supplied folder
selectors; known paths are inventory, not authority to access them.

### Workspace discovery filters

`artefact.list` and `artefact.search` accept optional `workspace: workspace/{key}`
and `workspace_match: relevant | primary` (default `relevant`). Relevant means
primary membership plus exact canonical workspace tags; primary means only the
scalar membership. Omit `workspace` for vault-wide discovery, regardless of the
caller's startup workspace. The filter validates canonical syntax without
requiring an active or existing target. `global`, bare slugs and paths are not
workspace filters. These filters select results; they neither select mutation
policy nor grant authority.

Results expose `primary_workspace` (nullable) and `relevant_workspaces` (including
primary membership). Workspace records report their own canonical identity as
primary. Search covers the active namespace, including terminal status folders,
and excludes archives in lexical, semantic and hybrid modes. Listing is exhaustive
and supports `location: active | archived | all` (default `active`); archived
results retain the same membership/relevance projection. Use listing for archive
or membership enumeration and search for ranked content retrieval.

List cursors are opaque and bound to the original filters, workspace match mode,
sort and location. Follow the returned cursor with the same query; restart listing
when those selectors change. Old numeric cursors are rejected. The lexical index
uses generation `1.2.0` and semantic metadata uses generation `2`; refresh outdated
assets with `retrieval.refresh-lexical` and `retrieval.refresh-semantic` rather than
reusing older sidecars. Metadata-only changes retain vectors only when their exact
encoder inputs and model identity still match.

### Effective workspace context for content mutations

`artefact.create`, rename, naming-field/status/key changes, convert, reparent,
reparent-children, archive, unarchive, delete, set-workspace, `shaping.start` v2 and the four `document.*` mutation
commands accept the shared
semantic field `workspace_context`: omit it (or pass null) to use validated
startup context (creation's explicit-parent exception is described below), use `workspace/{key}` to select a canonical workspace in the
selected Brain, or `global` for intentional unscoped operation. This is never
a path; CLI `--workspace /absolute/path` remains trusted adapter input. Invalid,
stale or inactive local bindings must be repaired even when supplying an override.

`artefact.create` version 5 selects its destination in this order: explicit
`workspace_context`, a non-null explicit parent's primary membership, then
validated startup context (global when unconfigured). An explicit global parent
selects global; conflicting explicit destination and parent refuse without writes.
After selection, parent precedence is explicit (including null), local default,
shared default, none. `parent: null` suppresses defaults; omission uses them.
Parentless content keeps its selected membership without an implicit workspace
parent. Local defaults apply only when destination equals the bound workspace.
Cross-destination creation adds the bound source workspace tag as relevance.
Workspace records instead form independent self-scoped roots, reject parents
and do not inherit caller policy. Every ownership edge must be wholly global or within
one workspace. Shared, local and explicit tags are additive and deduplicated;
the normal parent relationship tag remains derived.

Document mutations apply this policy only to artefact targets. A selector on a
memory, skill, style or template is rejected. Edits preserve membership and
parent, including when explicitly selecting another workspace; that selected
workspace contributes its configured tags. Removing configured tags is undone
by semantic editing; change policy or explicitly select `global` to stop adding
them. Generic create/frontmatter inputs cannot write `workspace`.

Preparation reviews and affected typed results include `mutation_context`, its
separate shared/local inputs, effective parent/tags and source revisions. Policy
source drift invalidates a prepared operation before writes. If index refresh
fails after a workspace-aware mutation commits, its known-partial
result retains that exact `mutation_context` alongside committed subjects and
the index-repair action. Generic persisted receipts remain privacy-minimal.
Maintenance-only link and repair rewrites do not acquire policy tags.

`shaping.start` resolves one policy snapshot for its composite operation. A new
temporal transcript receives membership, local/shared default parent (or none),
configured tags and its explicit template tags. Source links are references, not
ownership; transcripts remain temporal leaves. The source and any continued
transcript preserve their membership and parent while restoring configured tags.
Continuation follows an existing same-day source-linked transcript even when
parent defaults change. Preparation binds both subjects and policy inputs; one
lock, admission and receipt cover lifecycle, transcript and backlink writes.
Known partials retain exact context, actual committed paths and index repair
guidance. The lower `start_shaping_session.py` is an internal mechanical primitive,
not a public workspace-aware adapter.

Lifecycle transitions preserve membership and apply policy tags to every
surviving semantic subject. Recursive archive/unarchive/convert include the
selected descendants; reparent-children includes the direct children, not
incidental descendant path moves or backlink rewrites. Delete applies no tags.
Reparent and conversion outcomes must retain same-workspace ownership edges.

Configured default parents cannot be deleted, archived, made terminal, converted
out of living classification or given a different canonical key. Workspace hubs
cannot be archived, deleted or re-keyed while discoverable member/policy references
or folder registrations, an embedded location or the active local binding remain.
Guards inspect active and terminal living, temporal and archived artefacts, the
Brain's local registration inventory and the invocation's local manifest; they
cannot inspect unrecorded disconnected clones. Relevance tags alone do not block
archive or deletion and survive both. A permitted workspace rekey rewrites exact
canonical relevance tags in active and archived living and temporal artefacts;
similarly prefixed tags are unchanged. Clear or replace reported policy references before
retrying. Terminal workspace hubs remain historical identities but cannot be
selected as effective mutation context. Hub type conversion fails closed because
ordinary conversion cannot clear implicit self-membership.

`artefact.set-workspace` explicitly assigns its effective `workspace_context` as
membership. `global` explicitly clears membership; an unconfigured implicit
context cannot clear it. Requests accept `path`, `recursive`, optional `parent`,
and `clear_parent` (mutually exclusive with `parent`). Omitted parent is preserved
only when compatible with the destination. Creation defaults do not replace the
root parent during reassignment.

Owners with descendants require `recursive: true`. The transition discovers
active and terminal living records, parented temporal records, and archived
records from explicit frontmatter, not the compiled living index alone. Only
living canonical identities own descendants; temporal keys are vestigial and
attempted temporal-owner edges fail closed. Duplicate living identities affecting
the transition are ambiguous, including active/archive duplicates.

Every selected subject receives destination membership and configured tags.
Internal parent edges remain intact; replacing/clearing the root parent updates
active/terminal folder projections and backlinks. Archive locations remain
manual and unchanged. Explicit tags are retained except the intentionally
changed root-parent relationship tag. The complete ownership snapshot and
write/move set are admitted under one mutation lock; partial results identify
actual committed subjects, exact context, and any required index repair.

`vault.check` version 3 exposes optional finding `code` values under the
`workspace_contract` check, including reference, ownership, policy, local binding,
and adoption-candidate diagnostics. It inspects the caller-local manifest only
when that trusted adapter context is available; disconnected clones are not scanned.

### Unreadable vault text

`vault.repair-text` is a maintainer content command. Preview with `--dry-run`, then invoke it to repair all clear findings or pass `{"paths":["Projects/Encoding.md"]}` to choose a subset. Clear `text_encoding` findings form a judgement family and never run unattended. `utf8_bom` is a warning; `utf16_bom`, `utf32_bom` and `truncated_utf8` are errors.

The preview shows byte counts and, for a truncated final character, the dropped hexadecimal bytes and their Windows-1252 reading. Content after the cut may already be lost. Leave a suspect file out with `paths`, or convert it manually. Apply checks each original digest, skips changed files and writes atomic bytes preserving line endings. Per-file failures retain successful effects as a partial result. Repair needs no router and reconciles derived indexes afterwards. Paths outside the scanned set or without a current clear finding are refused.

Vault text is UTF-8 without a byte-order mark. `vault.check` scans artefact Markdown (including temporal and archived files), `_Config` Markdown except managed skill packages, `_Plugins` Markdown and root bootstrap variants. It excludes symlinks, dot folders, config YAML and derived JSON. The scan runs even when the compiled router is missing.

`unreadable_file` errors have no repair family: `os_error` reports an errno and suggests checking permissions or downloading cloud-only files; `not_utf8` names the first bad byte’s line and byte column; `not_text` reports NUL bytes. Convert legacy text to UTF-8 in an editor, or move deliberately kept non-note content into `_Assets`. Dismissals for the latter two codes follow the file and code; permission errors also follow the errno evidence.

An inaccessible directory is reported as `unreadable_file/os_error` and means that part of the scan is incomplete. If skill tracking metadata cannot establish package ownership, `text_scan/skill_ownership_unavailable` reports the metadata path and `_Config/Skills` is conservatively excluded until tracking is restored; other roots remain inspectable.


### Skill sources and exposure

Selected-Brain commands `skill.list`, `skill.status`, `skill.add-git`,
`skill.update` and `skill.detach` own package source state. Launcher commands
`skill.expose` and `skill.unexpose` own explicit writes to Claude, Codex and Grok
discovery directories. For example:

```bash
brain skill update --request-json '{"name":"shaping"}' --json
brain skill expose --request-json \
  '{"name":"shaping","client":"all","scope":"global"}' --json
```

The exposure launcher still requires an active Brain so it can validate the
effective skill. With no explicit selector, normal resolution includes the
machine's default Brain. Project exposure resolves an existing canonical binding
for `--workspace` first and otherwise uses the machine default; it never creates
or changes a binding.

### Permission administration

`permission.set-profile` assigns an existing registered operator to an existing profile in the selected Brain. Preview reports the exact permission difference and current configuration revision:

```bash
brain --vault /path/to/brain --dry-run permission set-profile \
  --request-json '{"operator_id":"agent","profile":"contributor"}' --json
brain --vault /path/to/brain permission set-profile \
  --request-json '{"operator_id":"agent","profile":"contributor","expected_revision":"sha256:…"}' --json
```

An explicit registered administrator-profile key is required. If `--operator-key` is omitted, an interactive terminal prompts; non-interactive use must supply it. The selected-Brain service re-authenticates and compares the preview revision under its mutation lock before recording audit intent and applying the profile change. The audit records actor, target, before/after profiles, exact permission changes and configuration revisions, without credential material. An uncertain final outcome must be inspected through the selected Brain's `invocation.read`, using the same principal; it is never automatically replayed.

This command does not edit the default principal and is absent from MCP and selected-Brain `command.py`. Agent consent uses the dedicated `access.request` tool within existing credential permissions. Configure the harness's approval policy for that tool; Brain no longer runs an external approver or timed lease workflow.

### CLI jobs and consent

Use an explicit job when several CLI calls need the same exceptional consent:

```bash
brain --vault /path/to/brain session run -- python3 workflow.py
```

The supervisor authenticates before launching the program and pins that Brain and principal. Starting a job grants no exceptional access. Its descendants can prepare an operation with `access.prepare`, explicitly request its reviewed scope with `access.request`, check the decision, then invoke the ordinary command with `--operation ID`. Without that selector, only initial authorisation or an exact-command blanket grant applies. Use `command.describe` for the current preparation and request contracts. The CLI does not request consent automatically, and harness MCP-tool approval rules do not intercept shell commands inside the job.

Consent ends when the root program exits, even if background children remain. A new job starts without exceptional consent. Standalone calls retain configured initial access, but cannot request reusable exceptional grants; their errors direct the caller to start a job. Missing or broken job channels cannot be replaced with a public context ID, copied environment value or repeated credential.

Children normally inherit the job's private result session. If a workflow uses
an explicit `--result-session-file`, pass the same file to the outer
`brain session run` and its children; a different child session is rejected.
The CLI reports the known result-session refusal as an invalid request (exit 2)
with these remedies, without a traceback or credential contents. Like other CLI
usage failures, this diagnostic is written to stderr even with `--json`; it is
not a successful command result and does not run or retry the requested command.

Job transport requires POSIX inherited descriptors. It is verified on macOS; Linux needs its own platform verification. Native Windows private-owner transport is unsupported: CLI jobs are unavailable, and MCP can perform configured initial operations but cannot prepare or grant exceptional consent or retain context reductions. Existing owner loss always fails rather than becoming a standalone call.

Shells normally preserve the inherited channel. Python's `subprocess` closes extra descriptors by default, so a job's Python program must deliberately forward it to trusted Brain subprocesses. The installed Core supplies the forwarding helper:

```python
import os
from pathlib import Path
import subprocess
import sys

# This program is launched by `brain session run`.
core_scripts = Path(os.environ["BRAIN_VAULT_ROOT"]) / ".brain-core" / "scripts"
sys.path.insert(0, str(core_scripts))
from _bootstrap.owner_attachment import OwnerAttachment

attachment = OwnerAttachment.capture()
if attachment is None:
    raise RuntimeError("Start this workflow with brain session run")
try:
    subprocess.run(
        ["brain", "access", "status", "--json"],
        check=True,
        **attachment.forwarded_process(),
    )
finally:
    attachment.close()
```

Capture once before launching subprocesses and retain the attachment for the workflow. `forwarded_process()` supplies the matching environment and `pass_fds`; forward it only to children that should share the job's consent. Ordinary provider subprocesses receive neither the locator nor the descriptor. Closing this local attachment releases its channel; the supervisor still owns the job lifetime.

## Dependency planes

The command catalogue declares `bootstrap`, `portable` or `managed` as an ordered minimum dependency tier. The CLI runs bootstrap and portable application commands with its Python 3.12+ launcher, and resolves the selected Brain's managed runtime only for managed commands. Locality and provider requirements remain separate catalogue facts; a higher dependency tier does not imply machine-global ownership or remote transport.

## Results and exit categories

`--json` emits exactly one `brain.command-result/1` envelope. Human mode renders the same envelope without changing its semantics.

- `ok` contains a typed result.
- `partial` lists each known committed effect. When machine-local cleanup is
  still required, typed `error.details.recovery_paths` lists the exact absolute
  paths that remain.
- `error` has `effects: none` or `effects: unknown`.
- Unknown mutation outcomes are non-retryable and include an outcome reference for `invocation.read`.

Exit categories are stable across CLI and direct script:

| Exit | Category |
|---:|---|
| 0 | Success |
| 1 | Known partial outcome |
| 2 | Usage, request or domain error |
| 3 | Authority or capability unavailable |
| 4 | Infrastructure failure or unknown mutation outcome |

## Maintenance passes and scheduling

Brain maintenance is check-driven (DD-082): checks produce findings, one
repair table names each finding's repair and disposition, and a bounded pass
runs the automatic families and lists the rest. Detection is the source of
truth, so a repair that fails is simply found again; the only persistent
state is human decisions (claims and dismissals), and history is a
`maintenance` family in the operational log.

### Scheduling existing commands

Derived-cache commands are initially authorised, derived-only and suitable for
a schedule on their own: `vault.check`, `runtime.refresh-router`,
`retrieval.refresh-lexical`, `runtime.warmup` and `workspace.repair-registry`. `artefact.repair` and
`links.fix` are preview-then-apply content repairs, initially authorised only
in `normal` mode (never in `read-only`, nor in an `explicit` mode that omits
them), and belong in a schedule only after a reviewed dry run. Exceptional
commands such as `retrieval.repair-semantic` refuse a standalone call and need
a `brain session run` job.

A scheduled call is an ordinary CLI call: an absolute launcher path, an
explicit `--brain ID` or `--vault PATH`, `--json`, no operator key anywhere in
a crontab or process listing, and the same `XDG_*` environment as the
interactive shell (or none in either). Without a selector a job silently
resolves to the registered default Brain, because resolution is binding-first
then default; always pass one.

### The pass

```bash
/usr/local/bin/brain --brain my-brain maintenance run --json
/usr/local/bin/brain --vault /path/to/brain maintenance run --dry-run --json
brain --brain my-brain maintenance list --json
brain --brain my-brain maintenance list --request-json '{"all":true}' --json
brain machine-maintenance run --json
```

One scheduler entry per Brain, keyless, with an absolute launcher path and an
explicit selector. The same environment that the interactive shell uses must
reach the job (`XDG_CONFIG_HOME` for the vault registry, `XDG_STATE_HOME` for
receipts and the machine pass), or neither should set one.

```cron
# crontab -e: nightly at 03:10, log the envelope
10 3 * * * /usr/local/bin/brain --brain my-brain maintenance run --json >> "$HOME/.local/state/brain/maintenance-my-brain.log" 2>&1
```

```xml
<!-- ~/Library/LaunchAgents/gg.underware.brain.maintenance.my-brain.plist -->
<plist version="1.0"><dict>
  <key>Label</key><string>gg.underware.brain.maintenance.my-brain</string>
  <key>ProgramArguments</key><array>
    <string>/usr/local/bin/brain</string><string>--brain</string><string>my-brain</string>
    <string>maintenance</string><string>run</string><string>--json</string>
  </array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>10</integer></dict>
  <key>StandardOutPath</key><string>/Users/me/.local/state/brain/maintenance-my-brain.log</string>
  <key>StandardErrorPath</key><string>/Users/me/.local/state/brain/maintenance-my-brain.log</string>
</dict></plist>
```

```ini
# ~/.config/systemd/user/brain-maintenance@.service, enabled as brain-maintenance@my-brain.timer
[Service]
Type=oneshot
ExecStart=/usr/local/bin/brain --brain %i maintenance run --json

# ~/.config/systemd/user/brain-maintenance@.timer
[Timer]
OnCalendar=*-*-* 03:10:00
Persistent=true
[Install]
WantedBy=timers.target
```

```powershell
# Windows Task Scheduler: a daily task running the launcher with an explicit selector
schtasks /Create /SC DAILY /ST 03:10 /TN "Brain maintenance my-brain" `
  /TR "\"C:\Program Files\Brain\brain.cmd\" --brain my-brain maintenance run --json"
```

The pass exits 0 when every repair succeeded, 1 after a partial or failed
group, 3 when the context is refused, and 4 after an unknown sibling outcome
or a blocked detection, so a scheduler's failure notification follows the
exit code.

`maintenance.run` takes `.brain/local/maintenance/pass.lock` without waiting
(an overlapping pass exits 2 with a retryable `conflict`), detects in
process, invokes each unheld automatic family (`router`, `lexical`,
`temporaries`, `registry`, in that order) as a fresh sibling invocation through normal
admission, and writes `last-pass.json`. Every invoked group ends in one of
`repaired`, `already_clean`, `partial`, `deferred`, `needs_person`, `failed`
or `unknown`. The pass waits for at most one timed-out vault lock: after the
first busy conflict every later lock-taking group is `deferred`. A live claim
withholds a group; an expired claim is listed but no longer holds. The pass
is `ok` (exit 0) unless a group was `partial` or
`failed` (exit 1), or `unknown` (exit 4, `command_outcome_unknown` naming the
sibling). Nothing follows an unknown up: the next pass re-detects. A
`--dry-run` reports the plan and writes nothing, not even a blocked summary.

The pass runs only from a standalone, keyless call under the default
principal: `brain … maintenance run` or `command.py maintenance run` without
`--operator-key`, outside MCP and outside a `brain session run` job. Any
other context gets `capability_unavailable` (exit 3). A vault with customised
`vault.profiles` must add `maintenance.*`, `runtime.remove-temporaries` and `workspace.repair-registry` to
the intended profiles or run `brain permission set-profile`; otherwise the
pass gets `authority_denied` (exit 3).

Machine-owned findings (`runtime`, `mcp`) are listed as "see the machine
pass"; `brain machine-maintenance run` mirrors the Brain pass over Doctor's
feed. It has no automatic family: stale vault registry rows (a row that
remove-stale would refuse is `stale_vault_registry_blocked`, with no repair
command, because it needs manual recovery), an unregistered current Brain (listed with its `brain register` command), orphaned runtimes,
MCP drift, legacy installs and orphaned Brain processes are all judgement
findings, so a pass detects, lists and writes `last-pass` with no groups. An
`unknown` machine sibling would be reported the same way as on the Brain
side: `command_outcome_unknown` naming the sibling. Doctor is read-only and
reports the vault registry (`~/.config/brain/vaults`) as `current` or
`stale`. A stale row is reported and listed, never counted against
`machine.healthy`, because the machine cannot tell an unplugged drive from a
deleted vault. A per-Brain finding counts against `machine.healthy` only when
its repair family is automatic or machine-owned, and an unregistered current
Brain is reported without entering the health rule at all. A registered Brain
root or linked folder that is absent is listed under `unreachable_locations`
and never counts either; it pauses orphan-runtime detection, so `tidy` is false
and `prune-runtimes` refuses with a reason that names each location to
reconnect or unregister. Each Brain's runtime is named by its own Core's
runtime contract (`.brain-core/scripts/_common/_venv.py`), the rule its MCP
launch and runtime repair use, so an older Brain on its own working runtime is
healthy. A Brain whose own contract cannot be read (a Core older than that
resolver, or a resolver that fails on a missing, unreadable or damaged export)
has the runtime status `runtime_contract_unavailable`: no runtime path is
guessed for it, its message names the cause and
`brain --vault <path> upgrade`, and it counts against `machine.healthy`. It is also listed under
`machine.unreadable_runtime_contracts`, each entry with that upgrade command as
its `guidance`. It pauses orphan-runtime detection in the same way, because its
runtime cannot be named, and `prune-runtimes` refuses while it is listed,
naming each Brain's upgrade command. Like a missing runtime, it is not a
machine-pass item or a legacy-migration target:
`brain migrate-legacy-installations` names each such Brain with a legacy
`.venv` as skipped, and refuses it by name when selected. Of the coverage
causes, only invalid ones (an unsafe
or malformed ledger, journal or registry, or a folder that is present but
cannot be inspected) count against `machine.healthy`; MCP registration drift,
runtime health and automatic or machine-owned findings still count as before.
Doctor's approval inspection reports an approval target whose folder is absent,
or which cannot be judged while a registered Brain is unreachable, as
`unreachable`, which does not count either; approval changes still refuse.
Every writer of `.brain/local/workspaces.json` (`workspace.register`, `workspace.rebind`, `workspace.upgrade`,
`workspace.unregister`, the `registry` repair and MCP reverse registration)
writes with a compare-and-swap over the bytes it read, so none overwrites a row
another committed meanwhile; the loser returns a retryable `conflict` with no
effect.

The `registry` family re-derives the linked workspace registry from the
manifests in the folders it records. `vault.check` verifies each row and
reports, keyed by `.brain/local/workspaces.json#<key>`:
`workspace_link_disagreement` (`warning`, repaired) when the folder's readable
manifest names another valid hub key or a Brain ID resolving to a different
vault; `workspace_link_unverifiable` (`info`) when the folder is a vault root,
has no manifest or an unreadable one, its Brain ID does not resolve on this
machine, or its hub key is missing or not a valid key; and
`workspace_folder_unreachable` (`info`) when the folder is not there. The file
itself is one finding. `workspace_registry_malformed` (`warning`, repaired) is
a file that needs normalising or holds rows that name no usable folder (an
invalid key, or a path that is empty, relative or contains a NUL byte); the
repair rebuilds it without them and keeps the file as
`workspaces.json.bak`. A file whose rows cannot be read is never rebuilt
unattended: `workspace_registry_unparseable` (not UTF-8, not JSON, or the wrong
shape) and `workspace_registry_unreadable` (the file cannot be read) are
`warning` judgement findings with no automatic repair. Restore the file, or
rebuild an unparseable one empty with
`brain workspace repair-registry --request-json '{"allow_row_loss": true}'`
(the request is admitted like any other `workspace.repair-registry` call, with
no extra prompt), which keeps the backup, then run `workspace register` from each
linked folder. When this machine's vault registry cannot be read,
`workspace_links_unverified` (`info`) says no row was verified.

The repair drops a row only on disagreement. It classifies the rows outside
the vault lock; under the lock it reads the registry again and drops a row only
if the row still records the same folder and the folder's manifest is
byte-identical and still disagrees. It never adds a row, takes no lock in, and
writes nothing to, any workspace folder, and names each dropped row with the
folder it recorded (`dropped`), so `workspace register` can be run from it. On a
Brain that is not registered on this machine, a well-formed file verifies
nothing and the repair is a `noop` saying so. From the workspace end,
`vault.check` with a workspace reports `workspace_registry_missing` (`error`)
when the selected Brain has no row recording that folder (reason
`unregistered`) or its row records another key (`registration_mismatch`); an
embedded workspace's own folder needs no row. Its evidence is the reason, the
failing field and the workspace; the message names the next command, such as
`brain workspace register` (or `workspace upgrade` for outdated metadata).
Every other binding reason is reported as `workspace_binding_configured_invalid`
with the same evidence, including a workspace registry that cannot be read
(`workspace_registry_unreadable`) and one with invalid rows when the folder's
next fix writes the registry (`workspace_registry_invalid`). The
`workspace_link_unverifiable` and `workspace_folder_unreachable` codes are
judgement findings, one per row: claim one, dismiss one while a drive is
unplugged, or run `workspace register` from the folder's new location. The
Brain-end `info` codes keep `vault.check` at exit 0, so Doctor stays healthy; the two
unreadable-file warnings make Doctor's overall result unhealthy for the
current vault until the file is restored or rebuilt.

### Claims and dismissals

`maintenance list` shows judgement findings and groups, automatic groups
whose last outcome was `failed`, `unknown`, `deferred` or `needs_person`, and
expired claims, each with its `key`, `fingerprint` and claim state. A
scope-wide judgement family (`frontmatter`, `ownership`, `empty_folders`,
`semantic`) is one group with one key. Every `error` finding with no repair
family is one item per file (one for the check when it names no file), keyed
by its check and, when it declares one, its code: today the `workspace_contract` errors (`workspace_reference_missing`,
`workspace_reference_archived`, `workspace_reference_wrong_type`,
`workspace_reference_malformed`, `workspace_hub_invalid`,
`workspace_ownership_invalid`, `workspace_policy_invalid` and
`workspace_scan_unreadable`, plus the `workspace_binding_*` and
`workspace_registry_missing` errors when the command runs from a workspace
folder), `root_files` and `living_key_fields`.
Of the warning and info findings, `workspace_link_unverifiable` and
`workspace_folder_unreachable` are one item per linked workspace row, and
`workspace_registry_unreadable`, `workspace_registry_unparseable` and
`workspace_links_unverified` are one item for the registry file; every other
warning or info finding with no repair family is report-only. Each of these
codes is classified once, beside the Brain repair table, by what identifies
its condition (DD-086): the key alone (`root_files`), or declared `evidence`
that the fingerprint follows (every other code: the key value, the workspace
field, the hub and its type, the broken ownership rule and parent, the
shared policy fields, the bound hub and the binding step that failed, or the
reason a registry file cannot be read, so a dismissal reopens when that
changes while the file stays the same). `workspace_scan_unreadable` names no
file and declares no evidence, so it is the one that can be claimed but
never dismissed. A finding whose producer breaks that classification is
listed as claim-only too, with a `degraded_capability` warning on every
maintenance result naming it; nothing else is blocked.

```bash
brain --brain my-brain maintenance claim --request-json '{"key":"9a4c0e7b12d3f5a8","claimant":"rob"}' --json
brain --brain my-brain maintenance dismiss --request-json \
  '{"key":"c71e2b9d0f4a6e13","expected_fingerprint":"5d…","reason":"intentional link","actor":"rob"}' --json
brain --brain my-brain maintenance release --request-json '{"key":"9a4c0e7b12d3f5a8","actor":"rob"}' --json
```

A claim lasts one hour from the last claim or re-claim; re-claiming extends it,
another claimant is refused while it is live and replaces it after expiry. An
expired claim on a still-detected finding is a review item until it is
re-claimed, released or dismissed, and the pass never runs it. A dismissal
records the fingerprint; a finding re-detected with the same fingerprint stays
quiet for thirty days, changed evidence reopens it, and after retention the
finding returns for a deliberate re-review. A dismissal is only recorded where
a re-detection could reopen it: automatic groups are claimable but never
dismissible, and so is a judgement finding with nothing that identifies a
change, no subject and no declared evidence, which `dismiss` refuses as a
no-effect `invalid_request` error on `key` (claim it, or fix it). A dismissal recorded before a finding's producer
declared evidence reopens once, and a recorded dismissal of a finding that can
no longer be dismissed is inert until retention prunes it. `router` is never
held because detection depends on
it. Claimant and actor names are self-asserted coordination, not access
control. The decision commands are content class, so under
`defaults.access.initial.mode: read-only` (or an `explicit` mode that omits
them) they need either `normal` mode or a `brain session run` job; they
detect in process, so the job route works. CLI jobs are verified on macOS only
and unavailable on native Windows, where operators switch modes.

A real router or lexical rebuild clears the semantic embeddings, so on a
vault with semantic retrieval configured the pass reports `semantic` as
needing a person after such a rebuild. Ordinary Brain writes also clear
embeddings, so `semantic` is almost always advised on semantic vaults until
`retrieval.repair-semantic` runs.

## Launcher recovery and old Brains

A selected Brain has one support status. At or above the CLI's support floor (`full_support_core_version`, Core 0.76.0) it is fully supported. Below the floor it is recovery-only: launcher-owned version, doctor, install and upgrade/recovery commands remain available, the launcher's `workspace upgrade` writes none of its folders' metadata, and application commands, including application `command.list` and `command.describe`, return structural `upgrade_required` with `details.required_version` set to the floor. Brains older than 0.55.0 have no command interface; that boundary only decides how recovery reaches them, and the CLI does not translate old grammars. Doctor and the machine commands keep working beside a Brain whose own runtime contract cannot be read; see `runtime_contract_unavailable` above. `brain doctor` never runs a below-floor Brain's `command.py` or `check.py`: it reports the Brain as recovery-only and names `brain upgrade --dry-run` and `brain upgrade` (see [Select a Brain](#select-a-brain)). Recovery runs from the CLI's own Core, so a dry run reports what would block the upgrade, and the full content check runs after it. A below-floor Brain's own scripts remain directly invocable until the Brain is upgraded.

`brain.upgrade` v3 performs a complete-registry preflight and coordinates Brain Core 0.55+, the installed CLI, catalogue, manifest and proxy contracts. It is the same preflight every CLI refresh runs (see [Published source selection and offline identity](#published-source-selection-and-offline-identity)). Version 5 passes it the floor the installed CLI enforced and the source's. Version 6 refreshes the CLI when needed rather than only on request, adds `skip_cli`, and reports the decision as the last `post_commit_reconciliation` step, `shared_cli` (see [Upgrade and the shared CLI](#upgrade-and-the-shared-cli)). It also adds `scope`: `selected` (the default) upgrades the selected Brain, and `all` upgrades every registered local Brain below the target (see [Upgrading every Brain](#upgrading-every-brain)). When a refresh raises the floor, other Brains below it require `acknowledge_global_cli_cutover: true`, and stale vault registry IDs, including a row that is no longer its own canonical path (version 3; v2 refused it as an unsafe path), and unreadable Brains require an exact sorted `excluded_stale_brain_ids` list. Otherwise they are warnings. Unknown registry scope cannot be waived.

Version 3 also makes `.brain-core/VERSION` the commit point: it is written after the core copy, both migration stages, skill reconciliation and the CLI cutover, so every earlier failure rolls back and an interrupted run resumes as an ordinary upgrade whose recorded migrations are skipped. `force: true` re-applies only a source whose version and core already match the installed Core; its `migrations` payload is empty, because a recorded migration never re-runs. A same-version source whose core differs re-applies without `force` and reports a `core_mismatch` warning. A run that will be skipped never prepares the global CLI cutover: both upgrade routes run that whole-registry preflight only after the content guard and the same-version decision, so a stale registry row cannot turn an "already at" install into a refusal, and a preflight failure or unacknowledged cutover is a no-effect `cutover_preflight` error (JSON under `--json`). `install.sh` shows the preview's diagnostics when it is refused and treats a preview with no result as an error rather than re-applying. A source older than the recorded content (the higher of the installed `VERSION` and the highest migration ledger record) is refused as a no-effect `conflict` error, with or without `force`; the message names a source route at or above the content version and never `brain upgrade`. A source or installed `VERSION` that is not strict `X.Y.Z` is refused the same way (`version_unreadable`), as is a migration ledger that is present but cannot be read (`ledger_unreadable`; the message names the file and the recovery routes), because seeding would otherwise overwrite it; a missing ledger is no records. After the commit, a failed `VERSION` write (`version_commit`) is a partial result whose next action is to rerun the same upgrade; a `VERSION` that is written but whose directory could not be fsynced is a `version_commit_not_durable` warning and the run continues; a failed router compile (`router_compile`) is a partial result whose next action is `runtime.refresh-router`. Before the commit, the original bytes of every vault path the run may change are journalled write-ahead under the machine state home (an absolute `$XDG_STATE_HOME`, else `~/.local/state`, then `brain/upgrade-journals/`), so a killed run is rolled back by the next upgrade from the same journal an in-process failure uses. That restore is an effect of its own: the run reports `recovered_interrupted_upgrade` (`follow_up_required`) and a `recovery` summary, the launcher records an `upgrade-recovery:<journal>` committed effect, and a run that then refuses or skips is a `partial` result rather than a no-effect error. Bytes the restore would replace or remove that differ from the journal (edits made after the kill, or the killed run's own half-applied writes) are first copied to `brain/upgrade-recovery/` under the same state home, with a manifest, and the warning names that directory. A dry run reports that the restore will happen first, previews the migrations the restored ledger will rerun, and writes nothing. A leftover journal is classified by `VERSION`: one whose version-changing run `VERSION` already witnesses is discarded (`upgrade_journal_discarded`); one whose old version is the installed one is restored; any other pairing is a no-effect `journal_stale` refusal. The upgrader takes the vault mutation lock once, before the recovery, and holds it through the guards, the pre-commit span and the commit; a lock it cannot take is a no-effect `vault_busy` refusal, a journal that cannot be read or names another vault is a no-effect `journal_unreadable` refusal whose message names the journal and the recovery choices, and a journal that cannot be opened (or that an earlier run could not remove, `upgrade_journal_not_discarded`) is a no-effect `journal_unavailable` refusal. A refused, busy or skipped run leaves the vault byte-identical, apart from the lock endpoint, when no journal was present. The upgrader's warnings reach the launcher result: `core_mismatch` (local edits under `.brain-core/` are overwritten), `interrupted_previous_upgrade` (a `running` upgrade log with no journal to restore) and `recovered_interrupted_upgrade` as `follow_up_required`, `version_commit_not_durable` and the remaining diagnostics as `degraded_capability`, each message prefixed with the upgrader's own code.

### Upgrade and the shared CLI

Both upgrade routes, launcher `brain upgrade` (version 6) and standalone `upgrade.py`, make the one refresh decision through the upgrader's preparation step: after the content guard and the same-version decision, before any write. The probe, decision and preflight therefore run only for a run that will apply, so a refusal changes nothing, and the install is the transaction's commit step, so a failed install rolls the Core back with it and the result is a no-effect error naming the failure. Without a request, the CLI is refreshed when it bundles an older Core than the source (`refresh`) or is structurally damaged (`repair`), through the whole-registry preflight; a CLI bundling the same or a newer Core is kept after the selected Brain's own preflight (`current`), which refuses a vault with no registry row and names its `brain register` command; a CLI whose version report cannot be read refuses the upgrade until it is replaced or skipped. An upgrade never installs a missing CLI unless `replace_cli` asks (`not_installed`, which, like a skipped CLI, runs no preflight); with that request it installs one at the default location. A refresh of a CLI reached through a symlink that is not one of the install locations is refused before any change, naming the real path and `skip_cli`, because the install replaces the binary in place. `replace_cli: true` (`--replace-cli`) forces the refresh at the same version. `skip_cli: true` (`--skip-cli`; the installers pass their own skip through) keeps the CLI and runs no preflight: the CLI is only probed, and one it leaves behind, damaged or unreadable is a `follow_up_required` warning whose fix is to rerun without `skip_cli`. Skip and replace conflict. A run with no preflight reports a `preflight` that classifies no Brain (`registry_complete: false`, no selected or classified Brains).

A run whose Core is already current (`skipped`, or a same-version run that only reconciles) has no transaction to install a refresh in, so it never refuses over one: it only probes and decides, with no registry preflight, and reports a CLI that needs a refresh as a `follow_up_required` warning naming the run that re-applies Core and refreshes the CLI together from the same source. A skipped CLI is judged there as if it were refreshed when needed, so the warning names that one run rather than a rerun without `skip_cli`. `install.sh` passes these warnings on when its preview finds the Brain already current. The launcher names `brain upgrade --vault PATH --request-json` with `force: true` and the run's `version` (an acquired release) or `source_root`; standalone `upgrade.py` names itself with `--source` and `--force`, or, for an acquired source the installer deletes afterwards, `brain upgrade --vault PATH --request-json` with `force: true` and that release's `version`. The launcher result's `shared_cli` step, last in `post_commit_reconciliation`, says what happened: planned in a dry run, changed after a refresh, no-op when the CLI was current, skipped, not installed or left by a current Core. A refresh adds `file:` and `directory:` committed effects and sets `cli_distribution_fingerprint`. If the commit's branch check refuses after the CLI was installed, the refusal keeps the `cutover_commit` record and names the CLI binary and distribution among its `recovery_paths`, and the launcher reports an unknown outcome with those paths.

Standalone `upgrade.py` acts on the CLI this machine runs: the `brain` on `PATH`, else `~/.local/bin/brain` (Windows: `brain.cmd` under `%LOCALAPPDATA%\Programs\Brain\bin`), else `/usr/local/bin/brain`; the hand-off uses the same locator. When the CLI a route would refresh is one of several installed, the refresh is refused before any change (and before the floor acknowledgement is asked) until one remains; keeping or skipping the CLI is not. Both upgrade routes, the hand-off's launcher included, apply this. A `PATH` entry that links to an install location is named by that location. Its JSON adds `cli_refresh` with the `decision`, the CLI path and the warnings, which also join `warnings`. A source without its CLI distribution (no `cli/` beside `src/brain-core`) cannot decide, so the CLI is kept and `cli_refresh` warns that it was not checked. With managed approvals present, `upgrade.py` hands the upgrade to the selected source's own launcher with the user's `replace_cli` and `skip_cli` unchanged; that launcher makes the decision. Because the hand-off's output is captured, an interactive run first runs the source preflight only to ask for the floor acknowledgement, and passes `acknowledge_global_cli_cutover: true` only for the user's flag or their yes, never because nothing needed it; `--unattended`, `--dry-run` and a non-interactive run never prompt, and the launcher reports the acknowledgement it needs. A source without its CLI distribution cannot hand off and stops before invoking anything. A dry run of either route never prompts.

The post-commit workspace phase applies the target Core's rules. A launcher `brain upgrade` whose source is not the running CLI's own distribution (an acquired release or an explicit `source_root`) runs in a child process of that source, whose imports are the source's, and `upgrade.py`'s phase invokes the source's launcher; so the phase runs the same code the refresh installs.

After provisioning the target managed runtime, upgrade invokes the compatible machine CLI's ownership migration and Brain-breadth MCP repair. This covers shared user MCP registration even when the vault has no project MCP registration, and the selected Brain's registered external targets. MCP registration or readiness failure is a known partial outcome with explicit effects and recovery guidance, not a false success. Upgrade then starts or joins the selected Brain's canonical runtime warm-up and waits for a recorded `ready` state. Its read-only machine inspection recommends explicit runtime removal only when both persisted MCP registration coverage and live-process inspection permit it.

### Upgrading every Brain

`brain upgrade --all` (request `scope: "all"`, which a CLI that predates `--all` passes through as `brain upgrade --request-json '{"scope":"all"}'`) upgrades every registered local Brain whose Core is below the target, from one source and with the same request fields as a single upgrade. It takes no `--vault`, `--brain` or `--workspace`, and `--all` belongs to `brain upgrade` alone. Brains at the target, Brains newer than it, stale rows and Brains whose `VERSION` cannot be read are not in the run.

The run first commits one shared CLI refresh as a step of its own, decided as for a single upgrade (`skip_cli` and `replace_cli` apply). A refresh runs the whole-registry preflight, whose `selected_brain_ids` are the Brains in the run: a Brain in the run needs no `acknowledge_global_cli_cutover` when the refresh raises the floor, because the run upgrades it. Stale rows and unreadable Brains are warnings unless the floor rises, when they must be excluded with `excluded_stale_brain_ids`, and a Brain newer than the source refuses the refresh. A run that keeps the CLI still classifies the whole registry to find its Brains, but refuses nothing for the CLI's sake: a newer Brain is left out, and the floor does not move. A refused or failed refresh is the run's no-effect or unknown-outcome error, and no Brain is upgraded.

Each Brain in the run then gets its own checked transaction, under its own invocation ID and outcome receipt, with its own selected-Brain preflight beside the CLI the refresh left (none when the CLI is skipped or not installed). A committed refresh also records its own receipt, under the run's invocation ID with `-cli-refresh` appended. The refresh is tied to no Brain: a Brain that rolls back leaves the refreshed CLI in place, and a failed Brain does not stop the others. A dry run plans the refresh and previews every Brain, and changes nothing.

The result has a null `vault_root`, and its Brain-level counts and migrations are empty. Its `preflight` and `cli_distribution_fingerprint` describe the refresh. `post_commit_reconciliation` starts with `shared_cli` (and `cli_backup_cleanup` when old CLI backup material could not be removed), then gives one `brain_upgrade:ID` step per Brain, whose message starts with its outcome, each followed by that Brain's own steps as `ID:step`. `followups` carries each Brain's own follow-ups as `ID:followup`. Every Brain that did not upgrade adds one more:

- `reconcile_upgrade:ID` (reason `needs_reconciliation`) when its Core committed but its reconciliation did not finish. Its command is that reconciliation's next step: `brain runtime refresh-router --brain ID` after a failed router compile, the same upgrade again when `VERSION` was not written, and otherwise `brain doctor --brain ID`, which reports each remaining problem with its fix. It never names a re-upgrade of a committed Core for any other reason.
- `retry_upgrade:ID` otherwise, whose command upgrades that Brain alone from the same source with the run's choices (`brain upgrade --brain ID --request-json …`). Its reason is `recovery_only` when that Brain's Core is still below the floor the shared CLI enforces, so nothing becomes recovery-only silently, and `not_upgraded` otherwise.

The run's own keys contain an underscore, which no Brain ID can, so they never collide with a Brain's own steps or follow-ups. Each Brain's warnings carry its ID.

When every Brain upgraded the run is `ok`. When every outcome is known but a Brain did not upgrade, or old CLI backup material remains, the run is `partial` if anything was committed and a no-effect `conflict` otherwise. Either way the whole result is in `error.details.progress`, `error.details.brains` lists each Brain's typed record (`brain_id`, `outcome` and `recovery_only`), and the message names each Brain that did not upgrade with its next step. The outcomes are `upgraded`, `planned`, `current`, `partial` (known effects with follow-up: a committed Core with reconciliation left, or a rollback that left recovery material), `failed` (rolled back or refused, with no effect) and `unknown`. When any Brain's outcome is unknown, the run's outcome is unknown too: it is a `command_outcome_unknown` error whose run receipt is `unknown`, so a managed-approval transition is kept for recovery rather than widened. Its message lists the Brains under each outcome and names the refresh's receipt and every Brain's receipt; those receipts keep what is known. Every Brain whose outcome is unknown is named with the invocation to inspect first.

With no Brain below the target the run is already current, as a single upgrade can be: it installs no refresh, never refuses over one, and warns about a CLI that needs one, naming the forced re-apply of a Brain at the target that installs it. With managed approvals, the run's approval transition covers every registered Brain whose readable Core is below the target.

## MCP registration and repair

`mcp.configure` v4 requires `client`: `claude`, `codex`, `grok`, or `all` (v4: a workspace bound to a Brain whose vault registry row is no longer canonical refuses, with that row's recovery).
Claude supports `project`, `local`, and `user`; Codex and Grok support project
and user only. `all` with local scope selects Claude and reports the exclusions.
Configuration never creates a workspace binding or changes the machine default.

```bash
brain mcp configure --request-json '{"client":"all","scope":"user"}' --json
brain mcp configure --workspace /path/to/project --request-json '{"client":"claude","scope":"project"}' --json
brain mcp configure --request-json '{"client":"all","scope":"user","action":"remove"}' --json
brain mcp repair --request-json '{"scope":"user"}' --json
brain mcp repair --workspace /path/to/project --json
brain mcp repair --vault /path/to/brain --request-json '{"breadth":"brain"}' --json
brain mcp repair --request-json '{"breadth":"machine"}' --json
```

User configuration/removal/repair needs no selected or healthy Brain. It manages
the connection, not target readiness. Workspace repair (the default breadth)
repairs recorded projections against an existing runtime. Brain breadth also
reconciles that Brain's runtime, vault-self and all registered targets; machine
breadth composes all registered local Brains. Both include recorded shared user
projections once. Broad requests omit client/scope filters. `--dry-run` reports
the same admitted workset without writes. Results separate native scope, repair
breadth, target paths, runtime steps and known file effects.

Repair restores missing owned files but never installs an unselected client.
Unowned or modified Brain slots, damaged ledgers and missing reverse coverage
stop admission. A registered Brain or linked folder that is absent (unplugged or
moved) does not: Brain and machine breadth repair everything reachable and name
each absent location in a `follow_up_required` warning (`mcp.repair` version 4).
Reconnect it, or unregister it. While approval records exist, the approval
inventory, which needs every registered location, runs first, so the repair
still refuses with the same remedy. Uninstall and Brain unregistration need
every linked folder of the Brain they remove; while approval records exist,
the approval inventory runs first for them too and needs every registered
location. MCP migration and approval changes need every registered location.
Each refuses with that remedy. Unrelated native client settings
are preserved. Shared Claude hooks/bootstrap survive ordinary scope removal
while an admitted sibling or user route still needs them.

Brain unregistration (`brain unregister`) and stale-entry removal refuse surviving canonical
integrations or unowned native Brain slots. Remove those integrations explicitly,
or use composed Brain uninstall, before dropping their inventory root. CLI
replacement takes the same machine MCP registration lock as projection mutation, so
capability checks and cutover cannot race a new shared MCP registration.

### Migration and bootstrap recovery

Install CLI 4 before changing user ownership. Then inspect and migrate:

```bash
brain mcp migrate --dry-run --json
brain mcp migrate --json
brain mcp repair --request-json '{"breadth":"machine"}' --json
brain doctor --json
```

Migration admits exact recorded legacy claims, recovers known reverse targets,
and moves shared user claims into the machine ledger. When a record claims a
Claude bootstrap line from an earlier Brain release, the file's Brain-written
lines become one current line in place, and the rest of the file is kept. It
preserves custom or ambiguous state, including an edited recorded line, for
explicit resolution. Rerun migration to resume a journalled
interruption; do not delete its before/after evidence. Retired runtime references
remain protected until the persisted user command completes a normal MCP read
with the expected Brain identity. An unavailable Brain can therefore leave a
committed migration with verification still pending; the receipt reports partial
effects, not successful connectivity. Older Core direct user writers are not
supported after cutover, even where serving that Core remains compatible.

Brain preserves native client approval policy during migration,
configuration and repair. Codex's `default_tools_approval_mode`, tool allow/deny
lists and per-tool `approval_mode` are not transport ownership conflicts.
Claude permission/approval settings and Grok's sibling permission/UI tables
remain client-owned and unchanged. Changed commands, environment, routing and
unrecognised server options still require explicit resolution. Explicit server
removal removes its nested Codex policy along with that server; it does not
change sibling/global client permission settings.

User entries launch an absolute installed `brain mcp serve` command. The checked
distribution records its base Python separately from Brain managed runtimes.
Stdio startup neither searches PATH nor installs anything. If the recorded base
Python moves, reinstall from a complete source checkout with an explicit base
interpreter (outside a virtual environment):

```bash
/absolute/python3.12 cli/_distribution.py /path/to/source /path/to/prefix/bin/brain --bootstrap-python /absolute/python3.12
```

Repair guidance in `vault.check` and Doctor findings names catalogue commands:
the `brain --vault … <noun> <verb>` form when a launcher is on `PATH`, else the
vault's own `command.py` form; `brain session run -- brain … retrieval
repair-semantic` for the exceptional semantic repair; and for the machine-owned
`runtime` and `mcp` scopes the launcher form or, without a launcher,
`repair.py <scope>`. `migrate-legacy-installations` runs its `runtime` and
`mcp` steps through the launcher's own commands, each with its own receipt; the
linked workspace registry belongs to the Brain and is not part of it.

Use `brain.cmd` at the Windows destination. Doctor reports bootstrap availability
separately from MCP registration state. Successful repair does not certify a
running MCP connection. Inspect `brain_proxy_status({})` there and follow its
highest-priority `next_action`: repair external prerequisites, use eligible
`brain_proxy_refresh` or supported idle `brain_proxy_restart`, then resolve any
remaining host discovery through the host's exposed `tools/list` facility and
all pages. Brain command discovery and proxy recovery cannot refresh host tool
contracts. Reconnect when host refresh is unavailable/unverified or the diagnostic
requires a new connection, including incompatible earlier sessions, changed
targets and unsupported/failed image replacement. Pre-proxy failures require
external repair and host reconnect. CLI replacement refuses to remove stdio capability while persisted
user MCP registrations still depend on it.

## Installation

The installer writes a versioned distribution under the selected prefix and a small platform bootloader under `bin/`:

- Unix-like user install: `~/.local/bin/brain` and `~/.local/lib/brain-cli/6.3.2-<bundle>/`.
- Native Windows user install: `%LOCALAPPDATA%\Programs\Brain\bin\brain.cmd` and the adjacent `lib\brain-cli\6.3.2-<bundle>\` distribution.

The bundle discriminator includes Core version and a source-content digest, so an unchanged CLI component can safely coexist with another release bundle. The installed bootloader records that exact bundle; source launch uses its adjacent checkout. CLI component version, source identity and machine-local installed integrity are distinct.

The distribution contains the launcher application plus the Brain Core payload needed for install, upgrade and selected-Brain execution. Installation and replacement verify a content manifest and executable identity; failed replacement restores the proven old binary/distribution pair or retains recovery material and reports the outcome as unverified. Failed upgrade results carry every known absolute recovery path in the structural error and durable launcher receipt: residual staging material after a verified rollback is a known partial outcome, while unverified rollback remains outcome-unknown. Standalone human output lists the same paths before the failure message. Once the new pair is verified, failure or interruption while removing an old backup is committed post-upgrade recovery work and never rolls Brain Core back to an older version. Both the launcher result and standalone distribution JSON list the surviving `cleanup_recovery_paths`.

The bootloader requires Python 3.12 or newer. `BRAIN_CLI_VERSION` is `6.3.2`; `BRAIN_INSTALL_REF` is `v0.76.6`. Vault-local branch guards are supported from Core 0.76.4, with CLI lifecycle enforcement from CLI 6.3.2.

JSON command invocations validate the structural stdout envelope, including
command identity, version and exit category. Incidental child stderr does not
replace a valid result. Portable diagnostics may delegate an active semantic
check to the selected managed Python runtime.

## Native Grok setup

`brain install`, `brain mcp configure`, `brain agent-skill configure`,
`brain skill expose` and `brain skill unexpose` accept `"client":"grok"`;
`"all"` includes all three supported clients. `brain mcp repair` recognises
existing Grok project state, and recorded uninstall removes owned Grok files.
For the native paths, startup rule and preservation contract, see
[Grok client configuration](config.md#grok-client-configuration).

```bash
brain mcp configure --request-json '{"client":"grok","scope":"project"}' --dry-run --json
brain mcp configure --request-json '{"client":"grok","scope":"project"}' --json
brain agent-skill configure --request-json '{"client":"grok"}' --json
brain skill expose --request-json '{"name":"shaping","client":"grok","scope":"project"}' --json
brain mcp configure --request-json '{"client":"grok","scope":"project","action":"remove"}' --json
```

### Registered-folder metadata during upgrades

After compatible runtime provisioning, normal upgrade runs selected-Brain
registered-folder migration as a separately admitted local phase. Its external
folder effects and recovery are distinct from the vault-only journal and Core
VERSION commit. A folder failure does not roll back a committed Core upgrade;
inspect its partial/follow-up results and exact remediation. Direct machine
scope can cover all compatible registered Brains without upgrading their Core
installations. Unreachable or incompatible Brains leave explicit incomplete
coverage. Discovery scans only explicit roots and reports unknown registration
status when inventory coverage is incomplete; it never silently registers.
An upgrade's dry run previews this phase with the launcher's workspace
classifier, the target's workspace schema contract and a router compiled in
memory by the launcher's own Core, which in an upgrade is the selected
source's Core; nothing is written. That router is compiled from the Brain's
current sources, before the upgrade's pending migrations change them, so an
older Brain's stale router does not refuse a folder by itself, but a folder
that only a migration would make valid is still reported as refused. A Brain
whose router cannot be compiled for the preview is reported as a coverage gap
and its folders are not judged.

When the preview finds folders the real run would leave for follow-up, the
dry run still returns its plan (status `ok`, `planned`), because the real run
commits Core and returns `partial` with the same follow-up. A
`follow_up_required` warning summarises the causes and `followups` carries one
`workspace_folder:N` entry per refused folder with that folder's own command,
`workspace_coverage` or `previewed_phase:STEP` for other causes, and
`rerun_upgrade_preview`, the same upgrade's dry run for that Brain with the
run's source and choices (reason `previewed_follow_up`). In `brain upgrade --all`
each entry is prefixed with its Brain's ID.


## Published source selection and offline identity

Version probes read shipped metadata without loading live command owners or initialising machine services. They preserve the same text/JSON version information and do not select a Brain. Installation's CLI health-probe deadline is unchanged.

Normal remote installation selects latest published main and verifies its matching release tag. Exact selection uses `bash install.sh --version X.Y.Z` or native Windows `-Version X.Y.Z`; `latest` is also accepted. Local installers without a selector use their adjacent checkout. Source is resolved once to a commit/tree and recorded in `.brain-source-receipt.json`; retries from that retained checkout verify the receipt without resolving latest again. The selected source supplies installer, template, Core and lifecycle code. Target provenance is recorded separately at `.brain/local/install-source.json`. Local modified/unpublished source is not certified by a version label. Downloads must remain available; this is not an offline-bundle guarantee.

`brain install` and `brain upgrade` accept `version` (latest or exact) or an explicit absolute `source_root` in request JSON, not both. Omission acquires latest published source.

Every route that installs or upgrades with the shared CLI (`install.sh`, `install.ps1`, `brain install` version 7, `brain upgrade` version 6, `upgrade.py` and standalone `cli/_distribution.py`) makes one refresh decision. It probes the installed CLI with `brain version --json`. Absence and structural launcher damage refresh it, and so does a bundled Core (`distributed_with_core_version`) older than the source's. A CLI 1.x, which answers with a single `brain X.Y.Z` line, counts as older. A CLI bundling the same or a newer Core is preserved, because a refresh only moves forward. `replace_cli: true`, Unix `--replace-cli` or Windows `-ReplaceCli` forces a same-version refresh through existing ownership/approval/rollback guards, but is refused when the installed CLI bundles a newer Core than the source. An absent, damaged or unreadable CLI may still be replaced, with a warning naming why it could not be read. Without that request, permission errors, timeouts, operation errors and an unreadable version report never authorise a refresh: the CLI is preserved and the refusal names why. `skip_cli` changes nothing but warns about a CLI it leaves damaged, unreadable or bundling an older Core. An upgrade refreshes the CLI it finds but does not install a missing one unless asked (see [Upgrade and the shared CLI](#upgrade-and-the-shared-cli)).

A refresh runs the whole-registry preflight before any change; an upgrade that keeps the CLI preflights only its own Brain, and one that skips the CLI or whose Core is already current preflights nothing. A registered local Brain newer than the source refuses a refresh, as does an unreadable or newer-schema registry. The refresh raises the floor when the source's `full_support_core_version` is above the one the installed CLI enforced. A version 1 `brain.version` report's floor was advisory, so such a CLI counts as the command-interface boundary (0.55.0), as does an absent or unreadable one.

When the floor rises, other registered Brains below the new floor refuse the refresh until they are upgraded or acknowledged with `acknowledge_global_cli_cutover`; the refusal lists each with its `brain upgrade --brain ID` command, and `brain upgrade --all`, which upgrades them together (see [Upgrading every Brain](#upgrading-every-brain)); acknowledged Brains become recovery-only. Stale registry rows and unreadable Brains must also be recovered or listed in `excluded_stale_brain_ids`. An unreadable Brain is one whose `.brain-core/VERSION` exists but cannot be read or parsed; its fix is repairing that file's permissions or reinstalling its Core, not `brain registry remove-stale`. When the floor does not rise, neither rule applies. Stale rows and unreadable Brains are then `follow_up_required` warnings naming their fix, and the refresh proceeds. The Brain the run acts on is never excluded: if its own `VERSION` is unreadable, the run is refused.

The preflight reports `previous_full_support_core_version`, `full_support_core_version`, `floor_raised` and `registry_warnings`. Its CLI 2 cutover surfaces (`removed_surfaces` and the user-registration restart action) appear only when the installed CLI predates 2.0.0 or is unreadable. `brain install` reports the decision as its first step, `shared_cli`, in both the preview and the run, so a preview meets the same refusal.

Standalone `cli/_distribution.py` takes `--when-needed` (refresh when needed; without it, replace), `--acknowledge-global-cli-cutover` and repeated `--exclude-stale-brain ID`. It prints warnings to stderr. It exits 3 (`EXIT_REFRESH_REFUSED`) when a refresh is refused before any change, by the preflight or as a backward replacement, and 1 on any other failure. Its JSON names the `decision`: `install`, `repair`, `refresh`, `replace` or `current`.

First CLI bootstrap failure stops before creating a target vault with retry/repair guidance; later runtime and optional MCP steps retain their separate partial-install outcomes.

`brain --version` and `brain version --json` work before vault attachment, discovery, managed runtime provisioning, approval-state reads or network use (supported local Python is required). They report `cli_version`, `distributed_with_core_version` and `full_support_core_version`; JSON retains catalogue diagnostics. `full_support_core_version` is the CLI's support floor: always a concrete version, raised only by deliberate decision with changelog rationale. `brain.version` version 2 marks that floor as enforced; a version 1 report's floor was advisory. A Brain below the floor is recovery-only (see [Launcher recovery and old Brains](#launcher-recovery-and-old-brains)); anyone who needs an older Core pins an older CLI.

Support from the floor upwards is checked on every commit. `make test` checks the CLI against the recorded contract of each released Core version from the floor up to the version this CLI is distributed with; every released version below that one must have a recorded set. Every request it sends must satisfy that release's published request schemas and `command.py` flags, and its readers must accept that release's recorded responses and Brain state. When a change breaks a supported Core, the fix is a compatibility shim or a deliberate floor raise. The covered surface is listed in [CLI compatibility fixtures](../CONTRIBUTING.md#cli-compatibility-fixtures).

Explicit `skip_cli: true` (Unix `--skip-cli`, Windows `-SkipCli`) suppresses global CLI bootstrap and replacement, including delegated managed installation. `brain install` still reports an installed CLI it leaves damaged, unreadable or bundling an older Core as a `follow_up_required` warning, never silent drift. Skip and replace are conflicting requests. MCP scope/client choices apply to fresh installs; upgrades reconcile existing registrations and do not require those unused fresh-install choices. Non-install machine commands require an installed CLI rather than implicitly bootstrapping one.


### CLI pipe encoding and pinned Windows retries

Public `--json` output uses ASCII-escaped JSON, preserving Unicode values after
JSON decoding even when native Windows pipes use an ANSI codepage. Internal
selected-Brain command, discovery and selected-source lifecycle subprocesses pair child-only
`PYTHONIOENCODING=utf-8` with explicit UTF-8 decoding in the parent. This does
not change global UTF-8 mode or filesystem/text-file encoding defaults.

After a failed acquired-source install or upgrade, the retained-source retry
keeps its source pin, destination selectors, working directory and relevant
Brain environment selectors. Native Windows instructions use PowerShell and
pipe the ASCII JSON request to `--request-json -`, avoiding JSON quoting through
the `.cmd` launcher. Replace the operator-key placeholder with the original key
when present; inspect the original outcome before retrying a mutation.

Selected-source lifecycle delegation preserves the original Brain/workspace environment selectors as explicit handoff inputs. Code-origin variables are rebuilt for the selected snapshot; unrelated machine-command delegation still removes ambient destination selectors.

### Configure a vault's optional branch guard

Inspect the selected vault with `brain vault read-config --json`. Then invoke
`brain vault configure-branch-guard --request-json` with an explicit JSON object:

```json
{"allowed_branches":["dev/recipromancer"],"expected_revision":"missing"}
```

Use the actual `branch_guard.local_config_revision` returned by inspection;
`missing` applies only when the local file is absent. To disable, explicitly
supply `"allowed_branches": null` with the current revision. This Maintainer
command is also available through MCP `vault_configure-branch-guard`, direct
`command.py vault configure-branch-guard` and the typed Python request façade.
All routes select the vault through existing selectors, with no new target field.

The local configuration wrapper also supports
`configure.py branch-guard --allowed-branches '["dev/recipromancer"]'
--expected-revision <revision>`. Explicit `--interactive` offers the current
named branch only inside Git; declining writes nothing. Noninteractive calls
never choose a branch automatically. See [configuration](config.md#vault-local-git-branch-guard).
