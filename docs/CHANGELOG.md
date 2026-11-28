# Changelog

Follows a pre-1.0 [semver](https://semver.org/) policy: backward-compatible changes are patch; breaking Brain changes are minor; only fundamental model changes are major. Breaking Brain changes include vault-structure changes and breaking tool/script/MCP contract changes. Fundamental model changes are changes to the artefact model, router contract, or agent bootstrap/entry flow.

Version-by-version release history for Obsidian Brain. Every shipped version has its own file under `docs/changelog/`; milestone releases additionally have richer release files under `docs/changelog/releases/`.

Never edit past changelog entries. Only add new entries at the top.

## Unreleased

**Summary:** Protect embedded Brain checkouts with vault-local branch guards

- Add `vault.configure-branch-guard` and typed `vault.read-config.branch_guard`
  inspection; `.brain/local/config.yaml` owns the policy and whole-file CAS.
- Protect durable native/application/lifecycle phases with
  `_bootstrap.branch_guard.operation` and `checkpoint`, retaining context-loss
  evidence and refusing blind cross-branch rollback. Cache, receipt, registry
  and generated-client mechanisms remain available.
- Add optional `configure.py branch-guard --interactive`, check/Doctor findings,
  ignored-source warnings in `config.py` and application coverage in
  `tests/test_branch_guard_application.py`.
- Advance the MCP proxy to **0.10.14**: owned response-loss recovery accepts
  bounded branch-guard diagnostics from `invocation.read` v4 while preserving
  the exact legacy v3 receipt shape.
- Advance `cli/brain` and `cli/brain.cmd` to CLI **6.3.2** for lifecycle enforcement
  when shipped. Core remains **0.76.3** during development; the first enforcing
  Core is the **next release after 0.76.3**, not yet released. Existing older
  binaries do not enforce the policy. Promotion assigns the Core release version.

## Released versions

| Version | Date | Summary |
|---|---|---|
| [v0.76.6](changelog/v0.76.6.md) | 2026-11-28 | Migrate older top-level slug workspace bindings during upgrade |
| [v0.76.5](changelog/v0.76.5.md) | 2026-11-12 | Keep healthy MCP work running and control development tests |
| [v0.76.4](changelog/v0.76.4.md) | 2026-11-08 | Protect embedded Brain checkouts with vault-local branch guards |
| [v0.76.3](changelog/v0.76.3.md) | 2026-10-27 | Guard Brain file access and support unmanaged README edits |
| [v0.76.2](changelog/v0.76.2.md) | 2026-10-26 | Recover Doctor findings and bound CI fixture storage |
| [v0.76.1](changelog/v0.76.1.md) | 2026-10-24 | Keep scoped link checks bounded and MCP replies responsive |
| [v0.76.0](changelog/v0.76.0.md) | 2026-10-23 | Deliver compact byte pages through opaque result continuations |
| [v0.75.0](changelog/v0.75.0.md) | 2026-10-21 | Keep command output recoverable through private bounded result pages |
| [v0.74.1](changelog/v0.74.1.md) | 2026-10-21 | Add extensible semantic relationships and automatic artefact history |
| [v0.74.0](changelog/v0.74.0.md) | 2026-10-21 | Make exact-version installs reproducible without replacing shared CLIs |
| [v0.73.0](changelog/v0.73.0.md) | 2026-10-15 | Make workspace destinations, defaults and relevance explicit |
| [v0.72.0](changelog/v0.72.0.md) | 2026-10-14 | Separate workspace identity from folder registration |
| [v0.71.4](changelog/v0.71.4.md) | 2026-10-12 | Condition Codex MCP reconnect advice on pending tool discovery |
| [v0.71.3](changelog/v0.71.3.md) | 2026-10-11 | Guide MCP upgrade recovery with brain_proxy_status and one notice |
| [v0.71.2](changelog/v0.71.2.md) | 2026-10-10 | Clarify upgrade recovery storage and workspace locking |
| [v0.71.1](changelog/v0.71.1.md) | 2026-10-10 | Diagnose and repair unreadable Brain text |
| [v0.71.0](changelog/v0.71.0.md) | 2026-10-10 | Make maintenance explicit and upgrades recoverable |
| [v0.70.11](changelog/v0.70.11.md) | 2026-10-10 | Validate proposed versions during promotion |
| [v0.70.10](changelog/v0.70.10.md) | 2026-09-27 | Expose command.list call names and type lookup synonyms |
| [v0.70.9](changelog/v0.70.9.md) | 2026-09-26 | Clean promotion remnants with explicit ownership and safe retries |
| [v0.70.8](changelog/v0.70.8.md) | 2026-09-25 | Preserve calendar dates and preflight document writes |
| [v0.70.7](changelog/v0.70.7.md) | 2026-09-24 | Stage dev versions on unreleased with CI-gated promotion and recovery |
| [v0.70.6](changelog/v0.70.6.md) | 2026-09-21 | Keep approval journal ownership separate during CLI cutover |
| [v0.70.5](changelog/v0.70.5.md) | 2026-09-21 | Preserve equivalent TOML transport and reap proxy preflight children |
| [v0.70.4](changelog/v0.70.4.md) | 2026-09-20 | Make approval previews read-only and gate unsupported Codex CLI |
| [v0.70.3](changelog/v0.70.3.md) | 2026-09-20 | Manage Brain client approvals through registration lifecycle |
| [v0.70.2](changelog/v0.70.2.md) | 2026-09-19 | Unify blocked MCP startup and recovery under one proxy lifecycle |
| [v0.70.1](changelog/v0.70.1.md) | 2026-09-19 | Preserve client approval policy during MCP lifecycle changes |
| [v0.70.0](changelog/v0.70.0.md) | 2026-09-18 | BREAKING — Require explicit MCP clients and migrate registration |
| [v0.69.1](changelog/v0.69.1.md) | 2026-09-17 | Preserve workspace identity and revalidate setup scaffold targets |
| [v0.69.0](changelog/v0.69.0.md) | 2026-09-17 | Bind artefact mutations to canonical workspace context |
| [v0.68.9](changelog/v0.68.9.md) | 2026-09-16 | Keep sandboxed application reads receipt-free and surface trusted diagnostics |
| [v0.68.8](changelog/v0.68.8.md) | 2026-09-16 | Keep sandboxed commands observable and fallback creation coherent |
| [v0.68.7](changelog/v0.68.7.md) | 2026-09-16 | Reproduce locked dependencies and keep live MCP runtimes coherent |
| [v0.68.6](changelog/v0.68.6.md) | 2026-09-15 | Clarify session.start bootstrap and authored Markdown fallback |
| [v0.68.5](changelog/v0.68.5.md) | 2026-09-15 | Block artefact naming patterns from reaching protected Brain folders |
| [v0.68.4](changelog/v0.68.4.md) | 2026-09-15 | Keep artefact caches coherent and router recovery actionable |
| [v0.68.3](changelog/v0.68.3.md) | 2026-09-14 | Preserve MCP stdio across bounded proxy upgrades |
| [v0.68.2](changelog/v0.68.2.md) | 2026-09-14 | Refresh idle MCP servers and expose loaded runtime versions |
| [v0.68.1](changelog/v0.68.1.md) | 2026-09-14 | Fix consent discovery and restore configuration on upgrade rollback |
| [v0.68.0](changelog/v0.68.0.md) | 2026-09-14 | BREAKING — Replace access.request leases with instance-owned consent |
| [v0.67.3](changelog/v0.67.3.md) | 2026-09-14 | Connect private consent owners across Brain processes |
| [v0.67.2](changelog/v0.67.2.md) | 2026-09-14 | Complete internal operation preparation and owned receipts |
| [v0.67.1](changelog/v0.67.1.md) | 2026-09-14 | Add internal foundations for instance-owned authorisation |
| [v0.67.0](changelog/v0.67.0.md) | 2026-09-14 | BREAKING — Flatten temporal date folders and let sync carry conventions |
| [v0.66.1](changelog/v0.66.1.md) | 2026-09-14 | Prune vacated owner folders and repair empty artefact folders |
| [v0.66.0](changelog/v0.66.0.md) | 2026-09-13 | Bound bootstrap and document reads with revision-safe continuation |
| [v0.65.0](changelog/v0.65.0.md) | 2026-09-13 | Bound command discovery and expose concise access-aware listings |
| [v0.64.2](changelog/v0.64.2.md) | 2026-09-13 | Preserve MCP results and invocation safety across client protocols |
| [v0.64.1](changelog/v0.64.1.md) | 2026-09-13 | Add native Grok client setup, bootstrap and skill support |
| [v0.64.0](changelog/v0.64.0.md) | 2026-09-12 | Correct command contracts and portable MCP names |
| [v0.63.0](changelog/v0.63.0.md) | 2026-09-12 | Modernise artefact definitions and Note naming |
| [v0.62.25](changelog/v0.62.25.md) | 2026-09-12 | Preserve recovery evidence across command-interface boundaries |
| [v0.62.24](changelog/v0.62.24.md) | 2026-09-12 | Reject Windows local paths at the Git skill boundary |
| [v0.62.23](changelog/v0.62.23.md) | 2026-09-12 | Make MCP shutdown truthful and consolidate shared rules |
| [v0.62.22](changelog/v0.62.22.md) | 2026-09-12 | Constrain and parallelise Git skill-source refreshes |
| [v0.62.21](changelog/v0.62.21.md) | 2026-09-12 | Keep long-lived MCP state bounded and current |
| [v0.62.20](changelog/v0.62.20.md) | 2026-09-12 | Make Brain/CLI cutover rollback complete and truthful |
| [v0.62.19](changelog/v0.62.19.md) | 2026-09-11 | Report semantic rebuild failures as structured conflicts |
| [v0.62.18](changelog/v0.62.18.md) | 2026-09-11 | Resolve NumPy after provisioning and type the doctor memory report |
| [v0.62.17](changelog/v0.62.17.md) | 2026-09-11 | Keep owner output off the fresh-interpreter reply and scope doctor memory scans |
| [v0.62.16](changelog/v0.62.16.md) | 2026-09-11 | Report live runtime memory footprint in brain doctor |
| [v0.62.15](changelog/v0.62.15.md) | 2026-09-11 | Run semantic rebuilds in a fresh interpreter, not the MCP server |
| [v0.62.14](changelog/v0.62.14.md) | 2026-09-11 | Load semantic embeddings via onnxruntime instead of torch on Metal |
| [v0.62.13](changelog/v0.62.13.md) | 2026-08-29 | Batch skill refreshes and enforce vendor membership |
| [v0.62.12](changelog/v0.62.12.md) | 2026-08-29 | Restore long-lived MCP state and non-blocking session mirrors |
| [v0.62.11](changelog/v0.62.11.md) | 2026-08-29 | Constrain Git skill sources and complete adapter acceptance |
| [v0.62.10](changelog/v0.62.10.md) | 2026-08-29 | Make brain.upgrade rollback cover every declared effect |
| [v0.62.9](changelog/v0.62.9.md) | 2026-08-29 | Use the authorised document mutation names |
| [v0.62.8](changelog/v0.62.8.md) | 2026-08-29 | Correct and prove the complete v0.53.5 upgrade path |
| [v0.62.7](changelog/v0.62.7.md) | 2026-08-29 | Let no-release vaults pass migrate_to_0_34_0 |
| [v0.62.6](changelog/v0.62.6.md) | 2026-08-29 | Reconcile MCP registrations during brain.upgrade |
| [v0.62.5](changelog/v0.62.5.md) | 2026-08-28 | Make brain.upgrade readiness-aware and surface runtime cleanup |
| [v0.62.4](changelog/v0.62.4.md) | 2026-08-28 | Backfill terminal-status keys with migrate_to_0_62_4 |
| [v0.62.3](changelog/v0.62.3.md) | 2026-08-28 | Add isolated Brain Lab fixture clients |
| [v0.62.2](changelog/v0.62.2.md) | 2026-08-28 | Compose portable shaping with Brain capabilities |
| [v0.62.1](changelog/v0.62.1.md) | 2026-08-28 | Add disposable Linux Brain labs |
| [v0.62.0](changelog/v0.62.0.md) | 2026-08-25 | Add Git-backed skill sources and managed client exposure |
| [v0.61.2](changelog/v0.61.2.md) | 2026-08-25 | Reject unsafe MCP proxy requests before dispatch |
| [v0.61.1](changelog/v0.61.1.md) | 2026-08-24 | Reduce mutation I/O and receipt-store contention |
| [v0.61.0](changelog/v0.61.0.md) | 2026-08-16 | BREAKING — Add always-on content-free operational diagnostics |
| [v0.60.0](changelog/v0.60.0.md) | 2026-08-16 | BREAKING — Replace machine-shaped launcher commands with domain language |
| [v0.59.2](changelog/v0.59.2.md) | 2026-08-15 | Make mutation admission and staged contracts content-exact |
| [v0.59.1](changelog/v0.59.1.md) | 2026-08-15 | Restore and enforce the naive-agent bootstrap contract |
| [v0.59.0](changelog/v0.59.0.md) | 2026-08-13 | BREAKING — Split document mutations and require exact revisions |
| [v0.58.0](changelog/v0.58.0.md) | 2026-08-13 | Make `shaping.start` adaptive, auditable and status-aware |
| [v0.57.2](changelog/v0.57.2.md) | 2026-08-12 | Enforce fail-closed authority and simplify `_application` ownership |
| [v0.57.1](changelog/v0.57.1.md) | 2026-08-12 | Accept SDK 2 mapping metadata for proxy-owned MCP invocation IDs |
| [v0.57.0](changelog/v0.57.0.md) | 2026-08-12 | Add ceiling-visible MCP discovery and Reader-default exact access leases |
| [v0.56.0](changelog/v0.56.0.md) | 2026-08-12 | Consolidate target-only commands and restore runtime warm-up contracts |
| [v0.55.8](changelog/v0.55.8.md) | 2026-08-12 | Admit MCP SDK 2 and port the server adapter |
| [v0.55.7](changelog/v0.55.7.md) | 2026-08-12 | Restore session.start cutover and bounded read-only execution |
| [v0.55.6](changelog/v0.55.6.md) | 2026-08-11 | Make runtime environment reads cache-independent |
| [v0.55.5](changelog/v0.55.5.md) | 2026-08-11 | Accept vault-self project anchors in MCP context |
| [v0.55.4](changelog/v0.55.4.md) | 2026-08-11 | Correct native Windows CLI Python probing |
| [v0.55.3](changelog/v0.55.3.md) | 2026-08-11 | Resolve installed Windows CLI distribution roots |
| [v0.55.2](changelog/v0.55.2.md) | 2026-08-11 | Verify native Windows bootloaders by platform semantics |
| [v0.55.1](changelog/v0.55.1.md) | 2026-08-11 | Bound the managed runtime to the supported MCP major |
| [v0.55.0](changelog/v0.55.0.md) | 2026-08-11 | **BREAKING — [Release: Brain Command Architecture](changelog/releases/v0.55.0-brain-command-architecture.md)** |
| [v0.54.59](changelog/v0.54.59.md) | 2026-08-10 | Activate fail-closed proxy protocol and outcome recovery |
| [v0.54.58](changelog/v0.54.58.md) | 2026-08-10 | Define the strict MCP command-interface header contract |
| [v0.54.57](changelog/v0.54.57.md) | 2026-08-10 | Stage explicit local command discovery grammar |
| [v0.54.56](changelog/v0.54.56.md) | 2026-08-10 | Stage one-time granular profile allow-list migration |
| [v0.54.55](changelog/v0.54.55.md) | 2026-08-10 | Enforce structural result parity across local command adapters |
| [v0.54.54](changelog/v0.54.54.md) | 2026-08-10 | Stage owner-preserving local CLI command execution |
| [v0.54.53](changelog/v0.54.53.md) | 2026-08-10 | Stage granular profile projection before request resolution |
| [v0.54.52](changelog/v0.54.52.md) | 2026-08-10 | Compose launcher-owned discovery into the local command view |
| [v0.54.51](changelog/v0.54.51.md) | 2026-08-10 | Enforce real-client token budgets for the granular MCP projection |
| [v0.54.50](changelog/v0.54.50.md) | 2026-08-10 | Stage the bounded session command-discovery route |
| [v0.54.49](changelog/v0.54.49.md) | 2026-08-10 | Add the staged granular MCP projection |
| [v0.54.48](changelog/v0.54.48.md) | 2026-08-10 | Add the direct selected-Brain command projection |
| [v0.54.47](changelog/v0.54.47.md) | 2026-08-10 | Compose trusted local command context and durable receipts |
| [v0.54.46](changelog/v0.54.46.md) | 2026-08-10 | Add the shared dynamic application adapter boundary |
| [v0.54.45](changelog/v0.54.45.md) | 2026-08-10 | Add authoritative application command discovery |
| [v0.54.44](changelog/v0.54.44.md) | 2026-08-10 | Establish mechanical application projection contracts |
| [v0.54.43](changelog/v0.54.43.md) | 2026-08-10 | Add typed Brain lifecycle launcher ownership |
| [v0.54.42](changelog/v0.54.42.md) | 2026-08-10 | Add rollback-safe MCP configuration launcher ownership |
| [v0.54.41](changelog/v0.54.41.md) | 2026-08-10 | Add fail-closed managed-runtime repair launcher ownership |
| [v0.54.40](changelog/v0.54.40.md) | 2026-08-10 | Add receipt-safe legacy Brain migration launcher ownership |
| [v0.54.39](changelog/v0.54.39.md) | 2026-08-10 | Add fail-closed orphan-runtime pruning launcher ownership |
| [v0.54.38](changelog/v0.54.38.md) | 2026-08-10 | Add receipt-safe agent-skill launcher configuration ownership |
| [v0.54.37](changelog/v0.54.37.md) | 2026-08-10 | Add effect-free Doctor and operator-key launcher owners |
| [v0.54.36](changelog/v0.54.36.md) | 2026-08-10 | Migrate receipt-safe machine Brain-registry mutation owners |
| [v0.54.35](changelog/v0.54.35.md) | 2026-08-10 | Establish typed machine-global launcher read command ownership |
| [v0.54.34](changelog/v0.54.34.md) | 2026-08-10 | Migrate trusted caller-local workspace mutation command owners |
| [v0.54.33](changelog/v0.54.33.md) | 2026-08-10 | Migrate managed retrieval benchmark owners |
| [v0.54.32](changelog/v0.54.32.md) | 2026-08-10 | Migrate managed document rendering owners |
| [v0.54.31](changelog/v0.54.31.md) | 2026-08-10 | Migrate managed semantic retrieval command owners |
| [v0.54.30](changelog/v0.54.30.md) | 2026-08-10 | Migrate safe managed content ingestion ownership |
| [v0.54.29](changelog/v0.54.29.md) | 2026-08-10 | Migrate typed shaping-session start ownership |
| [v0.54.28](changelog/v0.54.28.md) | 2026-08-10 | Migrate rollback-safe workspace-registry repair ownership |
| [v0.54.27](changelog/v0.54.27.md) | 2026-08-10 | Migrate typed lexical-index repair and rebuild owners |
| [v0.54.26](changelog/v0.54.26.md) | 2026-08-10 | Migrate typed router repair and rebuild owners |
| [v0.54.25](changelog/v0.54.25.md) | 2026-08-10 | Migrate typed artefact-library install and sync owners |
| [v0.54.24](changelog/v0.54.24.md) | 2026-08-10 | Migrate atomic typed artefact-type definition owners |
| [v0.54.23](changelog/v0.54.23.md) | 2026-08-09 | Migrate typed plugin and trigger definition owners |
| [v0.54.22](changelog/v0.54.22.md) | 2026-08-09 | Migrate typed artefact maintenance and link-fix owners |
| [v0.54.21](changelog/v0.54.21.md) | 2026-08-09 | Migrate typed artefact transition owners |
| [v0.54.20](changelog/v0.54.20.md) | 2026-08-09 | Migrate typed artefact lifecycle mutation owners |
| [v0.54.19](changelog/v0.54.19.md) | 2026-08-09 | Migrate typed named document mutation owners |
| [v0.54.18](changelog/v0.54.18.md) | 2026-08-09 | Migrate typed artefact document mutation owners |
| [v0.54.17](changelog/v0.54.17.md) | 2026-08-09 | Migrate typed artefact creation ownership |
| [v0.54.16](changelog/v0.54.16.md) | 2026-08-09 | Add create-only typed template creation ownership |
| [v0.54.15](changelog/v0.54.15.md) | 2026-08-09 | Migrate typed memory, skill, and style creation owners |
| [v0.54.14](changelog/v0.54.14.md) | 2026-08-09 | Migrate typed staging and attachment mutation owners |
| [v0.54.13](changelog/v0.54.13.md) | 2026-08-09 | Migrate typed search, classification, and resolution owners |
| [v0.54.12](changelog/v0.54.12.md) | 2026-08-09 | Migrate typed managed `session.start` ownership |
| [v0.54.11](changelog/v0.54.11.md) | 2026-08-09 | Migrate bounded config, check, and type-status owners |
| [v0.54.10](changelog/v0.54.10.md) | 2026-08-09 | Migrate strict workspace read and resolution owners |
| [v0.54.9](changelog/v0.54.9.md) | 2026-08-09 | Migrate exact artefact-type and template owners |
| [v0.54.8](changelog/v0.54.8.md) | 2026-08-09 | Migrate exact vault-file and archived-artefact owners |
| [v0.54.7](changelog/v0.54.7.md) | 2026-08-09 | Migrate exact memory and trigger collection owners |
| [v0.54.6](changelog/v0.54.6.md) | 2026-08-09 | Migrate portable skill, style, and plugin document owners |
| [v0.54.5](changelog/v0.54.5.md) | 2026-08-09 | Migrate portable router, environment, and link-check command owners |
| [v0.54.4](changelog/v0.54.4.md) | 2026-08-09 | Migrate portable artefact read, list, and outline command owners |
| [v0.54.3](changelog/v0.54.3.md) | 2026-08-09 | Implement foundational discovery and invocation-outcome owners |
| [v0.54.2](changelog/v0.54.2.md) | 2026-08-09 | Establish receipt, version, capability, and launcher contracts |
| [v0.54.1](changelog/v0.54.1.md) | 2026-08-09 | Establish typed `_application` command invocation contracts |
| [v0.54.0](changelog/v0.54.0.md) | 2026-08-09 | BREAKING — Require explicit reparenting and recover degraded MCP schemas |
| [v0.53.5](changelog/v0.53.5.md) | 2026-08-22 | Replace legacy review skills with `superpowers-brain` workflows |
| [v0.53.4](changelog/v0.53.4.md) | 2026-07-31 | Add `brain_upload_attachment` for vault-safe asset uploads |
| [v0.53.3](changelog/v0.53.3.md) | 2026-07-28 | Surface local workspace binding guidance through `brain_session` |
| [v0.53.2](changelog/v0.53.2.md) | 2026-07-23 | Keep replaced skill backups outside client discovery roots |
| [v0.53.1](changelog/v0.53.1.md) | 2026-07-23 | Normalize legacy shaping completion metadata before compilation |
| [v0.53.0](changelog/v0.53.0.md) | 2026-07-23 | BREAKING — Rename shaping action and enforce session invariants |
| [v0.52.1](changelog/v0.52.1.md) | 2026-07-19 | Correct MCP request guidance and missing-file error signalling |
| [v0.52.0](changelog/v0.52.0.md) | 2026-07-19 | Make Brain tooling explicit, retry-safe, and metadata-authoritative |
| [v0.51.1](changelog/v0.51.1.md) | 2026-07-14 | Keep `create_artefact` keys unique across reused router snapshots |
| [v0.51.0](changelog/v0.51.0.md) | 2026-07-08 | **Release: [Vault Tooling Maturity - Pass 2](changelog/releases/v0.51.0-vault-tooling-maturity-pass-2.md)** |
| [v0.50.2](changelog/v0.50.2.md) | 2026-07-07 | Preserve strict migrations while accepting legacy no-op repair |
| [v0.50.1](changelog/v0.50.1.md) | 2026-07-07 | Harden recursive nested ownership safety and diagnostics |
| [v0.50.0](changelog/v0.50.0.md) | 2026-07-07 | Add recursive nested ownership migration and mutation safety |
| [v0.49.5](changelog/v0.49.5.md) | 2026-06-23 | Correct tool count and script-usage drift in shipped Brain docs |
| [v0.49.4](changelog/v0.49.4.md) | 2026-06-22 | Degrade the Obsidian CLI client gracefully on native Windows |
| [v0.49.3](changelog/v0.49.3.md) | 2026-06-21 | Unify the heading intro boundary and correct its scope contract |
| [v0.49.2](changelog/v0.49.2.md) | 2026-06-21 | Bound childless heading intro edits to sibling sections |
| [v0.49.1](changelog/v0.49.1.md) | 2026-06-21 | Model MCP config freshness as an explicit state machine |
| [v0.49.0](changelog/v0.49.0.md) | 2026-06-18 | Retire init.py and consolidate MCP transport CLI onto configure |
| [v0.48.10](changelog/v0.48.10.md) | 2026-06-14 | Add non-MCP brain session resolution via a machine-level runtime |
| [v0.48.9](changelog/v0.48.9.md) | 2026-06-09 | Round out repair.py dry-runs and vault repair boundaries |
| [v0.48.8](changelog/v0.48.8.md) | 2026-06-09 | Surface derived-cache repair guidance in check and Doctor |
| [v0.48.7](changelog/v0.48.7.md) | 2026-06-08 | Verify mutation-time wikilinks against the filesystem index |
| [v0.48.6](changelog/v0.48.6.md) | 2026-06-07 | Add native Windows install and MCP smoke support |
| [v0.48.5](changelog/v0.48.5.md) | 2026-06-06 | Optimise machine scans and test-suite feedback |
| [v0.48.4](changelog/v0.48.4.md) | 2026-06-05 | Generate distinctive artefact keys before random suffixes |
| [v0.48.3](changelog/v0.48.3.md) | 2026-06-05 | Preserve managed runtime launch paths across symlinks |
| [v0.48.2](changelog/v0.48.2.md) | 2026-06-03 | Harden MCP startup, managed runtime selection, and client registration repair |
| [v0.48.1](changelog/v0.48.1.md) | 2026-06-03 | Serve unresolved-Brain errors over MCP instead of a bare -32000 |
| [v0.48.0](changelog/v0.48.0.md) | 2026-06-02 | Harden resolution sign-off: single vault predicate and anchor hard-error |
| [v0.47.0](changelog/v0.47.0.md) | 2026-06-01 | Add vault-self MCP mode and exclusive install scope choice |
| [v0.46.0](changelog/v0.46.0.md) | 2026-06-01 | Self-heal legacy Brain configs on proxy startup, bind before register |
| [v0.45.0](changelog/v0.45.0.md) | 2026-06-01 | Resolve the active Brain via a unified ladder with stale-terminates |
| [v0.44.5](changelog/v0.44.5.md) | 2026-06-01 | Add default Brain pointer and explicit-id support to vault_registry |
| [v0.44.4](changelog/v0.44.4.md) | 2026-06-01 | Fix brain configure and setup dispatch by accepting top-level --vault |
| [v0.44.3](changelog/v0.44.3.md) | 2026-05-31 | Move MCP transport ownership into _bootstrap/mcp_transport.py |
| [v0.44.2](changelog/v0.44.2.md) | 2026-05-30 | Bump PROXY_VERSION and BRAIN_CLI_VERSION for workspace routing |
| [v0.44.1](changelog/v0.44.1.md) | 2026-05-30 | Harden vault_registry.py typed-local reads and non-local entries |
| [v0.44.0](changelog/v0.44.0.md) | 2026-05-30 | BREAKING — Move workspace binding to setup/configure and workspace-aware MCP |
| [v0.43.6](changelog/v0.43.6.md) | 2026-05-28 | Preserve structured semantic repair failures during upgrade |
| [v0.43.5](changelog/v0.43.5.md) | 2026-05-28 | Compose brain doctor and harden machine-runtime safety gates |
| [v0.43.4](changelog/v0.43.4.md) | 2026-05-26 | Add brain machine migration and orphan-runtime pruning |
| [v0.43.3](changelog/v0.43.3.md) | 2026-05-26 | Surface per-Brain MCP and registry drift guidance in brain doctor |
| [v0.43.2](changelog/v0.43.2.md) | 2026-05-26 | Route brain doctor machine diagnosis through _machine |
| [v0.43.1](changelog/v0.43.1.md) | 2026-05-25 | Broaden migrate_to_0_43_0.py callout shapes and body conventions |
| [v0.43.0](changelog/v0.43.0.md) | 2026-05-25 | Unify artefact closure status vocabulary onto deprecated/parked |
| [v0.42.4](changelog/v0.42.4.md) | 2026-05-21 | Single-source mcp_state.py and semantic_repairs.py ownership |
| [v0.42.3](changelog/v0.42.3.md) | 2026-05-20 | Tighten runtime handoff contracts and surface probe failures |
| [v0.42.2](changelog/v0.42.2.md) | 2026-05-19 | Add bootstrap-only folder binding to init.py |
| [v0.42.1](changelog/v0.42.1.md) | 2026-05-19 | Add portable lexical retrieval wrappers alongside the managed search surfaces |
| [v0.42.0](changelog/v0.42.0.md) | 2026-05-19 | Restore portable artefact surfaces and remove compliance from brain_read |
| [v0.41.2](changelog/v0.41.2.md) | 2026-05-19 | Replace PyYAML with the shared Brain-owned YAML seam |
| [v0.41.1](changelog/v0.41.1.md) | 2026-05-19 | Converge managed operational wrappers on the shared runtime handoff |
| [v0.41.0](changelog/v0.41.0.md) | 2026-05-19 | Extract shared `_bootstrap` runtime seams for lifecycle entrypoints |
| [v0.40.8](changelog/v0.40.8.md) | 2026-05-18 | Add duplicate-frontmatter detection, repair, and migration |
| [v0.40.7](changelog/v0.40.7.md) | 2026-05-17 | Move semantic asset refresh into `_semantic` and `_lifecycle` |
| [v0.40.6](changelog/v0.40.6.md) | 2026-05-16 | Make unreadable retrieval sources fail explicitly and consistently |
| [v0.40.5](changelog/v0.40.5.md) | 2026-05-16 | Split _search retrieval into focused modules and remove lazy seams |
| [v0.40.4](changelog/v0.40.4.md) | 2026-05-15 | Make build_index.py and search_index.py CLI-only wrappers |
| [v0.40.3](changelog/v0.40.3.md) | 2026-05-15 | Converge MCP and repair runtime callers onto canonical `_search` |
| [v0.40.2](changelog/v0.40.2.md) | 2026-05-15 | Consolidate retrieval under `_search` and harden semantic refresh |
| [v0.40.1](changelog/v0.40.1.md) | 2026-05-14 | Add repair.py runtime and narrow mcp to MCP state repair |
| [v0.40.0](changelog/v0.40.0.md) | 2026-05-14 | Rename repair.py index to lexical and let upgrade.py own repair |
| [v0.39.1](changelog/v0.39.1.md) | 2026-05-13 | Route MCP warmup progress and guidance through _server_readiness |
| [v0.39.0](changelog/v0.39.0.md) | 2026-05-11 | Converge central-runtime resolution across every entry point |
| [v0.38.0](changelog/v0.38.0.md) | 2026-05-11 | Ship brain CLI and harden launcher/install fallback |
| [v0.37.0](changelog/v0.37.0.md) | 2026-05-11 | Relocate Python managed runtime to ~/.brain/venvs |
| [v0.36.8](changelog/v0.36.8.md) | 2026-05-10 | Record vault-local upgrade stage progress before CLI follow-up work |
| [v0.36.7](changelog/v0.36.7.md) | 2026-05-10 | Restore semantic warmup as a parallel background track |
| [v0.36.6](changelog/v0.36.6.md) | 2026-05-10 | Detect router and embeddings drift across standalone compile paths |
| [v0.36.5](changelog/v0.36.5.md) | 2026-05-10 | Make semantic runtime failure boundaries explicit and honest |
| [v0.36.4](changelog/v0.36.4.md) | 2026-05-10 | Make semantic model provisioning explicit and keep ordinary runtime paths fully local |
| [v0.36.3](changelog/v0.36.3.md) | 2026-05-09 | Round off semantic retrieval for installed vaults with a real configure/check/repair lifecycle |
| [v0.36.2](changelog/v0.36.2.md) | 2026-05-09 | Tune hybrid retrieval around lexical anchors, semantic rescue, and Brain title champions |
| [v0.36.1](changelog/v0.36.1.md) | 2026-05-09 | Build vault-driven benchmark tooling and auditable scorecards |
| [v0.36.0](changelog/v0.36.0.md) | 2026-05-09 | Make semantic retrieval operational across MCP, process, and search |
| [v0.35.9](changelog/v0.35.9.md) | 2026-05-08 | Preview migrations and sync in upgrade --dry-run output |
| [v0.35.8](changelog/v0.35.8.md) | 2026-05-07 | Fix double-date filenames from migrate_naming catchall path |
| [v0.35.7](changelog/v0.35.7.md) | 2026-05-07 | Add pid tags, latency, and gated body logging to MCP proxy |
| [v0.35.6](changelog/v0.35.6.md) | 2026-05-06 | Codify type extension procedure to match brain-core behaviour |
| [v0.35.5](changelog/v0.35.5.md) | 2026-05-04 | Maintain BM25 corpus stats incrementally per index update |
| [v0.35.4](changelog/v0.35.4.md) | 2026-05-04 | Restore start_shaping.py CLI bootstrap via load_compiled_router |
| [v0.35.3](changelog/v0.35.3.md) | 2026-05-04 | Add software-design core skills and tighten code-review prompts |
| [v0.35.2](changelog/v0.35.2.md) | 2026-05-04 | Keep brain_edit and brain_create fix_links off vault-wide walks |
| [v0.35.1](changelog/v0.35.1.md) | 2026-05-04 | Reject duplicate-boundary `brain_edit` section replacement bodies |
| [v0.35.0](changelog/v0.35.0.md) | 2026-05-02 | Split MCP startup with `brain_init` and background warmup |
| [v0.34.2](changelog/v0.34.2.md) | 2026-05-01 | Prepare release/changelog docs via scope terminology |
| [v0.34.1](changelog/v0.34.1.md) | 2026-05-01 | Harden definition sync against false conflicts from stale tracking |
| [v0.34.0](changelog/v0.34.0.md) | 2026-04-30 | Realign release artefacts as milestone-first with required parent-agnostic ownership |
| [v0.33.0](changelog/v0.33.0.md) | 2026-04-30 | Reshape MCP surface, park brain-process work, and tighten contracts |
| [v0.32.10](changelog/v0.32.10.md) | 2026-04-28 | Add a `code-review` core skill family for triaged reviews and guided fixups. |
| [v0.32.9](changelog/v0.32.9.md) | 2026-04-27 | Restrict repair.py mcp to installed clients and preserve user CLAUDE.md on uninstall |
| [v0.32.8](changelog/v0.32.8.md) | 2026-04-27 | Move MCP proxy recovery/backoff onto a dedicated thread |
| [v0.32.7](changelog/v0.32.7.md) | 2026-04-27 | Consolidate MCP proxy child-loss recovery into one restart coordinator |
| [v0.32.6](changelog/v0.32.6.md) | 2026-04-26 | Add repair.py infrastructure recovery entry point |
| [v0.32.5](changelog/v0.32.5.md) | 2026-04-26 | Add shortest-clearest-unique slug derivation and apply it in v0.31.0 migration |
| [v0.32.4](changelog/v0.32.4.md) | 2026-04-26 | Collapse brain_edit artefact mutation entry points |
| [v0.32.3](changelog/v0.32.3.md) | 2026-04-26 | Retire legacy find_section helpers |
| [v0.32.2](changelog/v0.32.2.md) | 2026-04-26 | Simplify brain_edit after v0.32.0 rollout |
| [v0.32.1](changelog/v0.32.1.md) | 2026-04-25 | Fix brain_edit MCP consistency for memories |
| [v0.32.0](changelog/v0.32.0.md) | 2026-04-25 | Roll out brain_edit structural contract |
| [v0.31.3](changelog/v0.31.3.md) | 2026-04-26 | Canonical upgrade ownership and Python 3.12 tooling contract |
| [v0.31.2](changelog/v0.31.2.md) | 2026-04-25 | Workspace +Completed consistency |
| [v0.31.1](changelog/v0.31.1.md) | 2026-04-25 | MCP router staleness short-circuit |
| [v0.31.0](changelog/v0.31.0.md) | 2026-04-24 | Brain Hub Key Convention — canonical living-artefact keys |
| [v0.30.2](changelog/v0.30.2.md) | 2026-04-21 | Tolerate historical bootstrap casing without migrating local overrides |
| [v0.30.1](changelog/v0.30.1.md) | 2026-04-21 | Restructure repo docs into four layers; adopt Agent-Ready Documentation Standard v1.0 |
| [v0.30.0](changelog/v0.30.0.md) | 2026-04-19 | **Release: [Vault Tooling Maturity](changelog/releases/v0.30.0-vault-tooling-maturity.md)** |
| [v0.29.7](changelog/v0.29.7.md) | 2026-04-19 | Align zettelkasten definitions; rename parent→follows |
| [v0.29.6](changelog/v0.29.6.md) | 2026-04-19 | Harden embeddings writes via safe_write_via kernel |
| [v0.29.5](changelog/v0.29.5.md) | 2026-04-19 | Phase 1 mutation-safety hardening |
| [v0.29.4](changelog/v0.29.4.md) | 2026-04-18 | Key temporal logs off subject day; fail closed on rename collisions |
| [v0.29.3](changelog/v0.29.3.md) | 2026-04-18 | Make pre-compile rollback snapshots binary-safe. |
| [v0.29.2](changelog/v0.29.2.md) | 2026-04-18 | Add pre_compile_patch migration stage; harden upgrade runner |
| [v0.29.1](changelog/v0.29.1.md) | 2026-04-18 | Harden concurrent mutation handling in the MCP server and shared write path. |
| [v0.29.0](changelog/v0.29.0.md) | 2026-04-18 | Frontmatter-backed filename rendering |
| [v0.28.8](changelog/v0.28.8.md) | 2026-04-18 | Warn on broken wikilinks at create/edit; add single-file fix-links |
| [v0.28.7](changelog/v0.28.7.md) | 2026-04-17 | Restore sync_definitions install path, add status mode |
| [v0.28.6](changelog/v0.28.6.md) | 2026-04-17 | Add release artefact type and status-aware naming |
| [v0.28.5](changelog/v0.28.5.md) | 2026-04-16 | Fix GitHub URL and install path examples |
| [v0.28.4](changelog/v0.28.4.md) | 2026-04-16 | Finish the short-term local runtime contract for `printables`. |
| [v0.28.3](changelog/v0.28.3.md) | 2026-04-16 | Bring generated-asset workflows into line across printables, presentations, and mockups. |
| [v0.28.2](changelog/v0.28.2.md) | 2026-04-16 | Add a `printables` artefact type for page-based PDF exports. |
| [v0.28.1](changelog/v0.28.1.md) | 2026-04-16 | Harden v0.28.0 vault registry |
| [v0.28.0](changelog/v0.28.0.md) | 2026-04-16 | Cross-vault registry at `~/.config/brain/vaults`. |
| [v0.27.10](changelog/v0.27.10.md) | 2026-04-15 | Style the root `_Archive/` folder. |
| [v0.27.9](changelog/v0.27.9.md) | 2026-04-14 | Move workspace manifest to `.brain/local/workspace.yaml` — all fields are install-specific. |
| [v0.27.8](changelog/v0.27.8.md) | 2026-04-14 | Make project-scope MCP activation explicit instead of pretending registration is sufficient. |
| [v0.27.7](changelog/v0.27.7.md) | 2026-04-14 | Drop the last `mcp/` transport shims now that legacy installs are repaired during upgrade. |
| [v0.27.6](changelog/v0.27.6.md) | 2026-04-14 | Repair legacy MCP registrations that still launch the pre-`brain_mcp` transport paths. |
| [v0.27.5](changelog/v0.27.5.md) | 2026-04-13 | Make bootstrap workspace-aware and scaffold workspace-owned metadata during folder setup. |
| [v0.27.4](changelog/v0.27.4.md) | 2026-04-13 | Rename the leading body-range target to `:body_preamble` and stop it before the first targetable section. |
| [v0.27.3](changelog/v0.27.3.md) | 2026-04-13 | Tighten follow-up fixes for shutdown logging and legacy `brain_edit` target rejection. |
| [v0.27.2](changelog/v0.27.2.md) | 2026-04-13 | Tolerate closed stdio pipes during MCP server shutdown. |
| [v0.27.1](changelog/v0.27.1.md) | 2026-04-13 | Make whole-body `brain_edit` targeting explicit and reject legacy `:body`. |
| [v0.27.0](changelog/v0.27.0.md) | 2026-04-13 | Support native multi-client MCP install for Claude Code and Codex, with a tightened installer contract. |
| [v0.26.5](changelog/v0.26.5.md) | 2026-04-13 | Fix `brain_action("convert")` producing filenames that nest the source type's naming prefix inside the target pattern. |
| [v0.26.4](changelog/v0.26.4.md) | 2026-04-13 | Tidy the migration-ledger runner without changing its semantics. |
| [v0.26.3](changelog/v0.26.3.md) | 2026-04-13 | Persist migration history in `.brain/local` so reinstalling `.brain-core/` does not replay old migrations. |
| [v0.26.2](changelog/v0.26.2.md) | 2026-04-12 | Make installer MCP setup optional and non-fatal for agent-driven installs. |
| [v0.26.1](changelog/v0.26.1.md) | 2026-04-12 | Harden fresh installs against leaked machine-local template state. |
| [v0.26.0](changelog/v0.26.0.md) | 2026-04-12 | Package the MCP transport as `brain_mcp/` and leave compatibility shims in `mcp/`. |
| [v0.25.1](changelog/v0.25.1.md) | 2026-04-12 | Remove contributor-only workflow tiers from shipped bootstrap. |
| [v0.25.0](changelog/v0.25.0.md) | 2026-04-12 | **Release: [Architecture & Session Unification](changelog/releases/v0.25.0-architecture-and-session-unification.md)** |
| [v0.24.12](changelog/v0.24.12.md) | 2026-04-12 | Extract MCP tool handlers behind sibling modules. |
| [v0.24.11](changelog/v0.24.11.md) | 2026-04-12 | Formalise the tiered workflow in agent instructions. |
| [v0.24.10](changelog/v0.24.10.md) | 2026-04-12 | Add a thin Gherkin layer for core domain behaviours. |
| [v0.24.9](changelog/v0.24.9.md) | 2026-04-11 | Promote router and artefact helpers into the `_common` shared kernel. |
| [v0.24.8](changelog/v0.24.8.md) | 2026-04-11 | Explicit whole-section replacement mode for `brain_edit`. |
| [v0.24.7](changelog/v0.24.7.md) | 2026-04-11 | Decompose `_common.py` into `_common/` package. |
| [v0.24.6](changelog/v0.24.6.md) | 2026-04-10 | **Release: [Operational Maturity](changelog/releases/v0.24.6-operational-maturity.md)** |
| [v0.24.5](changelog/v0.24.5.md) | 2026-04-10 | MCP proxy writer thread cleanup. |
| [v0.24.4](changelog/v0.24.4.md) | 2026-04-10 | MCP proxy: single-writer queue, universal drift decoration, eager drift detection. |
| [v0.24.3](changelog/v0.24.3.md) | 2026-04-10 | MCP proxy reliability: replay, drift detection, health check. |
| [v0.24.2](changelog/v0.24.2.md) | 2026-04-10 | Definition sync auto-applies safe updates. |
| [v0.24.1](changelog/v0.24.1.md) | 2026-04-09 | MCP proxy/server reliability fixes. |
| [v0.24.0](changelog/v0.24.0.md) | 2026-04-09 | Bootstrap streamlining. |
| [v0.23.6](changelog/v0.23.6.md) | 2026-04-09 | Safe temp path generation. |
| [v0.23.5](changelog/v0.23.5.md) | 2026-04-09 | Shaping skill redesign and swarm-test multi-skill architecture. |
| [v0.23.4](changelog/v0.23.4.md) | 2026-04-08 | Promote bug-logs, mockups, presentations to template vault defaults. |
| [v0.23.3](changelog/v0.23.3.md) | 2026-04-08 | Fix version-drift exit code for proxy restart. |
| [v0.23.2](changelog/v0.23.2.md) | 2026-04-08 | Wiki topic cluster guidance. |
| [v0.23.1](changelog/v0.23.1.md) | 2026-04-07 | scripts/README.md added. |
| [v0.23.0](changelog/v0.23.0.md) | 2026-04-07 | Add MCP proxy wrapper for upgrade-safe server restarts |
| [v0.22.8](changelog/v0.22.8.md) | 2026-04-07 | Operator key generator. |
| [v0.22.7](changelog/v0.22.7.md) | 2026-04-07 | Brain_edit gains resource param for editing skills, memories, styles, templates |
| [v0.22.6](changelog/v0.22.6.md) | 2026-04-07 | Auto-move resolves to sibling +Status/ folder when already in +Status/ |
| [v0.22.5](changelog/v0.22.5.md) | 2026-04-06 | Version drift raises RuntimeError before exit for graceful MCP error |
| [v0.22.4](changelog/v0.22.4.md) | 2026-04-06 | Brain_create gains resource param for creating skills, memories, styles, templates |
| [v0.22.3](changelog/v0.22.3.md) | 2026-04-06 | Add superseded terminal status to designs taxonomy |
| [v0.22.2](changelog/v0.22.2.md) | 2026-04-06 | Brain_search gains resource param for cross-resource searching |
| [v0.22.1](changelog/v0.22.1.md) | 2026-04-06 | Read/list split and resource-scoped listing |
| [v0.22.0](changelog/v0.22.0.md) | 2026-04-06 | Add write guards blocking dot-prefixed and protected underscore folders |
| [v0.21.9](changelog/v0.21.9.md) | 2026-04-06 | Mcp server robustness — BaseException, signal handler, exc_info, silent swallows |
| [v0.21.8](changelog/v0.21.8.md) | 2026-04-06 | Support null-means-delete for frontmatter fields |
| [v0.21.7](changelog/v0.21.7.md) | 2026-04-06 | Add MCP server logging |
| [v0.21.6](changelog/v0.21.6.md) | 2026-04-06 | Auto-set `statusdate` on status transitions. |
| [v0.21.5](changelog/v0.21.5.md) | 2026-04-06 | Sync artefact definitions after upgrade |
| [v0.21.4](changelog/v0.21.4.md) | 2026-04-06 | MCP server version-drift hang, startup timeout, upgrade rollback |
| [v0.21.3](changelog/v0.21.3.md) | 2026-04-06 | Add documentation lifecycle — new, shaping, ready, active, deprecated |
| [v0.21.2](changelog/v0.21.2.md) | 2026-04-06 | Accept /tmp as valid body_file root on macOS |
| [v0.21.1](changelog/v0.21.1.md) | 2026-04-06 | Add delete_section operation to brain_edit, fix empty-body normalization |
| [v0.21.0](changelog/v0.21.0.md) | 2026-04-06 | Archive visibility — _Archive/ invisible to normal operations |
| [v0.20.1](changelog/v0.20.1.md) | 2026-04-05 | Fix: `_Archive/` folders are now immune to auto-move side-effects. |
| [v0.20.0](changelog/v0.20.0.md) | 2026-04-05 | Feature: `brain_edit` now automatically moves artefacts to `+Status/` folders when setting a terminal status, and moves them back out when reverting to a non-terminal status. |
| [v0.19.7](changelog/v0.19.7.md) | 2026-04-05 | **Release: [Security & Stability](changelog/releases/v0.19.7-security-and-stability.md)** |
| [v0.19.6](changelog/v0.19.6.md) | 2026-04-04 | Fix: MCP tool handlers (`body_file`, rename, shape-presentation, upgrade) accepted unbounded filesystem paths, allowing reads/writes/deletes outside the vault. |
| [v0.19.5](changelog/v0.19.5.md) | 2026-04-04 | Fix: MCP server now handles graceful shutdown per the stdio lifecycle spec. |
| [v0.19.4](changelog/v0.19.4.md) | 2026-04-04 | Feat: `compile_router` now emits `frontmatter_type` on every artefact dict. |
| [v0.19.3](changelog/v0.19.3.md) | 2026-04-04 | Refactor: Retired `docs/standards/` subfolder — single-file folder wasn't earning its keep. |
| [v0.19.2](changelog/v0.19.2.md) | 2026-04-04 | Fix: Migration scripts failing during MCP upgrade due to stale module cache. |
| [v0.19.1](changelog/v0.19.1.md) | 2026-04-04 | Refactor: Unified template placeholder substitution — new `substitute_template_vars()` helper in `_common.py` handles `{{date:FORMAT}}` and custom variable replacement. |
| [v0.19.0](changelog/v0.19.0.md) | 2026-04-03 | Shaping standard — single source of truth for iterative Q&A refinement of vault artefacts. |
| [v0.18.16](changelog/v0.18.16.md) | 2026-04-04 | Document brain_list, bump to v0.18.16 |
| [v0.18.15](changelog/v0.18.15.md) | 2026-04-04 | Fix: Router staleness detection now covers config resources (skills, plugins, styles, memories), not just artefact types. |
| [v0.18.14](changelog/v0.18.14.md) | 2026-04-04 | Feature: `init.py` defaults to current directory (no flags needed) instead of vault root. |
| [v0.18.13](changelog/v0.18.13.md) | 2026-04-04 | Fix: `resolve_artefact_path` now finds temporal artefacts by display name. |
| [v0.18.12](changelog/v0.18.12.md) | 2026-04-03 | Feature: `brain_edit` gains a `prepend` operation — inserts content before a section heading (or at the start of the body). |
| [v0.18.11](changelog/v0.18.11.md) | 2026-04-03 | Fix: `brain_action("rename")` no longer silently fails on cross-directory moves when Obsidian CLI is available. |
| [v0.18.10](changelog/v0.18.10.md) | 2026-04-03 | Fix: `sync_definitions` no longer proposes installing new artefact types during upgrade. |
| [v0.18.9](changelog/v0.18.9.md) | 2026-04-03 | Fix: `convert_artefact` now preserves the hub parent subfolder when converting between living types. |
| [v0.18.8](changelog/v0.18.8.md) | 2026-04-03 | Fix: Stop `built_at` advancing on incremental index updates. |
| [v0.18.7](changelog/v0.18.7.md) | 2026-04-02 | Fix: Guard `_check_router`, `_check_index`, and `_load_embeddings` against corrupted JSON cache files (valid JSON that isn't a dict). |
| [v0.18.6](changelog/v0.18.6.md) | 2026-04-01 | Refactor: Extract `now_iso()` utility to `_common.py`; `edit.py` uses it instead of inlining `datetime.now(timezone.utc).astimezone().isoformat()`. |
| [v0.18.5](changelog/v0.18.5.md) | 2026-04-02 | Script-level timestamps (edit): `edit_artefact()` and `append_to_artefact()` now update the `modified` frontmatter field on every write. |
| [v0.18.4](changelog/v0.18.4.md) | 2026-04-02 | Refactor: `create_artefact()` now captures a single `datetime.now()` and passes it to `resolve_naming_pattern()` and `resolve_folder()`, ensuring filename, folder path, and frontmatter timestamps all reflect the same instant. |
| [v0.18.3](changelog/v0.18.3.md) | 2026-04-02 | Script-level timestamps: `create_artefact()` now injects `created` and `modified` ISO 8601 timestamps into frontmatter at write time. |
| [v0.18.2](changelog/v0.18.2.md) | 2026-03-31 | Rename `brain_read` resources for clarity. |
| [v0.18.1](changelog/v0.18.1.md) | 2026-03-31 | Fix `sync_definitions --force` installing uninstalled artefact types. |
| [v0.18.0](changelog/v0.18.0.md) | 2026-03-31 | `+Status` folders for terminal-status artefacts — artefacts reaching terminal status now move to `+Status/` folders within their type directory (e.g. |
| [v0.17.4](changelog/v0.17.4.md) | 2026-03-31 | Fix `brain_edit` body wipe on frontmatter-only edits — `edit_artefact` unconditionally replaced the body with the `body` parameter, so a frontmatter-only edit (`body=""`) would silently clear the entire document. |
| [v0.17.3](changelog/v0.17.3.md) | 2026-03-31 | Fix stale doc references — updated 6 files still pointing to removed `extensions.md` (decomposed into `standards/extending/` in v0.13.0). |
| [v0.17.2](changelog/v0.17.2.md) | 2026-03-31 | Dependency management for vault MCP server — `install.sh` now reads from `.brain-core/mcp/requirements.txt` instead of hardcoding dependencies. |
| [v0.17.1](changelog/v0.17.1.md) | 2026-03-31 | Fix `brain_read(resource="file")` for non-artefact paths — full relative paths (containing `/`) now read any vault file directly, bypassing artefact folder validation. |
| [v0.17.0](changelog/v0.17.0.md) | 2026-03-30 | Vault config system and operator profiles — new `.brain/config.yaml` with two-zone model: `vault` zone (shared authority, profiles and operators) and `defaults` zone (customisable per-machine). |
| [v0.16.10](changelog/v0.16.10.md) | 2026-03-30 | Rewrite Obsidian CLI integration from subprocess to IPC socket — connects directly to Obsidian's `~/.obsidian-cli.sock` instead of spawning the Obsidian binary as a subprocess. |
| [v0.16.9](changelog/v0.16.9.md) | 2026-03-30 | Add `living/task` artefact type — brain-native tasks as persistent, queryable units of work. |
| [v0.16.8](changelog/v0.16.8.md) | 2026-03-30 | Normalise `.md` extension in artefact and file paths — agents no longer need to include the `.md` extension when passing paths to `brain_edit`, `brain_read`, or other artefact operations. |
| [v0.16.7](changelog/v0.16.7.md) | 2026-03-30 | `body_file` parameter for `brain_create` and `brain_edit` — agents can pass large body content via a temp file path instead of inline, keeping MCP call displays compact. |
| [v0.16.6](changelog/v0.16.6.md) | 2026-03-29 | Fix section-targeted edit corrupting following headings — `brain_edit` with a `target` section would concatenate replacement content directly with the next heading when the body lacked a trailing newline, corrupting the heading and making it invisible to subsequent section-targeted operations. |
| [v0.16.5](changelog/v0.16.5.md) | 2026-03-29 | Basename resolution for `brain_read` and `brain_edit` — `brain_read(resource="file")` and `brain_edit` now accept basenames in addition to full relative paths, resolving them like wikilinks (case-insensitive, `.md`-optional). |
| [v0.16.4](changelog/v0.16.4.md) | 2026-03-29 | Broken link auto-repair — New `fix_links.py` script and `brain_action("fix-links")` MCP action. |
| [v0.16.3](changelog/v0.16.3.md) | 2026-03-29 | Broken link prevention — New `check_broken_wikilinks` compliance check detects broken wikilinks (`warning`) and ambiguous wikilinks where the basename matches multiple files (`info`). |
| [v0.16.2](changelog/v0.16.2.md) | 2026-03-29 | MCP server robustness — Atomic JSON writes (temp+rename) prevent index/router corruption on crash. |
| [v0.16.1](changelog/v0.16.1.md) | 2026-03-29 | Namespace CSS snippet to `brain-folder-colours` — Renamed `folder-colours.css` → `brain-folder-colours.css` to avoid collisions when installing brain into existing vaults. |
| [v0.16.0](changelog/v0.16.0.md) | 2026-03-28 | **Release: [Infrastructure](changelog/releases/v0.16.0-infrastructure.md)** |
| [v0.15.12](changelog/v0.15.12.md) | 2026-03-28 | Artefact library manifests and schemas |
| [v0.15.11](changelog/v0.15.11.md) | 2026-03-28 | Callout section targeting for brain_edit |
| [v0.15.10](changelog/v0.15.10.md) | 2026-03-28 | Incremental index updates and staleness TTL for MCP server |
| [v0.15.9](changelog/v0.15.9.md) | 2026-03-28 | Shaping transcript topic switching and universal transcript linking |
| [v0.15.8](changelog/v0.15.8.md) | 2026-03-28 | Project subfolder standards, doc sync, version bump |
| [v0.15.7](changelog/v0.15.7.md) | 2026-03-28 | Canary maintenance: version gap, doc sync, singular type matching docs |
| [v0.15.6](changelog/v0.15.6.md) | 2026-03-28 | Accept singular artefact type keys across all MCP tools |
| [v0.15.5](changelog/v0.15.5.md) | 2026-03-28 | Remove design-proposals type, absorb into designs lifecycle |
| [v0.15.4](changelog/v0.15.4.md) | 2026-03-28 | Artefact library taxonomy improvements, design-proposals type, research definition rewrite |
| [v0.15.3](changelog/v0.15.3.md) | 2026-03-28 | Simplify review code fixes: move validation to check.py, clean up server.py |
| [v0.15.2](changelog/v0.15.2.md) | 2026-03-28 | MCP tool robustness: audit fixes, hardening, return type compat |
| [v0.15.1](changelog/v0.15.1.md) | 2026-03-28 | Broaden friction logs, add bug-logs artefact type |
| [v0.15.0](changelog/v0.15.0.md) | 2026-03-27 | Update docs, version bump to v0.15.0 for brain_process tool |
| [v0.14.12](changelog/v0.14.12.md) | 2026-03-27 | Add brain_process MCP tool with classify/resolve/ingest dispatcher |
| [v0.14.11](changelog/v0.14.11.md) | 2026-03-27 | Add process.py with classify, resolve, and ingest operations |
| [v0.14.10](changelog/v0.14.10.md) | 2026-03-26 | Add type description extraction and optional embedding support to build_index |
| [v0.14.9](changelog/v0.14.9.md) | 2026-03-27 | Fix upgrade to only copy changed files, preventing sync-service conflicts |
| [v0.14.8](changelog/v0.14.8.md) | 2026-03-27 | Match heading anchors, block refs, and embeds in wikilink updates |
| [v0.14.7](changelog/v0.14.7.md) | 2026-03-27 | Fix rename/delete to match filename-only wikilinks, not just full-path stems |
| [v0.14.6](changelog/v0.14.6.md) | 2026-03-27 | Add ingestions artefact type, update captures taxonomy |
| [v0.14.5](changelog/v0.14.5.md) | 2026-03-27 | MCP output polish (DD-026 cont.) — Bold past-tense action labels on confirmations (`**Compiled:**`, `**Created**`, `**Edited:**`, etc.) and proper `isError` flag via `CallToolResult` for error responses (enables error styling in MCP clients). |
| [v0.14.4](changelog/v0.14.4.md) | 2026-03-27 | MCP response readability (DD-026) — MCP tool responses now return plain text instead of JSON blobs for confirmations, list resources, and errors. |
| [v0.14.3](changelog/v0.14.3.md) | 2026-03-27 | Drop trailing space from tilde separator, align journal-entries, add prefixless migration |
| [v0.14.2](changelog/v0.14.2.md) | 2026-03-27 | Expand template vault defaults, remove Wiki |
| [v0.14.1](changelog/v0.14.1.md) | 2026-03-27 | Fix false conflicts on case-insensitive filesystems in migrate_naming |
| [v0.14.0](changelog/v0.14.0.md) | 2026-03-26 | Update docs, changelog, and version for generous filenames |
| [v0.13.5](changelog/v0.13.5.md) | 2026-03-26 | Add Writing _Published/ convention, expand template vault defaults |
| [v0.13.4](changelog/v0.13.4.md) | 2026-03-26 | Writing `_Published/` subfolder convention — published writing now moves to `Writing/_Published/` with date-prefixed filenames, mirroring the archiving standard's numbered workflow. |
| [v0.13.3](changelog/v0.13.3.md) | 2026-03-26 | Document target parameter in guide.md |
| [v0.13.2](changelog/v0.13.2.md) | 2026-03-26 | Add target parameter to brain_edit for section-level operations |
| [v0.13.1](changelog/v0.13.1.md) | 2026-03-26 | Backport vault people refinements + extrapolate to hub standard |
| [v0.13.0](changelog/v0.13.0.md) | 2026-03-26 | Add elicitation principle, expand hub pattern, promote defaults |
| [v0.12.5](changelog/v0.12.5.md) | 2026-03-26 | **Release: [Agent Bootstrap](changelog/releases/v0.12.5-agent-bootstrap.md)** |
| [v0.12.4](changelog/v0.12.4.md) | 2026-03-26 | Cookie skill — new SKILL.md for the cookies artefact type. |
| [v0.12.3](changelog/v0.12.3.md) | 2026-03-26 | People + Observations artefact types — two new artefact types. |
| [v0.12.2](changelog/v0.12.2.md) | 2026-03-26 | Add upgrade script and workspace registry |
| [v0.12.1](changelog/v0.12.1.md) | 2026-03-26 | Add upgrade script and workspace registry |
| [v0.12.0](changelog/v0.12.0.md) | 2026-03-25 | Add brain_session MCP tool for agent session bootstrap |
| [v0.11.10](changelog/v0.11.10.md) | 2026-03-25 | Rename _Attachments to _Assets with Attachments + Generated subfolders |
| [v0.11.9](changelog/v0.11.9.md) | 2026-03-25 | Add presentations artefact type to library |
| [v0.11.8](changelog/v0.11.8.md) | 2026-03-25 | Replace sys.exit with importlib.reload for MCP version drift |
| [v0.11.7](changelog/v0.11.7.md) | 2026-03-25 | Add captures artefact type to library |
| [v0.11.6](changelog/v0.11.6.md) | 2026-03-25 | Workspaces artefact type — new living artefact type in the artefact library. |
| [v0.11.5](changelog/v0.11.5.md) | 2026-03-25 | Include artefact type tokens in search title boost |
| [v0.11.4](changelog/v0.11.4.md) | 2026-03-25 | Use filename stem as search title instead of H1 heading |
| [v0.11.3](changelog/v0.11.3.md) | 2026-03-25 | Add BM25 title boosting to search index |
| [v0.11.2](changelog/v0.11.2.md) | 2026-03-25 | Add brain_read file resource, fix index.md tool list |
| [v0.11.1](changelog/v0.11.1.md) | 2026-03-25 | Add wikilink hygiene guidance to archiving and provenance standards |
| [v0.11.0](changelog/v0.11.0.md) | 2026-03-24 | Changelog for MCP privilege split |
| [v0.10.3](changelog/v0.10.3.md) | 2026-03-24 | Add read.py and rename.py scripts, refactor MCP server to thin wrapper |
| [v0.10.2](changelog/v0.10.2.md) | 2026-03-24 | Decompose extensions.md into granular files under standards/extending/ |
| [v0.10.1](changelog/v0.10.1.md) | 2026-03-24 | Doc updates for standards extraction and ideas changes |
| [v0.10.0](changelog/v0.10.0.md) | 2026-03-24 | Add init.py setup script, core skills system, and brain-remote skill |
| [v0.9.21](changelog/v0.9.21.md) | 2026-03-24 | Tighten versioning rule, clarify skill distinction in plugins.md |
| [v0.9.20](changelog/v0.9.20.md) | 2026-03-24 | Add naming convention standard, fix 4 non-conforming temporal naming patterns |
| [v0.9.19](changelog/v0.9.19.md) | 2026-03-24 | Extract shared utilities into _common.py, deduplicate 5 scripts |
| [v0.9.18](changelog/v0.9.18.md) | 2026-03-23 | Add version drift detection to MCP server |
| [v0.9.17](changelog/v0.9.17.md) | 2026-03-23 | Extend folder colours to graph view |
| [v0.9.16](changelog/v0.9.16.md) | 2026-03-22 | Add post-propagation canary for vault-side updates |
| [v0.9.15](changelog/v0.9.15.md) | 2026-03-22 | Add Memories system with compiler, MCP, and template vault support |
| [v0.9.14](changelog/v0.9.14.md) | 2026-03-22 | Add journals, canary system, standards infra, doc accuracy pass |
| [v0.9.13](changelog/v0.9.13.md) | 2026-03-22 | Move backups to `.backups/` — vault backups now live in a hidden dot folder at vault root instead of `_Config/Backups/`. |
| [v0.9.12](changelog/v0.9.12.md) | 2026-03-22 | Add self-adapting colour system |
| [v0.9.11](changelog/v0.9.11.md) | 2026-03-21 | check.py (DD-009) — router-driven vault compliance checker. |
| [v0.9.10](changelog/v0.9.10.md) | 2026-03-21 | User documentation — quick-start guide + full reference |
| [v0.9.9](changelog/v0.9.9.md) | 2026-03-21 | Compiler extracts status_enum + terminal_statuses from taxonomy files |
| [v0.9.8](changelog/v0.9.8.md) | 2026-03-21 | DD-009 check catalogue expansion + compliance_check.py cleanup |
| [v0.9.7](changelog/v0.9.7.md) | 2026-03-21 | Decision logs + friction logs temporal types |
| [v0.9.6](changelog/v0.9.6.md) | 2026-03-20 | Artefact library consolidation, snippets type, style.css for all 18 types |
| [v0.9.5](changelog/v0.9.5.md) | 2026-03-20 | Provenance convention, subfolders convention, 4 library entries, temporal blend migration |
| [v0.9.4](changelog/v0.9.4.md) | 2026-03-20 | Documentation accuracy pass — 8 issues resolved |
| [v0.9.3](changelog/v0.9.3.md) | 2026-03-20 | Archive date convention — archiveddate frontmatter + date-prefixed filenames |
| [v0.9.2](changelog/v0.9.2.md) | 2026-03-19 | User preferences convention + version bump to 0.9.2 |
| [v0.9.1](changelog/v0.9.1.md) | 2026-03-17 | _Archive convention for living artefacts |
| [v0.9.0](changelog/v0.9.0.md) | 2026-03-17 | Separate routing from system directives |
| [v0.8.1](changelog/v0.8.1.md) | 2026-03-17 | Idea graduation workflow codified — ideas get `status` (new/graduated/parked); designs get `status` (shaping/active/implemented/parked). |
| [v0.8.0](changelog/v0.8.0.md) | 2026-03-16 | Docs and version bump for Obsidian CLI integration |
| [v0.7.0](changelog/v0.7.0.md) | 2026-03-16 | **Release: [MCP Server](changelog/releases/v0.7.0-mcp-server.md)** |
| [v0.6.0](changelog/v0.6.0.md) | 2026-03-15 | BM25 retrieval index (Phase 1 hybrid retrieval) |
| [v0.5.0](changelog/v0.5.0.md) | 2026-03-15 | Compiled router foundation (DD-008, DD-016) |
| [v0.4.1](changelog/v0.4.1.md) | 2026-03-15 | Add _Attachments/ system folder for non-markdown files |
| [v0.4.0](changelog/v0.4.0.md) | 2026-03-15 | Lean router, taxonomy discovery, single-line install |
| [v0.3.0](changelog/v0.3.0.md) | 2026-03-15 | BREAKING — Drop version from .brain-core path |
| [v0.2.1](changelog/v0.2.1.md) | 2026-03-15 | **Release: [Foundation](changelog/releases/v0.2.1-foundation.md)** |
| [v0.2.0](changelog/v0.2.0.md) | 2026-03-15 | Breaking: Renamed core files — vaults referencing `.brain-core/v0.1.x/artefacts`, `.brain-core/v0.1.x/naming`, or `.brain-core/v0.1.x/principles` must update wikilinks. |
| [v0.1.1](changelog/v0.1.1.md) | 2026-03-15 | Fixed 12 inconsistencies across core, template-vault, and specification |
| [v0.1.0](changelog/v0.1.0.md) | 2026-03-14 | Initial release. |
