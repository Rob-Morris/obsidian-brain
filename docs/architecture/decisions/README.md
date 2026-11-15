# Design Decisions

Brain-core is built on a foundation of explicit architectural decisions. Each decision is documented in its own file with context, rationale, and implementation notes. This directory serves as an index to those decisions.

## Purpose

Each DD captures the reasoning behind an architectural decision at the time it was made — the alternatives considered, the constraints, the trade-offs. That reasoning is the thing only DDs carry, and it is frozen. Living docs in `docs/functional/` and `docs/architecture/` describe how the system works today; DDs explain why it ended up that way.

## Conventions

**Body is immutable.** The Context, Decision, Alternatives, and Consequences sections of a DD are never rewritten. If behaviour changes, write a new DD that supersedes or extends the old one. The historical reasoning stays intact — it is expensive to reconstruct and impossible to recover once overwritten.

**Header metadata is navigational and may be updated.** A DD's top-of-file metadata block may carry `Status`, `Supersedes`, `Superseded by`, and `Extended by` lines. These are pointers between decisions, not rewrites of them. Update them when a new DD lands that changes the relationship.

**This index is the current-state map.** The Status column below is authoritative for whether a decision is live, superseded, or proposed. The topic map at the bottom groups related decisions for discovery. When in doubt, start with the topic map.

### Writing a new DD

1. Use the next available number (`dd-NNN-slug.md`).
2. Start with `# DD-NNN: Title`, then a `**Status:**` line. Add `**Supersedes:**` or `**Extends:**` if applicable.
3. Include sections: Context, Decision, Alternatives Considered, Consequences. Add Implementation Notes if useful.
4. Reference prior DDs in the Context section — new DDs point backward.
5. Add a row to the chronological table below.
6. Update any predecessor DD's header metadata with `**Extended by:** DD-NNN` or `**Superseded by:** DD-NNN`.

### Header format

```
# DD-NNN: Title

**Status:** Proposed | Accepted | Implemented (vX.Y.Z) | Superseded by DD-YYY (vA.B.C)
**Supersedes:** DD-AAA, DD-BBB        ← optional, when this DD replaces earlier ones
**Extends:** DD-CCC                   ← optional, when this DD was built atop another
**Extended by:** DD-DDD, DD-EEE       ← optional, added later when successors land
```

---

## Chronological Index

| DD | Summary | Status | File |
|---|---|---|---|
| DD-001 | Drop version from wikilink paths | Implemented (v0.3.0) | [dd-001](dd-001-drop-version-wikilinks.md) |
| DD-002 | Scripts ship inside `.brain-core/`, not as a plugin | Accepted | [dd-002](dd-002-scripts-in-brain-core.md) |
| DD-003 | CLI delegates to scripts, never contains unique logic | Accepted | [dd-003](dd-003-cli-delegates-to-scripts.md) |
| DD-004 | Obsidian plugin absorbs frontmatter timestamps | Proposed | [dd-004](dd-004-plugin-frontmatter-timestamps.md) |
| DD-005 | Obsidian plugin has its own TypeScript implementation | Accepted | [dd-005](dd-005-plugin-typescript.md) |
| DD-006 | Mobile is first-class | Accepted | [dd-006](dd-006-mobile-first-class.md) |
| DD-007 | Dual implementation with shared test fixtures | Accepted | [dd-007](dd-007-dual-implementation.md) |
| DD-008 | Compiled router as foundation | Implemented (v0.5.0) | [dd-008](dd-008-compiled-router.md) |
| DD-009 | Router-driven checks (no separate check config) | Implemented (v0.9.11) | [dd-009](dd-009-router-driven-checks.md) |
| DD-010 | Brain MCP server in `.brain-core/brain_mcp/` | Implemented (v0.7.0) | [dd-010](dd-010-mcp-server.md) |
| DD-011 | MCP server exposes 2 tools with enum parameters | Superseded by DD-025 | [dd-011](dd-011-two-mcp-tools.md) |
| DD-012 | Lean router — always-rules only, conditional triggers co-located | Accepted | [dd-012](dd-012-lean-router.md) |
| DD-013 | Compiled router required for tools; markdown fallback for agents only | Accepted | [dd-013](dd-013-compiled-router-required.md) |
| DD-014 | MCP server auto-compiles on startup | Implemented (v0.7.0) | [dd-014](dd-014-auto-compile.md) |
| DD-015 | Single-line install — never require changes to AGENTS.md | Implemented (v0.4.0) | [dd-015](dd-015-single-line-install.md) |
| DD-016 | Filesystem-first artefact discovery | Implemented (v0.5.0) | [dd-016](dd-016-filesystem-first.md) |
| DD-017 | Shorthand trigger index with gotos | Implemented (v0.4.0) | [dd-017](dd-017-shorthand-triggers.md) |
| DD-018 | Taxonomy index dropped — filesystem is the index | Implemented (v0.4.0) | [dd-018](dd-018-no-taxonomy-index.md) |
| DD-019 | Succinct readme pattern for lean discovery guides | Implemented (v0.4.0) | [dd-019](dd-019-succinct-readme.md) |
| DD-020 | 3 MCP tools: brain_read + brain_search + brain_action | Superseded by DD-025 | [dd-020](dd-020-three-mcp-tools.md) |
| DD-021 | Optional Obsidian CLI integration — CLI-preferred, agent-fallback | Implemented (v0.8.0) | [dd-021](dd-021-obsidian-cli.md) |
| DD-022 | Obsidian CLI is internal to MCP; agents use CLI directly only when MCP unavailable | Accepted | [dd-022](dd-022-cli-internal.md) |
| DD-023 | init.py setup script with registration scopes | Superseded by DD-055 | [dd-023](dd-023-init-script.md) |
| DD-024 | Core skills in .brain-core/skills/ | Implemented (v0.10.0) | [dd-024](dd-024-core-skills.md) |
| DD-025 | 5 MCP tools: privilege split for granular permissions | Implemented (v0.11.0) | [dd-025](dd-025-privilege-split.md) |
| DD-026 | MCP response readability: plain text over JSON blobs | Superseded by DD-061 (v0.64.2) | [dd-026](dd-026-response-readability.md) |
| DD-027 | MCP tool resilience conventions | Accepted | [dd-027](dd-027-tool-resilience.md) |
| DD-028 | Version drift detection — exit code 10 + proxy restart | Implemented | [dd-028](dd-028-version-drift-detection.md) |
| DD-029 | Archive architecture — `_Archive/{Type}/{Project}/` with date prefix | Implemented | [dd-029](dd-029-archive-architecture.md) |
| DD-030 | Terminal status auto-move to `+Status/` subfolder | Implemented | [dd-030](dd-030-terminal-status-auto-move.md) |
| DD-031 | Path security model — bounds, allowlist, brain-core protection | Implemented | [dd-031](dd-031-path-security-model.md) |
| DD-032 | Three-layer config merge — template → vault → local | Implemented | [dd-032](dd-032-three-layer-config-merge.md) |
| DD-033 | Operator profiles — reader/contributor/operator with SHA-256 keys | Implemented | [dd-033](dd-033-operator-profiles.md) |
| DD-034 | Wikilink resolution strategy — multi-strategy cascade | Implemented | [dd-034](dd-034-wikilink-resolution.md) |
| DD-035 | Incremental index updates — dirty flag + pending queue + TTL | Implemented | [dd-035](dd-035-incremental-index-updates.md) |
| DD-036 | Safe write pattern — tmp + fsync + rename | Implemented | [dd-036](dd-036-safe-write-pattern.md) |
| DD-037 | Generous filename matching — preserve Unicode, strip only unsafe chars | Implemented | [dd-037](dd-037-generous-filename-matching.md) |
| DD-038 | Unified session bootstrap — one model, JSON + markdown renderers, thin index | Implemented (v0.25.0) | [dd-038](dd-038-unified-session-bootstrap.md) |
| DD-039 | Multi-client MCP install keeps native client scopes | Accepted | [dd-039](dd-039-multi-client-mcp-install-scopes.md) |
| DD-040 | Workspace architecture — hub, registry, manifest, session wiring | Implemented (v0.27.5) | [dd-040](dd-040-workspace-architecture.md) |
| DD-041 | Canonical living-artefact key convention — `key:` field, `{type}/{key}` lookup, explicit `parent:` ownership | Implemented (v0.31.0) | [dd-041](dd-041-canonical-key-convention.md) |
| DD-042 | Mtime-signature staleness fast-path — stat directories before walking | Implemented (v0.31.1) | [dd-042](dd-042-mtime-signature-staleness-fast-path.md) |
| DD-043 | Bootstrap launchers and managed runtimes | Implemented (v0.32.6) | [dd-043](dd-043-bootstrap-launchers-and-managed-runtimes.md) |
| DD-044 | MCP tool metadata contract — living functional doc, DD rationale | Implemented (v0.33.0) | [dd-044](dd-044-mcp-tool-metadata-contract.md) |
| DD-045 | MCP mutation surface split — `brain_move`, residual `brain_action`, scripts-only admin | Implemented (v0.33.0) | [dd-045](dd-045-mcp-mutation-surface-split.md) |
| DD-046 | Park unfinished `brain_process` / embeddings work off-main until it is ready to ship | Implemented (v0.33.0) | [dd-046](dd-046-park-brain-process-off-main.md) |
| DD-047 | Keep the parked `brain_process` branch explicitly unreleased while aligning with `v0.33.0` conventions | Accepted | [dd-047](dd-047-brain-process-parked-branch-conventions.md) |
| DD-048 | Central managed runtime, content-addressed by `requirements.txt` (`~/.brain/venvs/<py>-<sha>/`) | Accepted (v0.37.0) | [dd-048](dd-048-central-managed-runtime.md) |
| DD-049 | Brain CLI as thin dispatch layer (versioned independently from brain-core) | Accepted (v0.38.0) | [dd-049](dd-049-brain-cli-thin-dispatch.md) |
| DD-050 | Unified closure-status vocabulary — `deprecated` + `parked` across all lifecycle types, reason in callout | Implemented (v0.43.0) | [dd-050](dd-050-closure-status-model.md) |
| DD-051 | Workspace-owned binding and workspace-aware MCP; `setup workspace` / `configure ...` cutover | Accepted | [dd-051](dd-051-workspace-owned-binding-and-workspace-aware-mcp.md) |
| DD-052 | Unified Brain resolution ladder — ordered rungs, stale-terminates, demoted `BRAIN_VAULT_ROOT`, machine default, pure resolver | Implemented (v0.45.0) | [dd-052](dd-052-unified-brain-resolution-ladder.md) |
| DD-053 | Explicit vault-self flag (rung 1) + unified `.brain-core/VERSION` vault predicate single-sourced in `_common`; vault-self install mode, refuse-guard, exclusive install scope; sign-off refinements — Decision-#2 anchor hard-error, DD-049 dispatch surface includes `setup` | Implemented (v0.47.0, refined v0.48.0) | [dd-053](dd-053-explicit-vault-self-flag-and-unified-predicate.md) |
| DD-054 | Machine-level resolution runtime for non-MCP `brain session` bootstrap; no unrelated Brain execution, stdlib-only deployed resolver, structured pre-vault degraded payloads | Accepted | [dd-054](dd-054-machine-resolution-runtime.md) |
| DD-055 | Retire init.py and consolidate transport CLI onto configure | Accepted | [dd-055](dd-055-retire-init-configure-transport.md) |
| DD-056 | Lifecycle metadata is authoritative; explicit handlers own derived mutations and Doctor repairs external drift | Implemented (v0.52.0) | [dd-056](dd-056-authoritative-lifecycle-metadata.md) |
| DD-057 | Public `shape` action with a lifecycle-safe internal shaping-session primitive | Implemented (v0.53.0) | [dd-057](dd-057-shaping-session-boundary.md) |
| DD-058 | Claude/Codex discovery adapters load version-matched workflows from the active Brain | Implemented (v0.53.0) | [dd-058](dd-058-active-brain-skill-adapters.md) |
| DD-059 | Narrow scoped attachment upload boundary under `_Assets/Attachments` | Implemented (v0.53.4) | [dd-059](dd-059-attachment-upload-boundary.md) |
| DD-060 | Preserve recovery guidance when MCP clients degrade nested schemas | Implemented (v0.54.0) | [dd-060](dd-060-degraded-mcp-schema-recovery.md) |
| DD-061 | Typed selected-Brain command application boundary | Implemented (v0.54.1; extended v0.54.2–v0.54.48) | [dd-061](dd-061-typed-command-application-boundary.md) |
| DD-062 | Ceiling-visible catalogue with independent exact access leases | Superseded by DD-073 (v0.68.0) | [dd-062](dd-062-ceiling-visible-catalogue-and-access-leases.md) |
| DD-063 | Discovery shaping may preserve enduring lifecycle status | Implemented (v0.58.0) | [dd-063](dd-063-taxonomy-declared-shaping-status-behaviour.md) |
| DD-064 | Document mutations use intent-specific commands and exact revisions | Implemented (v0.59.0) | [dd-064](dd-064-document-mutation-intents-and-revisions.md) |
| DD-065 | Naive agent bootstrap is correctness-scoped, policied and enforced | Implemented (v0.59.1) | [dd-065](dd-065-naive-agent-bootstrap-policy.md) |
| DD-066 | Domain language for launcher commands | Implemented (v0.60.0) | [dd-066](dd-066-domain-language-for-launcher-commands.md) |
| DD-067 | Always-on content-free operational diagnostics logging | Implemented (v0.61.0) | [dd-067](dd-067-operational-diagnostics-logging.md) |
| DD-068 | Skill ownership is separate from source and client exposure | Implemented (v0.62.0) | [dd-068](dd-068-git-backed-skill-sources-and-managed-exposure.md) |
| DD-069 | Portable shaping is composed with a narrow Brain adaptor | Implemented (v0.62.2) | [dd-069](dd-069-portable-shaping-brain-adaptor.md) |
| DD-070 | The semantic encoder runs on onnxruntime, not torch | Implemented (v0.62.14) | [dd-070](dd-070-onnxruntime-semantic-encoder.md) |
| DD-071 | Temporal artefacts file flat under their type root or owner chain | Implemented (v0.67.0) | [dd-071](dd-071-flat-temporal-filing.md) |
| DD-072 | Migrations never touch definition files; definition sync owns convention updates | Implemented (v0.67.0) | [dd-072](dd-072-definition-convention-ownership.md) |
| DD-073 | Agent authorisation belongs to an MCP instance or explicit CLI job | Implemented (v0.68.0) | [dd-073](dd-073-instance-owned-agent-authorisation.md) |
| DD-074 | The MCP proxy owns idle server refresh and transport status | Implemented (v0.68.2) | [dd-074](dd-074-proxy-owned-server-refresh.md) |
| DD-075 | Bounded proxy replacement preserves stdio and ends exceptional consent | Implemented (v0.68.3) | [dd-075](dd-075-bounded-proxy-stdio-handoff.md) |
| DD-076 | Session-first routing with a maintained authored fallback | Implemented (v0.68.6) | [dd-076](dd-076-session-first-routing-and-maintained-authored-fallback.md) |
| DD-077 | One resolved dependency contract for contributors and managed runtimes | Implemented (v0.68.7) | [dd-077](dd-077-dependency-reproducibility.md) |
| DD-078 | Registration-driven MCP lifecycle and a stable user bootstrap | Accepted | [dd-078](dd-078-registration-driven-mcp-lifecycle.md) |
| DD-079 | One proxy transport owns blocked startup and recovery | Accepted | [dd-079](dd-079-unified-proxy-lifecycle.md) |
| DD-080 | Registration-driven managed client approvals | Accepted | [dd-080](dd-080-managed-client-approvals.md) |
| DD-081 | Named runtime interpreters through one launch owner | Accepted | [dd-081](dd-081-named-runtime-interpreters.md) |
| DD-082 | Check-driven maintenance with human decisions as the only state | Accepted | [dd-082](dd-082-check-driven-maintenance.md) |
| DD-083 | One home per register | Accepted | [dd-083](dd-083-one-home-per-register.md) |
| DD-084 | `VERSION` as the upgrade commit witness and the migration ledger | Accepted | [dd-084](dd-084-version-as-upgrade-commit-witness.md) |
| DD-085 | A write-ahead rollback journal makes a killed upgrade a failed one | Proposed | [dd-085](dd-085-upgrade-rollback-journal.md) |
| DD-086 | A dismissal needs something that can reopen it | Proposed | [dd-086](dd-086-dismissals-need-something-to-reopen-them.md) |
| DD-087 | Text files Brain cannot read | Accepted | [dd-087](dd-087-text-files-brain-cannot-read.md) |
| DD-088 | Workspace destination, defaults and relevance | Accepted | [dd-088](dd-088-workspace-destination-and-relevance.md) |
| DD-089 | Release source identity and shared CLI ownership | Accepted | [dd-089](dd-089-release-source-and-shared-cli.md) |
| DD-090 | Semantic relationships and selected history | Accepted | [dd-090](dd-090-semantic-relationships-and-history.md) |
| DD-091 | Invocation result navigation | Accepted | [dd-091](dd-091-invocation-result-navigation.md) |
| DD-092 | Long-operation health and development test control | Accepted | [dd-092](dd-092-long-operation-health-and-test-control.md) |
| DD-093 | Remote connections and trusted application composition | Accepted | [dd-093](dd-093-remote-connection-and-trusted-composition.md) |

---

## Topic Map

Related decisions grouped by domain. Arrows show supersede/extend chains.

- **MCP tool surface:** DD-010 → DD-044 → DD-060 → DD-061 → DD-062, DD-010 → DD-045 → DD-046 → DD-047, DD-045 → DD-057, DD-045 → DD-059, DD-011 → DD-020 → DD-025 → DD-045 → DD-061, DD-026, DD-027, DD-028, DD-073 → DD-074 → DD-075
- **Config & install:** DD-003 → DD-049 → DD-054, DD-049 → DD-055 → DD-058 → DD-068, DD-015, DD-023 → DD-039 → DD-043 → DD-048 → DD-049 → DD-054, DD-048 → DD-070, DD-048/DD-077 → DD-081, DD-023 → DD-055, DD-023/DD-039 → DD-051 → DD-055, DD-032, DD-033
- **Router & bootstrap:** DD-008, DD-009 → DD-071, DD-009 → DD-072, DD-012, DD-013, DD-014, DD-017, DD-019, DD-038 → DD-065 → DD-076, DD-042, DD-054
- **MCP lifecycle:** DD-043/DD-051/DD-052/DD-077 → DD-078; DD-073/DD-074/DD-075/DD-078 → DD-079
- **Registers:** DD-052/DD-078/DD-082 → DD-083 (DD-083 amends DD-051 §2 and DD-053)
- **Host approvals:** DD-073/DD-078 → DD-080
- **Security & integrity:** DD-031 → DD-059, DD-033 → DD-062 → DD-073, DD-036, DD-043, DD-067
- **Upgrade & migrations:** DD-036/DD-072/DD-083 → DD-084 → DD-085
- **Plugins & platforms:** DD-004, DD-005, DD-006, DD-007, DD-021, DD-022
- **Agent methodology:** DD-024 → DD-057 → DD-058 → DD-068 → DD-069, DD-057 → DD-063, DD-035
- **Workspaces:** DD-051 → DD-088 (destination/default selection, primary membership and historical relevance); DD-040 → DD-051 → DD-052 → DD-053 → DD-054 (DD-051 extends DD-023, DD-039, DD-040; DD-052 adds the runtime resolution ladder; DD-053 adds the explicit vault-self flag + the unified vault predicate single-sourced in `_common`, and — extending DD-049 — its sign-off refinements add the Decision-#2 anchor hard-error and record that the `brain` dispatch surface includes `setup`; DD-054 carries that ladder into no-MCP `brain session` through machine-owned resolution infrastructure; DD-055 retires the legacy `init.py` shell and consolidates transport CLI onto `configure`)
- **Artefact lifecycle & folder convention:** DD-029, DD-030 → DD-050 → DD-056 → DD-057 → DD-063, DD-030 → DD-071, DD-041 → DD-056, DD-072
- **Command application architecture:** DD-002 → DD-003 → DD-049 → DD-061 → DD-062, DD-049/DD-061 → DD-066, DD-045 → DD-061, DD-043/DD-061 → DD-082 → DD-086
- **Semantic relationships and history:** DD-090 (independent assertions, native occurrence identity, registered vocabulary, selected command history and recoverable publication; preserves DD-056/DD-088 native authority)

- **Release installation:** DD-077 → DD-089 (one selected source, independent shared CLI ownership and permanent publication identity).

- **Invocation delivery:** DD-061/DD-062/DD-073 → DD-091 (private result sessions, bounded delivery, live query freshness and exceptional-output continuation).
- **Long work and verification:** DD-028 → DD-092 (actual-child health, cooperative contributor test control and surviving development evidence; release gates remain complete).
- **Remote connections:** DD-061/DD-073/DD-091 → DD-093 (scoped trust, explicit remote authority and shared trusted composition; hosted delivery remains separately gated).
