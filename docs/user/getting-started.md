# Getting Started with Brain

## What is the Brain For?

The Brain remembers for you so you don't have to. More than that, it remembers in a way that it understands what you mean and can help you do the things you want to do.

Most note-taking systems start organised and slowly decay. Files pile up, naming drifts, folders become dumping grounds, and finding things depends on remembering where you put them. AI agents make this worse — they create files fast but have no memory of what's already there, so they duplicate, misfile, and fragment your knowledge.

Brain solves this by giving your vault a self-reinforcing structure. Every file has a typed home. Naming and frontmatter follow predictable conventions per type. Agents can find existing work before creating new work, file things in the right place without being told, and maintain vault integrity as they go. Because the structure is consistent and machine-readable, agents don't just store your knowledge — they understand it well enough to surface the right context when you need it, connect related ideas across your vault, and act on your behalf with real awareness of what you've already thought, decided, and built.

The vault gets more useful over time, not less. You spend less time organising and more time thinking. You capture ideas without worrying about where they go. You come back after a break and find things where you expect them. Your agents work with the same conventions you do, so their output fits seamlessly alongside yours.

---

## Installation

Optional [managed Brain approvals](../functional/approvals.md) are selected
separately from MCP installation. Choose clients, scope and MCP/CLI surfaces
explicitly; omission leaves your approval policy unmanaged.

The quickest way to create a new Brain vault:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/rob-morris/obsidian-brain/main/install.sh)
```

Or from a local clone of the repo:

```bash
bash install.sh /path/to/brain
```

On native Windows, use the PowerShell launcher from a local clone:

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -VaultPath C:\path\to\brain
```

`install.cmd` is a cmd.exe wrapper over the same PowerShell launcher.

For non-interactive agent installs in restricted environments, scaffold the vault without MCP setup:

```bash
bash install.sh --non-interactive --skip-mcp /path/to/brain
```

The installer creates the vault from the template, copies `.brain-core/` into it, provisions the light machine resolution runtime used by no-MCP `brain session`, and then asks for explicit client selection (Claude Code, Codex, Grok, or All supported clients) and an MCP registration scope: this vault only (project scope, the default) or user scope, which also makes this Brain the machine default, provisioning the managed Python runtime as needed. `install.sh` and `install.ps1` both hand fresh/existing-vault install policy to the shared Python installer core at `src/brain-core/scripts/install.py`. The POSIX wrapper can also install brain-core into an existing Obsidian vault and detect already-installed Brain vaults; for those, the canonical upgrade path is `upgrade.py` and `install.sh` only delegates to it. `--skip-mcp` skips MCP registration only: the managed runtime is still provisioned, because managed CLI commands such as `brain session start` need it. In network-restricted environments the runtime step may fail; the installer keeps the vault, reports that step and prints `brain runtime repair` to rerun later. Use `--non-interactive --client all` (or name one client) for automated MCP setup; it selects the this-vault-only (project) scope. When upgrade changes either shipped runtime dependency export (`requirements.txt` or `requirements-semantic.txt` under `.brain-core/brain_mcp/`), `upgrade.py` provisions the matching shared runtime under `~/.brain/venvs/` itself; `install.sh --skip-mcp` does not skip that sync (it skips MCP registration only), so run `upgrade.py --no-sync-deps` directly to defer it. `upgrade.py --force` re-applies the same version and nothing else: it never re-runs migrations, and a downgrade is refused because migrations only run forward. An interrupted upgrade resumes by rerunning the upgrade. Project scope still outranks user scope for all three clients once the project-scoped MCP is active: in Claude, approve `brain` via `/mcp`; in Codex, trust the project and ensure `brain` is enabled for that project; in Grok, review its folder-trust prompt. See [install.sh](../functional/scripts.md#installsh) and [install.py](../functional/scripts.md#installpy) for full details, modes, and flags.

Semantic retrieval remains optional. Enable it later with
`brain retrieval enable --vault /path/to/brain --json`. That command
installs the pinned semantic runtime into the central managed runtime, snapshots
the pinned local model under `.brain/local/semantic-models/`, records
`.brain/local/semantic-model-manifest.json`, and refreshes embeddings sidecars
so semantic search stays local-only at query time.

**Requirements:** git and Python 3.12+. Python 3.12+ is required for install, init, upgrade, repair, and MCP server support because the shell launchers hand scaffold policy to the Python installer core. Brain installs its managed dependencies into a shared local runtime under `~/.brain/venvs/` rather than into your wider Python environment.

Base and optional semantic dependencies use complete locked exports. Changes to
either shipped export select a new shared runtime, even when semantic search is
disabled; optional packages remain opt-in. Explicit runtime repair verifies
installed versions as well as dependency consistency. Users need pip, not uv.
Native release certification covers CPython 3.12 on macOS arm64, Linux x86_64 and
Windows x86_64. Other Python 3.12+ combinations are best-effort. Current semantic
wheels require macOS 14+ arm64 or glibc 2.28+ Linux, and ONNX Runtime has no Intel
macOS wheel. Dependency or model download failures are reported separately
from the usable vault scaffold.

## Command-line usage

The installed `brain` CLI uses the same noun/verb grammar as MCP, direct script and typed Python projections:

```bash
brain vault check --request-json '{"actionable":true}' --json
brain runtime repair --json
brain command describe artefact.create --json
```

For selected-Brain automation without the machine-global CLI, use the one direct projection:

```bash
python3 .brain-core/scripts/command.py vault check \
  --request-json '{"actionable":true}' --json
```

### Agent bootstrap

MCP `session.start` (the `session_start` tool) is the normal bootstrap path. Follow `delivery.continuation` through `result.read` with the same result session until every page has been retrieved before ordinary work.

When MCP is unavailable, the launcher alternative is:

```bash
brain session start --json
```

Run it in the vault or a bound external workspace, or select a vault with `--vault /path/to/brain`. The launcher resolves the selected Brain and invokes the same canonical `session.start` owner. Complete its bootstrap pages too. Supported direct scripts are another tool-backed route; `command.py` can invoke `session start` when its interpreter meets that command's managed-runtime requirements.

The generated `.brain/local/session.md` is a Markdown mirror of the canonical session bootstrap. It is derived from the same model, not an independently authored source of truth. An agent without usable MCP, CLI or scripts can read that mirror through `.brain-core/index.md` if it exists.

If those tools and generated assets are unavailable, follow `.brain-core/md-bootstrap.md`. It routes through shipped `.brain-core/` instructions, `_Config/router.md` and the relevant taxonomy. This explicit fallback requires no code execution or compilation; the copied core instructions and authored vault files are enough.

Commands declare bootstrap, portable or managed dependency tiers. The adapter never silently provisions or changes tier; availability and one next action are part of the structural result. See [User Reference](user-reference.md#dependency-and-availability-model) and [Script Reference](../functional/scripts.md).

When you already have a registered Brain, create a workspace explicitly and then
register its local folder without choosing transport policy:

```bash
brain workspace create --vault /path/to/brain \
  --request-json '{"key":"example"}' --json
brain workspace register --vault /path/to/brain --workspace /path/to/project \
  --request-json '{"brain_id":"<registered-brain-id>","slug":"example"}' --json
```

Replace `<registered-brain-id>` with the local registered ID for the selected
Brain; `--vault` and `brain_id` must identify the same Brain.

Create is a contributor/content operation; register requires an existing active
canonical workspace and operator permission with exceptional consent. A missing
workspace leaves the folder unchanged and supplies its Brain-pinned creation
command. First registration needs an explicit slug; repeating the same binding
may omit it. A different binding requires explicit `workspace.rebind`, never a
force flag. Two folders can register against the same Brain/slug.

Registration writes a versioned manifest with `brain` and canonical `slug`, plus
the selected folder's derived registry row and normal local scaffold. Inspect
partial effects before retrying. A project, project hub, default parent and tags
are optional; tags never adopt existing content. See the
[explicit adoption workflow](workflows.md#explicit-adoption-and-reassignment).
When not initially authorised, use the
[local CLI job and consent workflow](../functional/cli.md#cli-jobs-and-consent).
MCP consent does not transfer. Bootstrap and MCP transport are separate choices:

```bash
brain mcp configure --vault /path/to/brain --workspace /path/to/project \
  --request-json '{"scope":"project","client":"all"}' --json
brain mcp configure --vault /path/to/brain \
  --request-json '{"scope":"user","client":"all"}' --json
```

To converge the selected Brain's bootstrap scaffold after binding, run the separate application command:

```bash
brain workspace configure-bootstrap --vault /path/to/brain \
  --workspace /absolute/path/to/project --json
```

This local CLI command configures optional agent bootstrap instructions in the
workspace; it does not create a Brain project or canonical workspace, change
its binding, or configure MCP transport.

To make any active Brain workflow discoverable as a native skill in Claude Code
and Codex, expose a thin discovery adapter explicitly:

```bash
brain skill expose --vault /path/to/brain \
  --request-json '{"name":"shaping","client":"all","scope":"global"}' --json
```

The adapter contains no workflow of its own. It calls `session_start`, resolves
the unqualified effective skill user-first, and loads that package from the
active Brain. A normal Brain or skill update therefore changes the workflow
without copying it into each client directory. Existing unmanaged skills are
preserved; after reviewing one, use `"replace":true` to archive its old
directory outside skill discovery under
`~/.<client>/.brain-skill-backups/` and install the adapter. Restart Claude Code
and Codex after the command reports a change. Installation is explicit because
these are machine-global client
directories, not vault-owned files.

Use `"scope":"project"` with `--workspace /path/to/project` for project-local
discovery. An existing canonical workspace binding takes precedence; otherwise
the configured machine default is used. The exposure command will not create or
change a binding.

`vault.read-file` is limited to ordinary non-hidden vault files and explicit public Brain Core documentation trees such as `.brain-core/skills/`. It cannot read `.brain/`, `.brain/local/`, `.obsidian/`, Brain Core defaults/scripts or a symlink resolving into those private namespaces.

---

## Two Kinds of Things

Everything in the Brain is either **living** or **temporal**. This is the only distinction you need to understand up front.

**Living artefacts** are things that evolve. A wiki page about Rust lifetimes, a design doc for your new app, an essay you're drafting. You come back to them, update them, and the current version is what matters. They live in root-level folders like `Wiki/`, `Designs/`, or `Writing/`.

**Temporal artefacts** are snapshots. A log of what you did today, a transcript of a conversation, research notes from investigating a problem. They capture a moment and then they're done. They live under `_Temporal/`, in a folder per type.

The relationship between them is where the Brain gets interesting. Temporal artefacts feed living ones. You jot down an idea in an idea log; later it becomes a living idea; later still it becomes a design. A research session produces temporal research notes; the findings end up in a wiki page. The Brain tracks these connections so nothing gets lost in translation.

---

## It's Just Markdown

There's no database, no proprietary format, no app you have to use. Your Brain vault is a folder of markdown files on your computer. Every artefact, every configuration file, every piece of the system — plain text, readable in any editor.

The Brain itself (`.brain-core/`) is a set of markdown docs and Python scripts that ship inside your vault. The configuration (`_Config/`) is more markdown — taxonomy definitions, templates, style guides, your personal preferences. The scripts compile these into a JSON file that tools can read quickly, but the source of truth is always the markdown you can open and edit.

This means you can work with your vault directly in Obsidian. Open files, edit them, use Obsidian's graph view to see connections, search with Obsidian's built-in search. The Brain's conventions (consistent naming, typed frontmatter (YAML metadata at the top of each file), wikilinks (`[[double-bracket links]]` between files) in the body) are designed to make Obsidian's features work well — backlinks resolve cleanly, graph view shows meaningful structure, and Dataview queries can filter by type or status.

When you work with an AI agent, session bootstrap supplies instructions and discovery routes derived from these files. The router and taxonomy are configuration inputs; the agent uses the tools to find relevant artefacts and read the type definitions it needs. Agents using the authored Markdown fallback read those inputs directly. You can also create and edit files in Obsidian: the conventions are simple enough to follow by hand.

The tools exist to make things faster, not to make things possible.

---

## What's in the Vault

Here's what a well-used Brain vault looks like at a glance:

```
Wiki/                         ← polished knowledge base
Zettelkasten/                 ← atomic concept cards (auto-maintained)
People/                       ← person hubs
Projects/                     ← project indexes
Releases/                     ← versioned release records
Workspaces/                   ← workspace hubs (linked to _Workspaces/ data)
Designs/                      ← design docs and proposals
Ideas/                        ← concepts being explored
Journals/                     ← named journal streams
Tasks/                        ← persistent units of work
Writing/                      ← essays, posts, chapters
Documentation/                ← technical docs and style guides
Notes/                        ← low-friction knowledge notes
Daily Notes/                  ← end-of-day summaries

_Temporal/
  Logs/                       ← daily activity timeline
  Plans/                      ← pre-work strategy
  Research/                   ← investigation notes
  Transcripts/                ← conversation records
  Shaping Transcripts/         ← Q&A refinement sessions
  Idea Logs/                  ← raw idea captures
  Journal Entries/             ← personal reflections
  Thoughts/                   ← unformed thinking
  Decision Logs/              ← "why we chose X"
  Friction Logs/              ← "this generated friction"
  Reports/                    ← process overviews
  Snippets/                   ← crafted short-form content
  Cookies/                    ← "that earned a cookie"
  Observations/               ← timestamped facts and things noticed
  Mockups/                    ← visual/interactive prototypes
  Captures/                   ← ingested external material
  Ingestions/                  ← processing records for content decomposition
  Presentations/              ← slide decks (Marp)

_Workspaces/                  ← freeform data containers for workspaces
_Assets/                      ← images, PDFs, generated output
_Config/                      ← router, taxonomy, styles, memories, preferences
_Plugins/                     ← external integrations
.brain-core/                  ← the Brain system itself
```

You won't have all of these on day one. Types get added as you need them. The vault grows with you.

---

## Your Vault, Your Way

### Starting Small

A new Brain vault ships with a practical starter set: Daily Notes, Designs, Documentation, Ideas, Notes, People, Projects, Releases, Tasks, Workspaces, Writing (living); Bug Logs, Captures, Cookies, Decision Logs, Friction Logs, Ingestions, Logs, Mockups, Observations, Plans, Presentations, Reports, Research, Shaping Transcripts, Snippets, Thoughts, Transcripts (temporal). That covers the core workflows — capturing knowledge, designing and documenting, tracking people and projects, planning and shipping releases, managing tasks, managing workspaces, writing, logging activity, recording decisions and observations, ingesting external material, refining artefacts, logging friction, capturing raw thinking, prototyping designs, presenting work, tracking bugs, and rewarding good work. You can add more types from the library as you need them.

### Adding Types When You Need Them

When you find yourself creating content that doesn't fit anywhere, that's the signal to add a type. The artefact library (`.brain-core/artefact-library/`) has ready-to-install definitions for types like Wiki, Journals, Zettelkasten, Printables, and more. Each comes with a taxonomy file and template. Folder colours are regenerated by `runtime.refresh-router`.

Use `brain type status --request-json '{}' --json` to inspect library types, then
install or update one with `brain type sync --request-json
'{"type_key":"living/wiki"}' --json`. Definition sync also runs automatically
after upgrades according to the vault's `artefact_sync` preference. It also
updates unmanaged custom taxonomies when a filing convention changes — today
that means rewriting a `## Naming` folder ending in `yyyy-mm` to file flat. An
upgrade dry run previews the rewrite before it is applied; `artefact_sync:
skip` suppresses it, and Naming folders that don't match are preserved and
warned about. See
[Direct Script and Python Command Interfaces](../functional/scripts.md) and use
`brain command describe type.sync --json` for the exact request contract.

The rule of thumb: add a type when you'll create multiple files of that kind and they need different conventions from what you already have. If it's a one-off, a subfolder or tag within an existing type is simpler.

### Growing Organically

Artefacts start as single files. When something outgrows one file, structure emerges naturally. Your novel starts as `Writing/my-novel.md` and eventually becomes `Writing/my-novel/index.md` with chapter files alongside. No upfront planning needed — the Brain adapts as your content grows.

A common pattern is **master/sub-artefacts**: when a master artefact accumulates enough related files to crowd the type folder, sub-artefacts move into a named subfolder while the master stays in the type root as the entry point.

```
Designs/
  Brain Master Design.md          ← master stays in root
  Brain/                          ← sub-artefacts cluster here
    Brain Inbox.md
    Brain Mcp Server.md
```

This works for any living type — designs, ideas, wiki pages. Sub-artefacts inherit the parent type, so no separate taxonomy or CSS is needed. When a sub-artefact reaches a terminal status, use `artefact.set-status`; the handler moves it into the matching `+Status/` folder. Use `_Archive/` only for deliberate removal from the active vault namespace.

### Giving Agents Context with Memories

When you mention a project, tool, or concept and your agent doesn't know what you're talking about, it can look it up. Memories (`_Config/Memories/`) are reference cards — factual context that agents load on demand.

Each memory has triggers (words or phrases you'd naturally use) and a body (what the thing is, where to find it, key facts). When you say "brain core" and the agent lacks context, it finds the memory with that trigger and reads it.

You can create memories for anything agents should know about — your projects, your tools, your codebase conventions. They're simple markdown files with a `triggers` list in frontmatter. Memories are "what is it?" context — if the agent needs "how do I do it?" steps, that's a skill. See the [Reference](user-reference.md) for the full format.

### Telling the Brain About You

Two files in `_Config/User/` shape how agents work with your vault:

- **`preferences-always.md`** — your standing instructions. How you like to work, what quality standards matter, what agents should always do (or never do).
- **`gotchas.md`** — learned pitfalls. Things that went wrong before and shouldn't happen again. Agents read this every session.

These are freeform. Write whatever helps.

---

## Upgrading

To upgrade brain-core to a new version:

- **CLI**: `brain upgrade --vault /path/to/brain --request-json '{}' --json` (add `"force": true` to re-apply the same version; it never re-runs migrations, and a downgrade is refused because migrations only run forward)
- **install.sh wrapper**: `bash install.sh /path/to/brain` — detects the existing install and delegates to `upgrade.py`
- **Every Brain at once**: `brain upgrade --all --json` upgrades every registered Brain below the target: it refreshes the shared CLI once, then upgrades each Brain on its own, so one Brain's failure rolls back only that Brain and the result names its retry command

### Workspace compatibility and explicit repair

The confirmed workspace upgrade policy permits automatic lossless format
conversion only. Ownership adoption or reassignment and identity renames require
an explicitly approved repair through existing public commands. Upgrade does not
infer project ownership from a project having only one associated workspace.
A one-off workspace rename request is specific user intent, not a general rename
rule.

Core 0.73.0 introduces this compatibility transition. Brains on earlier Core
versions receive the ownership scan; later upgrades do not repeat it. Use the
ordinary workspace checks for subsequent content drift.

Before Core cutover, the source-target compatibility preflight checks the vault
read-only against the target Core's canonical workspace validators. An
incompatible workspace record, hub ownership or shared default parent stops the upgrade
with affected records and remediation, before copying Core, changing VERSION or
creating a new rollback journal. Existing interrupted-run journal recovery remains
a separate prerequisite; a preview may defer compatibility until that recovery.

If the check refuses the upgrade:

1. Review the affected records and decide the intended identity, membership and
   parentage explicitly. Relevance tags are associations, not permission to adopt.
2. Approve and perform the required repair through the existing public commands
   supported by the installed Core. Ownership changes use `artefact.set-workspace`;
   parent and identity repairs use the applicable existing public command. Keep
   explicit recovery checkpoints and review intermediate effects. Multi-command
   repair is not atomic; verify the complete chosen scope before retrying upgrade.
   Do not edit internal state to bypass validation.
3. Verify the repaired records, then retry the same upgrade. The preflight must
   pass before Core cutover proceeds.

Released Core 0.72 provides the required repair commands. If an older installed
Core lacks them (including historical releases before 0.69), explicitly use a
coherent released 0.72 source as the bridge: preview its source upgrade with
`--dry-run`, then run that upgrade normally. Perform the approved repair in a
vault-only context, without an external `--workspace` binding, verify the result,
then retry the intended target upgrade. The bridge is an explicit operator step;
upgrade neither selects it automatically nor downgrades Core.
No new migration version, public command or automatic repair flag is introduced
by this policy. The development release proposal is deferred; the current VERSION
file does not establish that this policy has shipped.

The existing registered-folder format phase validates the active canonical hub
and shared policy, but preserves local defaults without validating them. Format
success therefore does not prove that workspace-scoped mutations are ready.
Check local policy after conversion to the current format; repair invalid local
defaults explicitly with `workspace.update-metadata`. Do not add local-default
validation before format conversion: that would block the conversion needed to
make the repair available.

Registered-folder metadata conversion remains the existing separately admitted
post-commit phase described below. Its receipts, offline handling and resumable
partial outcomes are separate from compatibility admission and the Core journal.
A compatibility refusal does not trigger an automatic MCP reset; after a completed
upgrade, use the existing diagnostic-led recovery guidance below.

### Upgrade execution and recovery

The checked upgrade runs every pending versioned migration in order, completes
the selected Brain's runtime warm-up before returning success, and records the
result in `.brain/local/last-upgrade.json`. If readiness cannot complete, the
launcher returns a known partial outcome with `brain runtime warmup` and
`brain runtime status` recovery guidance. A failed MCP ownership migration likewise
leaves the committed Core/CLI upgrade in place and reports recovery work;
direct `upgrade.py` reports `status: partial` and exits 1. Preserve client
approval settings when resolving MCP registration conflicts; they are client policy,
not permission for Brain to replace transport ownership.

`.brain-core/VERSION` is written last, after every migration and the CLI
cutover, so an interrupted upgrade leaves the old version in place and is
finished by rerunning the upgrade. If the run was killed (terminal closed,
power loss) rather than failing, the rerun first restores the vault from the
rollback journal the run kept under `~/.local/state/brain/upgrade-journals/`
(or `$XDG_STATE_HOME`), reports that it did, and then upgrades from that
state; recorded migrations are skipped and the interrupted one reruns. Anything
that changed in the journalled paths between the kill and the rerun is kept
under `~/.local/state/brain/upgrade-recovery/` before the restore replaces it,
and the report names that folder. If the rerun refuses because that journal
cannot be read, or belongs to a run the vault has since moved past, its message
names the journal and the choices. A same-version run whose installed core differs from the source
re-applies it without `force`, overwriting any local edits under `.brain-core/`;
keep customisations outside it. **Transitional note:** if the first upgrade
across this change is interrupted before the CLI cutover, resume it from the
new source (`install.sh` from a current clone, or `upgrade.py --source`), not
with `brain upgrade`, whose upgrader is still the old distribution's.

When upgrading from before 0.70.3, an optional [managed approvals](../functional/approvals.md)
follow-up points to `brain approvals inspect --json`. Review it, then explicitly
choose client, scope and surfaces with `brain approvals configure` if wanted.
The notice neither enables approvals nor removes manually created rules.

The vault registry (`~/.config/brain/vaults`) is the only list of the Brains on
a machine. Earlier releases also kept a derived copy in
`~/.config/brain/brains.json`; nothing reads or writes it now, so a leftover
file is inert. You may delete it once no Brain on this machine runs Brain Core
0.70.10 or earlier, whose `doctor.py`, `doctor_machine.py` and `machine.py`
scripts recreate it. Existing linked
workspace rows are kept, and the next `vault.check` or maintenance pass verifies
them.

Upgrade never silently deletes shared machine runtimes;
when read-only topology inspection proves orphan candidates, it reports `brain
runtime remove-orphans --dry-run` and the explicit removal command. When the Claude/Codex/Grok shaping discovery
adapter is first introduced or its template changes, it recommends
`configure.py agent-skills --client all` but does not run it automatically.
Ordinary updates to the active Brain's shaping workflow produce no adapter
prompt because installed adapters load that workflow dynamically.

An open MCP session refreshes Core automatically only when its managed runtime
is unchanged. Dependency changes require an MCP restart: agents receive a clear
`runtime_restart_required` result, while already-running work can finish. The
agent can use `brain_proxy_restart` when idle on supported POSIX systems; if that
fails or is unsupported, restart MCP in the host. CLI commands resolve the
current runtime on each invocation and do not need that session restart.

After upgrade, inspect `brain_proxy_status({})` in each running connection and
follow its highest-priority `next_action`; registration reconciliation does not
certify running sessions. Repair external prerequisites before recovery.
Changed targets, incompatible earlier public sessions and failures before proxy
entry still require reconnect, with external repair where indicated.

Changed tool contracts can still require **host tool rediscovery** after a
successful Core refresh. One typed transport warning on the first eligible Brain
result per connection/catalogue generation reports pending dispatch mappings or
observed proxy-code drift; later unaffected results remain quiet. Mapping evidence
does not certify full schemas or model-visible adoption. `brain_proxy_status({})`
reports pending tools and the
host-owned MCP `tools/list` operation separately from runtime readiness. Use the
host's actually exposed tool-refresh action, or reconnect Brain MCP if refresh
is unavailable/unverified. Brain `command_list`/`command_describe`,
`brain_proxy_refresh` and `brain_proxy_restart` do not refresh the host catalogue.
Follow every discovery page, inspect status and the affected host/model-visible
declaration, then verify an authorised safe affected call with its new contract.
Do not replay a completed call or retry an `interface_changed` call unchanged.
For mutation-only tools, record execution as unverified rather than running a
mutation solely to prove discovery. A successful unrelated read does not prove
that a newly added tool is available.

---

## Checking and Repairing

If you are not sure what is broken, start with:

```bash
brain vault check --request-json '{"actionable":true}' --json
```

When `vault.check` detects shaped infrastructure drift, it returns the exact
granular repair command to run.

Repair one named scope at a time:

```bash
brain runtime repair --json
brain mcp repair --json
brain runtime refresh-router --request-json '{"force":true}' --json
brain retrieval refresh-lexical --request-json '{"force":true}' --json
brain workspace repair-registry --json
brain retrieval repair-semantic --json
```

New MCP setup requires an explicit client or `all` (All supported clients).
For unattended installation, pass `--client all` alongside `--non-interactive`;
use `--skip-mcp` to skip MCP registration (the managed runtime is still provisioned). Windows uses `-Client all`.

For most broken-tooling cases, `brain runtime repair` is the important command when
the shared managed runtime under `~/.brain/venvs/` is broken. `mcp.repair`
repairs recorded caller-workspace project MCP state against that usable runtime.
Use `--request-json '{"scope":"user"}'` for the shared user connection,
`'{"breadth":"brain"}'` for a selected Brain's runtime and all recorded MCP
integrations, or `'{"breadth":"machine"}'` for all registered local Brains.
None acts as a first-time installer or adds an unselected client. Existing
pre-0.70 MCP registrations first need `brain mcp migrate --json`; inspect with
`--dry-run`. See [migration and bootstrap recovery](../functional/cli.md#migration-and-bootstrap-recovery)
for missing base Python, conflicts and interrupted transitions.
`retrieval.repair-semantic` is the semantic equivalent after a
vault has been opted in with `retrieval.enable`. It
restores the pinned runtime packages, local model snapshot/manifest, and
embeddings sidecars together. `router`, `lexical`, and `registry` are narrower
generated-state repairs and are usually best run when `vault.check` tells you to.

The CLI's launcher recovery stays bootstrap-safe and converges packageful work
into the central managed runtime under `~/.brain/venvs/`; it does not install
packages into your wider Python environment. Use `brain vault check`,
`brain runtime refresh-router`, `brain retrieval refresh-lexical`,
`brain workspace repair-registry` and `brain retrieval repair-semantic` for
the narrower generated-state scopes.

---

## Going Deeper

- **[System Guide](system-guide.md)** — architecture, conventions, and how the Brain works under the hood
- **[Template Library Guide](template-library-guide.md)** — the artefact library, installing types, and extending the system
- **[Workflows](workflows.md)** — day-to-day usage patterns: logging, ideas, knowledge building, working with agents
- **[Configuration](../functional/config.md)** — operator profiles, privilege levels, and vault configuration
- **[MCP Tools](../functional/mcp-tools.md)** — the agent tools: search, create, edit, and vault operations

## Using Grok

Choose `grok` wherever Brain asks for a client, or `all` to configure Claude,
Codex and Grok together. Grok-only setup writes native configuration and a
startup rule; it does not require Claude to be installed. Open Grok in the
vault or bound workspace, review its folder-trust prompt, then run
`grok inspect` and `grok mcp doctor brain` to check discovery and connectivity.
Ask Grok to call `session_start` and check the returned vault and workspace.
See [native client setup](../functional/cli.md#native-grok-setup).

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


### Selecting an installation release

Use `bash install.sh --version X.Y.Z --non-interactive --skip-mcp /path/to/brain` for an exact published release (`latest` selects published main). Native Windows uses `./install.ps1 -Version X.Y.Z -NonInteractive -SkipMcp -VaultPath C:\Brains\Example`. Without a selector, an installer in a complete local checkout uses that checkout; remote installation defaults to latest published source. A published release's permanent tag must match its stored Core version and certified commit. Source selection and the resolved receipt are shared by installer, template and Core; missing/conflicting tags fail rather than silently falling back.

Installation refreshes the machine-global CLI only when needed: when it is absent or structurally damaged, or when its bundled Core is older than the source being installed. A CLI bundling the same or a newer Core is preserved, because a refresh only moves forward. Explicit `--replace-cli` / `-ReplaceCli` forces a same-version refresh; selecting a Core version alone does not. Every refresh first checks every registered Brain: one newer than the source refuses it. When the refresh raises the CLI's full-support floor, other Brains below the new floor must be upgraded first (`brain upgrade --all` upgrades them together) or acknowledged with `--acknowledge-global-cli-cutover` / `-AcknowledgeGlobalCliCutover`, and stale registry rows and Brains whose `VERSION` cannot be read excluded with `--exclude-stale-brain ID` / `-ExcludeStaleBrain ID`. Otherwise those rows are only warnings with their fix. Upgrading an existing Brain (`brain upgrade`, `upgrade.py`, or an installer pointed at an installed vault) refreshes the CLI by the same rule, inside the upgrade, so a failed CLI install rolls the upgrade back; it never installs a missing CLI unless `--replace-cli` asks, and `--skip-cli` / `-SkipCli` (`skip_cli`) leaves the CLI unchanged with a warning when it is behind. `brain install` / `brain upgrade` also accept `version` or `source_root`, `replace_cli` and `skip_cli` in request JSON. CLI bootstrap failure stops before creating a new target vault and reports retry/repair guidance; later runtime provisioning and optional MCP setup retain their separate follow-up outcomes. Offline `brain --version` reports CLI identity, distributed-with Core and the full-support floor; a Brain below the floor is recovery-only until upgraded. No dedicated offline bundle is promised. See [CLI contract](../functional/cli.md) for the detailed contract.

### Optional protection for a Git-embedded Brain

For a vault inside a Git working tree, you can restrict Brain's durable edits
to explicitly chosen branches. Run `python3 .brain-core/scripts/configure.py
branch-guard --interactive --vault /path/to/vault` to review the selected vault,
repository and current branch and optionally accept that branch. Skipping is
normal. Noninteractive setup leaves policy unset unless explicitly configured;
Brain never initialises Git or infers permission to accept a branch.

Each checkout needs its own ignored local policy. Workspace registration only
selects a Brain and never transfers policy. Every caller of a shared physical
checkout uses that checkout's policy. See
[branch configuration](../functional/config.md#vault-local-git-branch-guard).
