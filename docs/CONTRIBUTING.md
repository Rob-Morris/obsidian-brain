# Contributing to Obsidian Brain

Guide for anyone working on brain-core. For a `dev` commit, see [development canary](../.canaries/pre-commit-development.md). The [pre-commit canary](../.canaries/pre-commit.md) remains the full release checklist.

**Agent contributors:** also read [contributor/agents.md](contributor/agents.md) and [standards/agent-workflow.md](standards/agent-workflow.md) for contributor-only workflow guidance.

## Canary Hook

A git pre-commit hook first runs deterministic repository-contract checks against
the exact staged snapshot, then verifies the subjective canary for the current
branch. On `dev` that is [pre-commit-development.md](../.canaries/pre-commit-development.md)
and `.canary--pre-commit`. A promotion branch uses
[pre-promotion.md](../.canaries/pre-promotion.md) and `.canary--pre-promotion`.
The hook checks that the receipt exists and covers the numbered tasks, then
deletes it after a successful commit so it can't go stale. Ordinary commits on
`main` are rejected.

The hook source is tracked at `.githooks/pre-commit`. To activate:

```bash
make hooks      # sets git to use .githooks/ directory
```

The committed post-commit hook also prints a fast offline CI reminder. It never
contacts GitHub or waits on external CI, so offline commits remain available.
After an authorised push, use `src/scripts/check_ci.py` as described in the
[post-push CI check](standards/agent-workflow.md#post-push-ci-check).
The optional `.git/hooks/post-commit` extension is for machine-specific actions;
its failure is reported separately from the already-created commit. Local vault
propagation canaries remain agent-followed policy, not automated hook execution.

The hook is read-only with respect to tracked files and the Git index. It
reports deterministic drift but never rewrites or stages a correction. Use
`python src/scripts/release.py prepare ...` for explicit dry-run-first release
mechanics, and run `make precommit-check` after staging to validate the exact
snapshot before attempting a commit. The target passes the current branch's
commit policy: `development` on `dev`, and `promotion` on `promotion/*`.

`.venv/bin/python src/scripts/check_repository_contracts.py` runs the same
deterministic checks against the working tree; `--staged` materialises the Git
index and executes that snapshot's checker, purpose-owned policy modules under
`src/scripts/_repository_contracts/`, and parser imports. It owns brain-core
VERSION and README badge coupling, current-version changelog Summary coupling,
decision-file/index parity and permanent numbering, artefact-library
metadata/catalogue/count invariants, and documentation reachability. These predicates are also exercised by
`tests/test_repository_contracts.py` under `make test`.

Adding a new subjective numbered item to the canary file automatically enforces
its receipt — no hook changes needed. Deterministic requirements belong in the
repository-contract checker or another test/linter instead. See
[canary.md](standards/canary.md) for how canaries work generally.

### When to update a canary

**Add a sub-item** when you introduce a new cross-cutting concern whose impact
requires judgement. For example, `docs/architecture/security.md` is `[4l]`
because code cannot determine whether a change alters the security model. Do
not add a checklist item for file/index equality or another predicate code can
decide.

**Update file paths** when you move or rename a document named by a subjective
review item. Documentation link reachability itself is machine-checked.

**Create a new canary brief** (in `.canaries/`) when you introduce a workflow with subjective steps that can't be tested deterministically. The pre-commit canary covers commit hygiene; a different workflow (deployment, vault propagation, release) would get its own brief. Each canary is self-contained — the hook tests any brief that follows the format.

## Documentation Layers

Brain has multiple documentation layers, each serving a different audience. For the reasoning behind this structure, see [Documentation Philosophy](architecture/documentation-philosophy.md). Keeping them in sync is the single biggest maintenance challenge — most documentation bugs come from updating one layer but not others.

This repo's documentation structure follows the [Agent-Ready Documentation Standard v1.0.0](standards/agent-ready-documentation.md). For how Brain applies that standard locally, see [Documentation Philosophy](architecture/documentation-philosophy.md).

### Repo docs (in `docs/`)

Most repo documentation lives under `docs/`. Audience layers have their own folders with `README.md` indexes, and `docs/standards/README.md` indexes the shared contributor standards used across those layers. Start with [docs/README.md](README.md), which links to the main documentation areas:

- [Architecture docs](architecture/README.md) — system design and decisions
- [Contributor docs](contributor/README.md) — contributor-facing docs
- [Functional docs](functional/README.md) — tool, script, and config reference
- [User docs](user/README.md) — user-facing guides and reference
- [Standards docs](standards/README.md) — shared contributor standards and workflow conventions

This repo keeps its live changelog at [docs/CHANGELOG.md](CHANGELOG.md), with one file per shipped version under `docs/changelog/` and milestone release files under `docs/changelog/releases/`.

Shared contributor standards live under `docs/standards/` and are indexed from [standards/README.md](standards/README.md), including [Agent Workflow](standards/agent-workflow.md), [Canary](standards/canary.md), [Changelog](standards/changelog.md), and [Commit Messages](standards/commit-messages.md).

If you add, move, remove, or rename repo docs, update the relevant `README.md` files so people and agents can still find them, including `docs/standards/README.md` for shared standards.

### Brain-core docs (in `src/brain-core/`, ship as `.brain-core/` in vaults)

| File | Audience | Purpose |
|---|---|---|
| [guide.md](../src/brain-core/guide.md) | Vault users + agents | Quick-start guide, ships in the vault |
| [index.md](../src/brain-core/index.md) | Agents | Thin route selector for the available session/bootstrap path |
| [session-core.md](../src/brain-core/session-core.md) | Agents | Checked-in authored source for static core bootstrap content and core-doc references |
| [standards/extending/README.md](../src/brain-core/standards/extending/README.md) | Agents + contributors | How to extend the vault (add types, memories, principles) |
| [standards/](../src/brain-core/standards/README.md) | Agents + contributors | Operational standards — naming, provenance, archiving, hub pattern, subfolders, user preferences |
| [colours.md](../src/brain-core/colours.md) | Contributors | Colour system algorithm, CSS templates |
| [artefact-library/README.md](../src/brain-core/artefact-library/README.md) | Agents + contributors | Type catalogue, install steps, browsing guide |

`session-core.md` is a curated bootstrap surface, not an exhaustive index of every shipped file. When bootstrap principles or the recommended core-doc/standards set changes, update it deliberately.

Rule: if a document ships in `.brain-core/`, write it for normal vault agents.
Contributor-only process guidance belongs in `docs/`, even when it explains how
to change brain-core itself.

Link policy for shipped docs:

- Use relative markdown links for navigation between `.brain-core` source docs.
- Use plain code-form file paths for bootstrap instructions that tell an agent which file to read next.
- Keep Obsidian wikilinks only in examples of vault-native syntax that users or agents should actually write into artefacts. This includes artefact taxonomies, templates, provenance examples, transcript formats, and literal router/trigger snippets.

## Versioning

A change under `src/brain-core/`, including a doc-only edit, is versioned when it is promoted to `main`. Development commits normally defer version declarations to promotion. A coherent proposed Core, CLI or proxy increment may be committed early; it remains unreleased until promotion validates and certifies the bundle. If it ships in `.brain-core/`, the promotion that includes it gets a version bump — no exceptions. Also bump it for end-user install or upgrade contract changes (`install.sh`, installer docs, upgrade entry-point guidance) even when those files live outside `src/brain-core/`, because they change the released product surface. This repo uses a pre-1.0 [semver](https://semver.org/) policy:

| Bump | When |
|---|---|
| **Patch** | Bug fixes, doc clarifications, and other additive, backward-compatible changes, including end-user install/upgrade contract changes |
| **Minor** | Breaking Brain changes that preserve the core model, including renamed/removed core files, breaking vault-structure or folder-convention changes, or breaking tool/script/MCP contract changes |
| **Major** | Fundamental model changes to the artefact model, router contract, or agent bootstrap/entry flow |

When a change touches versioned helper surfaces outside `src/brain-core/VERSION`, check them explicitly before commit:

- `src/brain-core/brain_mcp/proxy.py` — bump `PROXY_VERSION` when the shipped proxy behaviour changes, so upgraded vaults do not report the new proxy as `+modified`.
- `cli/brain` and `cli/brain.cmd` — keep both `BRAIN_INSTALL_REF`
  declarations pinned to `v<src/brain-core/VERSION>` and both
  `BRAIN_CLI_VERSION` declarations equal; bump the CLI version when dispatch or
  CLI-only behaviour changes.

### Release preparation

Release intent remains a contributor decision: decide whether work amends an
unreleased version or creates a new release, then choose the Brain Core, CLI
and proxy versions under the policies above. Tooling handles only the mechanics:

```bash
python src/scripts/release.py status
python src/scripts/release.py prepare \
  --core-version 0.61.0 \
  --cli-version 3.0.1 \
  --proxy-version 0.8.0 \
  --summary "Add bounded operational diagnostics" \
  --release-type "Breaking Brain Core minor; diagnostics contract" \
  --change "Describe the user-observable change."
# Repeat with --apply after reviewing the dry-run diff.
```

`status` compares `HEAD`, the Git index and the working tree. `prepare` is a
dry run unless `--apply` is explicit; it synchronises canonical version
declarations and creates the changelog row/entry from the supplied intent. It
does not infer semantic-version policy or author release prose. Use `--amend`
only when the target changelog entry already exists and its Summary is unchanged.

Before committing, stage only the intended release and run `make
precommit-check`. A correction made before integration/publication amends that
unreleased release without another bump; a correction to a released version
requires a new patch release.

## Dev branch

The development canary records the affected-owner verification decision described
under [Testing](#testing). Bounded changes use relevant serial tests; broad or
uncertain impact requires full serial `make test`. Full hosted CI remains on the
promotion candidate; local verification is a separate gate.

Ordinary work happens on `dev`, or on a short-lived feature branch that is
merged into `dev` before promotion. Development commits use `WIP:`, `docs:`,
`test:`, or `chore:` and normally defer version declarations to promotion. The pre-commit
hook on `dev` omits that staged version-bump check. It still runs the other
repository contracts. Ordinary commits on `main` are rejected.

`main` receives one version at a time through `src/scripts/promotion.py`:

```bash
python src/scripts/promotion.py status
python src/scripts/promotion.py prepare --input request.json
python src/scripts/promotion.py finish promotion/vX.Y.Z
python src/scripts/promotion.py publish <sha>
python src/scripts/promotion.py adopt [promotion/vX.Y.Z]
python src/scripts/promotion.py discard promotion/vX.Y.Z
python src/scripts/promotion.py discard promotion/vX.Y.Z --expected-sha <full-sha>
python src/scripts/promotion.py cleanup [--apply] [--json]
```

`status` lists the first-parent cuts after the shared ledger tip
(`origin/unreleased`, or `origin/main` when that ref does not exist yet).
`prepare` builds one candidate from the chosen cut, or from the `dev` tip
when the request omits `cut`, and pushes `promotion/vX.Y.Z`. It does not move
`main`, `unreleased`, or `dev`. `finish` requires that exact commit's CI to
have passed, then fast-forwards `unreleased` to the candidate and `dev` to the
replayed tail. It does not push `main`. `publish` fast-forwards `main` to a
commit already on `unreleased` whose candidate CI passed. `adopt` aligns a
loser with that ledger and replays only their extra `dev` commits. A tail
must be a linear run of ordinary commits. Feature merges belong at or before
the cut.

Promotion compares the selected cut with the last release, independently of any
version proposals on its excluded tail. A component still at its released
version takes the explicitly requested version, or retains its version for an
unchanged helper. A component already incremented in the cut must agree with
the requested version; omitted helper versions retain the cut declaration.
Downgrades, conflicting proposals and incoherent bundles are refused. Core
must advance. An already-authored Core release retains its changelog entry
and must match the requested Summary. Preparation synchronises known version
references; compatibility classification and deciding which components need
bumps remain contributor judgements, not guesses from changed file counts.

When promotion needs a prerequisite correction, make it a separate coherent
slice based on the released ledger, certify it as a patch, then replay pending
work onto that patch before cutting feature releases. Retain old development
history as provenance and use expected-SHA transitions; do not force-push an
unreviewed history rewrite. Corrections to an unpublished candidate use the
same intended version after explicit discard and recreation. A candidate with
failed CI cannot be finished merely to parent a later fix release. Use a new
patch after a certified version when the correction is independently
releasable. Publishing main remains a separate authorised step.

Finish observes CI once and refuses pending or missing results. Use the bounded
`check_ci.py --wait` command in the post-push standard when monitoring is wanted.

Run `adopt` from a clean `dev` checkout. It preserves local commits already
based on `origin/dev`; after a competing finish it replays only the local-only
suffix, including when the shared old tip is reachable through a provenance
parent. Replay conflicts leave the checkout and candidate unchanged. Pass the
stale local promotion branch explicitly to clean it up after alignment. A
candidate that can still finish is refused; use `discard` deliberately to
abandon one still waiting for CI. Remote cleanup deletes only the expected SHA,
so a same-name replacement is preserved. Adoption leaves the replay local and
reports the remaining ledger-to-dev range; push `dev` before preparing again.

Prepare runs the selected cut's `release.py` and imports in an isolated process,
then checks the actual candidate checkout with the primary Python environment.
Before repository contracts or the serial suite, preparation uses the candidate's
own release-fact reader and Brain Lab compatibility selector in an isolated
process. Incoherent release facts, missing or overlapping version adapters, and
an explicitly declared adapter CLI support baseline that disagrees with the
release bundle fail here. This preflight does not replace either verification
gate or native certification, and does not modify historical adapters.
The candidate name, Core version, canonical subject, source and tip trailers,
and release-only tree changes are validated together. Content replay preserves
source author/committer metadata; synthetic provenance commits use the
candidate's identity and date so retries reproduce the same SHAs.

Finish uses one atomic push with expected old SHAs for both `unreleased` and
`dev`. If the push outcome is uncertain, retry only after observing whether
both refs stayed unchanged or both reached the intended result. A settled
finish can recover via its retained remote candidate ref. Existing candidate
worktree edits are preserved during retry and cleanup.

Publish requires `main` to be checked out in no worktree before moving its
remote or local ref. Local `main` is optional; when it matches the old remote
tip it advances too. A repeated publish at the same remote SHA does not push
`main` or repeat CI, but retries candidate-ref cleanup. Cleanup failure is
reported after publication and does not roll it back.

### Promotion housekeeping

`cleanup` inventories promotion branches, origin tracking refs and canonical
candidate worktrees. It refreshes shared refs but previews removals by default;
`--apply` performs a fresh classification under the promotion lock. `--json`
reports each observed SHA, state, action and reason, plus any errors.

| Observed state | Cleanup action |
|---|---|
| Validated candidate on main's first-parent line | Remove its matching remote ref and clean local candidate state |
| Validated candidate on unreleased, not yet published | Remove clean local state; retain the remote ref for publication/retry |
| Finished/published tracking ref with no remote branch | Remove that exact stale tracking ref |
| Unfinished or unrecognised candidate | Preserve; abandonment requires explicit `discard` |
| Dirty, foreign, missing or externally checked-out candidate worktree | Preserve and report the reason |

This also handles local candidates left behind by another clone's finish or
publication, even after later versions have advanced the ledger. Local refs
are deleted under an expected-SHA comparison; remote batches use atomic
expected-SHA leases and are observed again after the push. A transport error
with observed absence is a settled deletion. Partial failures are reported
without undoing successful work; retry the same command after resolving the
reported obstruction. Neither command moves main, dev or unreleased, and
cleanup never prunes recovery plan/result records or guesses from candidate age.

For an unfinished remote-only candidate, `discard` requires `--expected-sha`;
it fetches and validates that identity before deleting it. An existing local
candidate branch supplies the ownership SHA when the option is omitted. A
same-name replacement is preserved and reported. Dirty candidate worktrees
are refused before remote abandonment, so their recovery ref remains available.
An already finished candidate belongs to `cleanup` locally and `publish` remotely,
not `discard`. Preview-preserved items are not errors; failed attempted removals
produce a non-zero exit with their partial results.

The common promotion lock coordinates these commands in one clone. Worktree
ownership is rechecked before local ref deletion, but arbitrary concurrent
Git commands do not take that lock: avoid checking out or editing candidate
worktrees during cleanup. Ref leases/CAS protect changed SHAs; they are not a
filesystem transaction or a lock on other clones.

Make wrappers: `make promotion-cleanup` previews; `APPLY=1` applies.
`make promotion-discard BRANCH=promotion/vX.Y.Z SHA=<full-sha>` supplies explicit ownership.

Direct pushes that bypass the local hook still receive full main CI unless
that exact SHA has passing candidate evidence. If such a push leaves `main`
outside the unpublished ledger, promotion stops with a reconciliation
diagnostic. Use the explicit [promotion recovery workflow](contributor/promotion-recovery.md)
to plan, review, stage and CI-verify a rebuilt queue before atomically aligning
unreleased and dev. Do not force either shared branch to hide the divergence.

The request JSON names `core_version`, `summary`, `release_type`, `changes`,
`date`, `body`, and optionally `cli_version`, `proxy_version`, and `cut`.
`release.py` still owns the version-file edits. Write `.canary--pre-promotion`
from `.canaries/pre-promotion.md` before prepare. Prepare removes that receipt
only after the candidate push succeeds, and leaves the checklist in place.

## Changelog

The live changelog is tiered:

- `docs/CHANGELOG.md` — newest-first index
- `docs/changelog/vX.Y.Z.md` — one file per shipped version
- `docs/changelog/releases/vX.Y.Z-<slug>.md` — one file per shipped milestone release

For each shipped version:

- create `docs/changelog/vX.Y.Z.md` with a short top-line Summary (~60–75 chars, imperative, no period, no version suffix, specific identifier) plus supporting bullets
- write the same Summary text into the new row's `Summary` cell in `docs/CHANGELOG.md`. The Summary is one canonical text used three places — per-version top-line Summary, index `Summary` cell, release commit subject — drafted once before commit
- preserve `BREAKING —` in the `Summary` when the per-version entry requires install-manager action
- milestone rows use `Release: <title>`
- if the version closes a shipped `living/release`, add or update the matching file under `docs/changelog/releases/`

Never rewrite older per-version files to “fix history”. Add any correction in the current version's entry instead.

The repository-contract checker enforces the current VERSION entry and index
row as one canonical Summary, rejects trailing periods and version suffixes,
and requires the VERSION row to be newest. Judgement about wording quality,
release scope, and whether a milestone note is warranted remains contributor
work.

To propagate or rehearse an immutable commit while later work remains dirty,
materialise the committed source first:

```bash
python src/scripts/release.py export --ref HEAD --destination /new/path
```

The destination must not already exist. The export contains the selected Git
tree only, so working-tree and index changes cannot leak into an upgrade source.

## Commit Messages

Every commit in this repo should have a scannable subject and a body that explains *why* the change exists, not just what the diff already shows. See [standards/commit-messages.md](standards/commit-messages.md) for the subject-line template, body structure, worked example, and drafting rules. For release commits, the subject is `<Summary> (vX.Y.Z)` where `<Summary>` is the canonical Summary text — the per-version file's top-line Summary, also filled into the matching `docs/CHANGELOG.md` index row — verbatim, parenthesised version suffix, never `as vX.Y.Z`. Release commits stay prefix-free. Non-versioned support commits must use exactly one of the prefixes `WIP:`, `docs:`, `test:`, or `chore:`. Read `git diff` and `git diff --stat`, the matching index row, the corresponding `docs/changelog/vX.Y.Z.md` entry (if any), and recent `git log --oneline` output before drafting. Use only public-safe references in the message body — anything a stranger can verify using only `git log` and the public web.

## Testing

### Writing reliable tests

- Name the behaviour and choose its boundary. Exercise argument construction,
  validation and decisions in-process; use a real subprocess when installation,
  descriptor inheritance, streaming, process cleanup or protocol behaviour is
  the claim. Keep representative real-boundary tests when splitting a matrix.
- Inject at an existing dependency seam, not the method whose behaviour is
  being asserted. A fake should reject unexpected operations and return the
  real boundary's result shape. Assert the delivered effect, not only that a
  call succeeded (for example, inspect the streamed archive's paths and bytes).
- Pin fake executable interpreters to the test Python and isolate relevant
  ambient configuration. Do not alter the environment of native acceptance
  tests that deliberately exercise the real host. Do not invoke real services
  accidentally through a fallback executable or inherited credentials.
- Bound external work and clean up owned children on every exit path. Use
  readiness/events for ordering; a sleep or a tight elapsed-time assertion is
  not evidence that a child reached the state under test. A deadline is a hang
  guard, not a performance benchmark.
- Preserve failure evidence: exit status, timeout/cancellation, both captured
  streams and relevant progress markers. `brain_test_support.process_diagnostics`
  bounds output for controlled test processes; do not use it for real secret-
  bearing output. Production diagnostics must retain safe status facts without
  leaking credentials or pointing to already-deleted temporary evidence.
- Reuse immutable fixture assembly where it removes measured/repeated cost;
  give each mutation test its own clone. Do not share writable session state.
- Keep shared proxy harness code in `tests/proxy_test_support.py`, not in a
  collected test module. Keep scenario-specific servers beside their tests.
  Proxy forwarding, recovery, drift, replay and timeout tests have separate
  modules; a move must preserve test cases, parameter IDs, markers and fixture
  scope, and update live characterisation references.
- Patch a component's dependency binding rather than mutating a shared stdlib
  module. In-process proxy helpers use test-owned logging and fake-thread
  bindings; tests of real threads/processes still own shutdown and joining.
  Check suspect tests together and in reversed order before prescribing process
  isolation. Use a separate process when the state cannot safely be restored,
  not to hide a leak that the harness should fix.
- Diagnose a flake with its failure output, isolation/ordering comparisons and
  subprocess evidence. Do not hide it with retries, larger timeouts, skips or
  by mocking away the boundary under test. An isolated pass is not a full-suite
  pass. Record process-count or duration evidence for performance claims.

### Running verification

Dependency intent and generator policy live under `dependencies/`; see the
[dependency workflow](contributor/dependencies.md) for intentional updates,
offline staged freshness checks and required native release certification.

Before a dev or feature commit, apply the selection rule below using `.venv`
with Python 3.12. Verify the final relevant inputs, including generated changes.
An edit invalidates the checks it can affect; rerun those checks rather than
automatically repeating unrelated passing suites. Record earlier broad evidence
and later delta checks separately; do not claim an earlier run tested new code.

```bash
make install   # first time — creates venv, installs dependencies
make test      # runs pytest
```

### Selecting development verification

Before starting expensive verification, record the changed inputs, existing
passing evidence, affected consumers, selected commands and why each is needed.
Use this rubric for dev and feature commits, including WIP:

1. Trace the changed behaviour to its owner and callers. Include changed tests,
   the owner's regressions and relevant integration boundaries; include slow
   tests when they exercise that behaviour. For several bounded owners, take
   the union. Similar filenames or unchanged installer code alone do not prove
   that an installer regression is irrelevant: launcher, runtime, defaults and
   version contracts can be installer inputs too.
2. Use full serial `make test` when impact is broad or uncertain. Changes to
   global test isolation, collection/import semantics, dependency versions or
   widely shared execution/security/bootstrap contracts normally require it.
   A helper in a shared file may still be bounded when the changed functions
   and all consumers are traced. Establish scope from that behaviour and its
   consumer set rather than the containing filename.
   Presentation-only pytest options do not change collection semantics.
3. Preserve the selected suite's prerequisites: run `make dev-link` before
   direct pytest paths that consume the template engine, and provision the
   documented optional dependencies where relevant. Inspect skips and their
   reasons; an absent required prerequisite is missing evidence, not a pass.
   Run the selected tests serially. Do not use `-m 'not slow'`, parallelism or
   only the previously failing test as a substitute for relevant regressions.
   Optional semantic-stack and native Docker requirements retain their existing
   ownership. Selection does not waive a relevant environment requirement.
4. Run staged repository contracts for every commit. Check changed public API
   documentation when applicable. Documentation-only changes need the relevant
   contracts and content checks; shipped bootstrap/configuration is behavioural
   input, so trace its consumers too.
5. Record commands, outcomes, input identity and omitted coverage in the
   development canary. A selected pass is not a full-suite pass and cannot prove
   ordering against omitted tests. Full serial candidate verification and hosted
   certification remain required release gates.

Examples of traced consumer sets (recheck references when these owners change):

| Bounded change | Relevant verification |
|---|---|
| Promotion orchestration | `tests/test_promotion*.py`, `tests/repo/test_promotion_canary.py`; Lab compatibility changes also include `tests/repo/brain_lab/test_compatibility.py` |
| Installer-source assembly (`copy_install_source`) | `tests/test_install_fixture.py`, `tests/test_install_script.py`, `tests/test_install_core.py`, `tests/test_install_then_doctor.py`, `tests/test_install_script_vault_registry.py`, `tests/test_install_approvals.py`; shared template ignore changes also include `tests/test_compile_colours.py` |
| A CLI reader of selected-Brain output or Brain state (`cli/_local_cli/`, `cli/_launcher/`) | The owner's tests and `tests/application/test_cli_compat_fixtures.py` (see [CLI compatibility fixtures](#cli-compatibility-fixtures)) |
| CLI compatibility recording (`tools/brain-lab/container/cli_compat_fixture.py`, `cli_compat_record.py`, `scenarios/cli-compat-record.json`, `make record-cli-compat`) | `tests/repo/brain_lab/test_cli_compat_recording.py`, `tests/application/test_cli_compat_fixtures.py` and, because the matrix renderer uses the set format and `cli_compat_workflow.release_tag`, `tests/repo/brain_lab/test_cli_compat_matrix.py` |
| CLI compatibility matrix (`tools/brain-lab/cli_compat_matrix.py`, `container/cli_compat_matrix_acceptance.py`, `scenarios/cli-compat-matrix.json`, `make test-brain-lab-cli-compat-matrix-docker`) and the historical acceptance helpers it shares (`container/historical_upgrade_acceptance.py`, `container/tree_manifest.py`) | `tests/repo/brain_lab/test_cli_compat_matrix.py`, `test_characterisation.py` and `test_brain_lab_application.py`; live, the matrix scenario (and the historical-upgrade and killed-upgrade scenarios for the shared helpers) |
| Other owner or helper | Trace its actual consumer closure and record the selected files; if that closure cannot be established confidently, run the full suite |

File-access changes additionally trace source selection, inference, cache reuse,
preparation, execution and post-commit cleanup. Include the applicable canonical
filesystem/owned-path/lock tests and every changed content, staging, retrieval or
maintenance owner. Negative cases must observe refusal before prohibited content
reads or effects, alongside supported positive cases; a final error alone is not
proof. Preserve the separate policies in the [security model](architecture/security.md#operation-specific-file-authority).
Native Windows object/lock cases must be included in the existing smoke job's
explicit invocation; mocked Windows branches are not equivalent evidence.

Do not repeat unchanged successful verification just because a commit was made
or ancestry changed. Check source, dependencies, relevant environment and the
meaning of the prior run before reusing evidence. Failed or interrupted runs
are not passing full gates. Establish safe interruption and recovery before
stopping expensive work, except when the user explicitly requests an immediate
pause. Do not silently restart a full suite after interruption or evidence
mismatch: explain which evidence remains valid and choose the necessary work.
Promotion preparation currently runs its full candidate suite; this dev policy
does not add a promotion-evidence receipt or bypass that gate.

### CLI compatibility fixtures

`tests/application/test_cli_compat_fixtures.py` runs in `make test` without
Docker. It checks the current CLI against the recorded contract of every released
Core version from the support floor (`CLI_FULL_SUPPORT_CORE_VERSION` in
`cli/_version_contract.py`) upwards. Each set in `tests/fixtures/cli_compat/<version>/`
is recorded from that release's own source and records the Core's contract, not
answers to a particular CLI:

- **What the Core accepts:** the closed request schema that `command.describe`
  publishes for every catalogue command, with detail-referenced schemas resolved;
  the flags of that release's `command.py` parser; and the options its private
  job-initialisation parser declares.
- **What the Core returns,** on the application wire: command discovery, result
  envelopes and their `result.read` navigation, the invalid result-session
  refusal, a workspace-bound invocation, the `session run` interface epoch and a
  workspace-bound owner-initialisation handoff with a result-session file, and
  Doctor's paged `vault.check`. Each route's file is self-contained.
- **The Brain state the launcher reads with its bundled Core:**
  `.brain-core/VERSION`, the runtime dependency exports and runtime contract, the
  approval contract, the workspace schema contract, a workspace manifest, and the
  vault and workspace registries.

The test checks every `command.py` and job-initialisation argv the CLI builds
against the flags of the version under test, including `--workspace`,
`--operator-key`, `--dry-run`, `--operation` and `--result-session-file`, and
validates every request against that version's schemas. Beyond the requests the
replayed routes provoke, it builds every `command list` request the CLI's own
parser can produce (each application filter, view, refresh, page-size bound and
a recorded cursor) and every Doctor `vault.check` request (each actionable mode
and severity filter), and validates each against every set. Validation is
`jsonschema`'s Draft 2020-12 validator behind a gate that every schema must pass
first: the gate admits exactly the JSON-schema vocabulary Core emits and fails
closed on any other keyword or type, an unresolvable reference, or an open
object (`additionalProperties` omitted, `true`, `{}` or annotation-only). Objects
Core declares free-form on purpose are listed by command and path in the test's
`OPEN_BY_DESIGN`, each with its reason, so a new one needs review. The CLI's
readers are driven with the recorded responses, matched by command within a
route; a `result.read` matches by the `result_id`, `continuation` or `detail`
that came from a recorded response, so CLI-chosen values such as `page_size` are
validated but never matched.

Each set's `index.json` holds its `schema`, Core facts and provenance
(`core_version` and the `source_ref` commit) and `files`, which maps every other
file in the set to the `sha256:` digest of its bytes. The test checks every file
against its row, the file set against the index and against `READERS` (the
maintained index of which CLI readers consume each file), and, where the
`v<version>` tag exists locally, that `source_ref` is that tag's commit (shallow
clones lack tags, so the check runs only where it can). It pins the digest of
each set's `index.json` in `RECORDED`, so an append shows in review as added
index rows and an edit to a recorded file as a changed row.

Not covered: the compiled router, the `permission_admin` helper wire, live
owner-socket frames, a job initialisation that authenticates an operator
key (the flag is validated, but no recorded handoff carries a key), a description delivered as paged
fields (no released Core pages one at its defaults, so the continuation branch of
the CLI's description reader has no evidence), value limits that Core checks
in code rather than in its schemas (the release Lab run covers those),
`brain mcp serve`'s launch of the selected Brain's MCP proxy (the argv and
environment in `cli/_mcp_stdio.py`), and the Core stderr diagnostics the CLI
matches verbatim in `cli/_local_cli/execution.py` (unbound workspace, workspace
metadata schema, unresolvable workspace), where a Core rewording silently
degrades to the generic message. Release preparation does not yet record the
candidate's set automatically, so until it does the set is recorded by hand from
the candidate.

**Sets are append-only: a set gains files, and a recorded file never changes.**
Each set's index is pinned by digest in the test's `RECORDED`. A failing
compatibility test means a shim or a floor raise, never a fixture edit. When a
change breaks a supported Core, either:

- add a shim in `cli/_compat/`, which is created with its first shim; or
- raise the floor deliberately, with changelog rationale, and delete the sets
  below it.

When the CLI starts reading a new surface, add its file to `READERS`, then record
that surface from each supported release's own source and append it beside the
existing files: `make record-cli-compat CLI_COMPAT_REF=v<version>
CLI_COMPAT_SURFACES="<fixture path>"`. Appending refuses a set from another
version or commit, a set whose files no longer match its index, and any file the
set already holds, whatever its bytes. Move each index pin in the same commit.
Every set must hold exactly the files `READERS` lists, so a new reader needs
that backfill for every supported version.

Released versions are the `docs/changelog/v<version>.md` entries; the repository
contract requires the current version's entry, and entries are never removed.
Every released version from the floor up to, but not including, the version in
`src/brain-core/VERSION` must have a set; the current version's set is optional
until it is recorded from the release candidate. Sets below the floor, above the
current version, or for an unreleased version are refused. Record version N from
its tag with `make record-cli-compat CLI_COMPAT_REF=v<N>` before bumping
`VERSION` past it.

`make record-cli-compat` (Brain Lab with Docker) runs the host workflow
`tools/brain-lab/cli_compat_workflow.py` around the scenario. Before the run
starts, it resolves the commit and requires the release's local `v<version>`
tag to name it; only the worktree's own `VERSION`, the release being prepared,
may be recorded untagged, so any other version without a local tag refuses
until tags are fetched, and a git failure refuses rather than reading as an
untagged release. It then refuses an existing set, or for an append any set the
recording cannot append to, and writes the scenario request
(`tools/brain-lab/scenarios/cli-compat-record.json`) with a staging directory
outside the worktree. After the run it adopts the recording into
`tests/fixtures/cli_compat/<version>/`, or appends its files and rewrites the
index, and prints the index digest for `RECORDED`. The set format (sanitising,
encoding, the index and its digests) is
`tools/brain-lab/container/cli_compat_fixture.py`, shared by the host workflow,
the recorder and the test. The recorder `cli_compat_record.py` is baked into the
Brain Lab image beside it and reads the catalogue, the parsers and the job
initialiser through the recorded Core's own modules and source, so a Core that
changes that layout needs a recorder change. The host workflow stays outside
`container/`, so changing it does not change the Lab base build. The recording
tools' own tests are `tests/repo/brain_lab/test_cli_compat_recording.py`.

### Controlling long development tests

The optional POSIX contributor controller runs one serial pytest process. It
keeps useful work running until the agent asks to stop; it adds no per-test
execution deadline. Ordinary pytest, `make test`, parallel feedback and release
certification do not load its plugin. Run `make dev-link` first for tests that
consume the template engine, as with direct pytest.

Start a run using a fresh state directory (or omit `--state-dir` for a unique
directory under `.pytest_cache/controlled/`):

```bash
.venv/bin/python src/scripts/dev_tests.py run --state-dir /tmp/brain-dev-run -- -q tests/test_mcp_proxy_timeouts.py
```

The controller prints the run directory immediately and remains running while
pytest works. Another terminal or agent tool invocation can inspect it or send
a targeted request:

```bash
.venv/bin/python src/scripts/dev_tests.py status /tmp/brain-dev-run
.venv/bin/python src/scripts/dev_tests.py finish /tmp/brain-dev-run --reason "finish useful work then release the workspace"
.venv/bin/python src/scripts/dev_tests.py interrupt /tmp/brain-dev-run --reason "need faster feedback"
.venv/bin/python src/scripts/dev_tests.py follow-up /tmp/brain-dev-run --state-dir /tmp/brain-dev-followup
```

`status` reports the current test, phase, elapsed time, available progress,
outstanding work and combined development coverage. Keeping the run alive needs
no command. `finish` lets the current test and cleanup finish, then stops before
the next test. `interrupt` requests cooperative wrap-up of the observed attempt;
stale commands cannot affect its successor. A repeated interruption does not
renew its stop budget. Request publication is not proof that cleanup completed.
Detailed pytest output remains in the run's `stdout.log` and `stderr.log`,
alongside the existing failure-log paths.

Supported waits call `_test_control.checkpoint(progress)`. The proxy transport
read/predicate helpers already do this. Test authors explicitly register audited
resource-restoration predicates with `_test_control.register_cleanup(check)`;
each must return exactly `True` after normal pytest teardown. For example, a
scenario that owns only a captured subprocess can verify its exit and closed
streams. Register all applicable resources, not a generic always-true flag.
These helpers perform no I/O during ordinary pytest runs. Checkpoints never
interrupt cleanup phases or replace an exception already unwinding.

No predicates, a failed predicate, teardown failure or an uncooperative test
stops the whole run. The controller owns a five-second wrap-up budget from the
explicit interrupt request, then allows three seconds for orderly whole-group
termination before force termination and a bounded reap. It stays outside the
pytest termination group. After escalation no next test starts in that run;
unconfirmed termination remains an explicit failure. These are stop budgets,
not limits on an otherwise healthy test's duration.
When wrap-up stops the run, the original budget includes final session cleanup.

The exact collected scope is saved before tests; terminal outcomes are appended
before the next test, and the controller writes a receipt even if pytest never
reaches session finish. Test names live in the scope manifest; bounded outcome
records reference positions in that run's manifest, so large parametrized IDs
retain their exact identity. Interrupted/torn records cannot credit a pass.
Operator interruption is distinct from a normal failure or legitimate
applicability skip. Partial runs remain non-green; a successful status query is
not a gate.
Combining passes also requires a matching normal-exit marker written only after
`pytest.main()` returns through session and plugin finalisation.

Follow-ups restart fixtures and whole test bodies, preserving original attempt
files. They reuse only compatible development passes. The conservative identity
covers authored source, dependencies and hashed environment; declare ignored or
external files/directories with repeatable `run --input PATH`. Declare symlinked
directory targets separately. State must be outside source/input directories or
under `.pytest_cache`; it must not become an input to its own fingerprint.
Per-invocation metadata such as `CODEX_TOOL_CALL_ID` is excluded from that
environment identity; verification configuration remains part of it.
Input changes during or after a run require reassessment rather than automatic
reuse. Genuine failures require diagnosis and fresh verification. Collection/
session errors or unknown shared cleanup require a fresh selected-scope run;
unconfirmed termination refuses automatic follow-up. Earlier runs remain history.

Only serial POSIX control is supported initially. Enabled xdist worker,
distributed and loop-on-fail modes are refused before execution. Combined
development results explicitly cannot certify a release; promotion and hosted
certification retain their complete exact-candidate gates.

### Test diagnostics and timing

The test-resource plugin removes each successful test's owned `tmp_path` only
after setup, call and teardown have all passed. Failures in any phase and
interrupted tests retain their scratch evidence. Session-scoped baselines stay
available for their consumers and final immutability checks. This intentionally
does not use pytest's built-in `failed` retention policy, which can discard
setup/teardown failure evidence. For deliberate local inspection of successful
scratch, disable the plugin with `-p no:pytest_test_resources` (this also disables
the resource-exhaustion stop). Do not share writable clones or use hard links.

After a failed test reports disk-full/quota exhaustion, the plugin probes the
test filesystem with a real temporary write. Only confirmed capacity failure
stops the session, after teardown and failure reporting, with a nonzero exit and
an explicit statement that remaining tests did not run. Simulated errors on a
healthy filesystem do not stop it. No automatic rerun is performed. Native
copy-on-write clones remain preferred; portable copies exclude generated
bytecode, and native clones discard it before use.

Quiet runs keep their normal console output and print a failure-log path once
at startup. Each setup, call, teardown or collection failure is written there
immediately with its traceback and captured output, so an agent can tail the log
and investigate while the remaining tests continue. The default is a separate
file per run under `.pytest_cache/d/failure-logs/`; use
`--failure-log /path/to/failures.log` with pytest to choose a path. Parallel
workers report through the controller's log. These diagnostic files can contain
captured test data; they are local evidence, not release artefacts.
Linux CI retains these synthetic-test failure logs and before/after filesystem
byte/inode diagnostics in a seven-day `linux-test-diagnostics` artifact, including
on failure. `src/scripts/collect_test_diagnostics.py` snapshots at most eight
logs of 256 KiB each plus 64 KiB of resource diagnostics, with a manifest naming
truncation and omitted files. Oversized logs retain their beginning and end;
the original local logs are unchanged. It does not upload vault trees. A capacity failure writing the log
leaves the ordinary console report available instead of masking the test result.

Pytest also reports the 20 slowest setup, call and teardown phases by default.
Use those existing-run measurements before launching another suite for timing.
Installer-source fixtures copy authored inputs per helper invocation, omit bytecode and
the redundant template engine link, and retain independent writable copies.
Keep the template engine link in fixtures that actually use it, such as colour
compilation; this exclusion belongs specifically to installer-source assembly.

Verification is assigned by purpose and execution owner:

| Purpose | Execution owner and command | Coverage and boundary |
|---|---|---|
| Iteration feedback | Contributor: targeted pytest, `make test-parallel`, or `make test-fast` | Useful while editing; parallel or globally slow-excluded runs do not replace the selected serial development gate. |
| Development correctness | Contributor before a dev/feature commit: relevant serial pytest paths, or `make test` for broad/uncertain impact | Apply the selection rubric above, retain relevant slow integration tests and record omitted coverage. |
| Full correctness and regression | Promotion prepare: serial `python -m pytest -q` in the exact candidate checkout; Linux CI: `make test` on the candidate SHA | Collects `tests/` and doctests, including slow proxy and repair regressions; establishes full-suite ordering evidence. Optional semantic and Docker requirements retain their existing environment guards. |
| Staged repository integrity | Pre-commit hook, or contributor after staging: `make precommit-check` | Checks the staged snapshot and branch policy. Development omits only the per-commit version-bump predicate; the other contracts still apply. |
| Changed API and command documentation | Contributor when changing those surfaces: `make lint` | Checks the reusable-script docstring ratchet and supported command schema/façade documentation. |
| Release certification | Hosted CI for each exact `promotion/vX.Y.Z` candidate: Linux test suite, Windows user smoke, Dependency certification | Linux repeats the routine suite on a clean runner. Windows exercises native install and persisted MCP startup/read/upload. The native dependency matrix checks clean base and semantic/model behaviour on macOS, Linux and Windows. All required workflows must pass before finish; dev pushes do not run them. |
| Docker environment acceptance | Contributor when changing Docker-backed Brain Lab behaviour: `make test-brain-lab-docker` | Explicit local opt-in requiring a usable Docker environment. It is not a blanket dev-commit or promotion gate. |

The `slow` marker describes subprocess cost, not release-only ownership. In
particular, `make test-fast` omits ordinary proxy and repair correctness tests;
use it only for feedback during a change. `make test-parallel` preserves suite
membership but cannot establish the serial ordering check.

Run `make lint` when changing Python APIs or command contracts. It composes a
docstring ratchet for reusable scripts with explicit schema and behavioural
documentation checks for the supported `brain_application` façade; internal
command-owner hook counts are deliberately not treated as API quality.

The `Linux test suite` GitHub Actions workflow runs the full `make test` on
`ubuntu-latest` for promotion candidates, pull requests, manual dispatch and
main pushes without passing candidate evidence. Dev pushes do not run it. The suite
must stay host-independent — `tests/conftest.py` pins the timezone and isolates
launcher Python discovery so it passes regardless of what the runner ships.

`make test` also runs the deterministic checkout-level repository contracts.
The pre-commit hook reruns those fast predicates against staged content so a
partially staged commit cannot bypass them.

The `Windows user smoke` GitHub Actions workflow runs
`tests/test_windows_user_smoke.py` and
`tests/application/test_mcp_stable_bootstrap.py` on `windows-latest`. It protects
the native Windows installer and persisted MCP startup/read/upload paths without
making the full suite a Windows contributor gate.

After pushing, complete the [post-push CI check](standards/agent-workflow.md#post-push-ci-check)
for the exact pushed commit, including Linux, Windows and dependency certification.
Follow failures through to fixes and verified replacement runs, or report an
explicit blocker. Do not treat local success or a pending/missing CI run as
completion, and do not deploy or propagate the candidate until that gate passes.

If you touch semantic retrieval, embeddings, or the evaluation harness, also
install the pinned optional repo-local dependencies first:

```bash
make install-semantic
```

This target only extends the repo's `.venv` with the optional semantic stack.
It does not enable semantic retrieval inside a Brain vault; the user-facing
vault flow remains `python3 .brain-core/scripts/configure.py semantic --enable`.

If you change artefact-library definitions or template-vault defaults, also run:

```bash
make sync-template-check         # verifies template-vault is truly in sync
make sync-template               # force-syncs _Config + .brain/tracking.json, then recompiles
```

`make test` now enforces the clean-state invariant through
`TestTemplateVaultSync::test_no_drift`, but `make sync-template-check` gives a
faster failure mode while you are iterating.

## AGENTS.md vs AGENTS.local.md

`AGENTS.md` is checked in and universal — it applies to every contributor on every machine. Keep it lean: project identity, pre-commit canary, pointer to local overrides.

`AGENTS.local.md` is gitignored and machine-specific. It holds:

- **Workspace paths** — vault locations, related repo paths
- **Workflow triggers that depend on the local environment** — e.g. post-core-commit canary (only relevant if a vault is co-located), deploy steps for a local staging environment
- **Machine-specific tool config** — local CLI paths, env vars, capability flags

**Rule of thumb:** if the instruction only makes sense when a specific path or local resource exists, it goes in `AGENTS.local.md`. If it applies to anyone working on the repo, it goes in `AGENTS.md` or `docs/`.

## Contributor Skills

Contributor skills are Claude Code commands that help with brain-core development. They live in `.claude/commands/` — checked into git, so anyone who clones the repo gets them automatically.

To add a contributor skill, create `.claude/commands/{name}.md` with a `description` field in the frontmatter. Claude Code discovers commands from their description and makes them available as `/command-name`.

These are distinct from user skills (`_Config/Skills/` in vaults), which teach agents how to use vault tools. User skills ship via the template vault and are documented in `src/brain-core/plugins.md`; repo-level plugin authoring is documented in `docs/contributor/plugins.md`.

**Example `AGENTS.local.md`:**

```markdown
# Local Overrides

## Vault Path

My vault: `/path/to/my/vault/`

## After Committing to Brain-Core

After committing brain-core changes in this repo, follow `.canaries/post-core-commit.local.md` to propagate and update vault documentation.
```

## Repository Structure

```
obsidian-brain/
├── src/
│   └── brain-core/              # source of truth for shipped `.brain-core/` files and tooling
│       ├── VERSION              # brain-core version
│       ├── index.md             # bootstrap entry point; routes to normal vs degraded paths
│       ├── session-core.md      # static authored source for canonical bootstrap content
│       ├── guide.md             # quick-start guide (ships into vaults)
│       ├── artefact-library/    # ready-to-install type definitions
│       ├── md-bootstrap.md      # authored Markdown fallback; no tools or generated assets required
│       ├── standards/extending/  # how to extend the vault: types, memories, triggers, principles
│       ├── triggers.md          # workflow trigger system
│       ├── colours.md           # folder colour system design
│       ├── plugins.md           # shipped plugin overview and vault-side plugin workflow
│       ├── scripts/             # brain-core tooling and vault-operation scripts
│       └── mcp/                 # MCP server and tool surface
├── src/scripts/                 # repo-maintenance helpers (contract checks, template-vault sync)
├── tests/                       # test suite (make test)
├── docs/
│   ├── contributor/             # contributor-facing product docs and workflow guidance
│   │   ├── agents.md            # contributor workflow guidance for agents
│   │   ├── plugins.md           # writing and packaging plugin integrations
│   │   └── specification.md     # design rationale and structural decisions
│   ├── standards/               # shared contributor standards used across docs and workflow
│   ├── user/                    # user-facing docs (getting-started, workflows, system-guide, template-library, plugins, reference)
│   ├── functional/              # functional specs (mcp-tools, scripts, config)
│   ├── architecture/            # architectural docs (overview, bounded-contexts, documentation-philosophy, decisions/, security)
│   ├── CHANGELOG.md             # changelog index
│   ├── changelog/              # per-version and per-release changelog files
│   ├── CONTRIBUTING.md          # contributor guide and maintenance rules
│   └── README.md                # documentation router
├── template-vault/              # starter vault; copy to create a new Brain
└── README.md
```


### Published release identity

Publication plans main and the permanent version tag for every new release on the selected ledger range, validates each exact commit's required CI, then pushes all refs atomically with expected-ref guards. Matching existing tags are idempotent; conflicting identities refuse without overwriting tags. An uncertain push is recovered by observing exact main/tag refs before candidate cleanup. Already-published main still checks owned missing/conflicting tags. Historic untagged releases are not automatically backfilled. CLI full-support metadata is stamped from the canonical version contract by release preparation; the floor is always a concrete version and never decreases.
