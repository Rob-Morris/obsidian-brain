# Remote Brains

The CLI and generic `brain mcp serve` launcher can connect to an explicitly
installed remote Brain profile without a selected local vault. The client uses
the installed CLI's verified managed runtime. Normal startup never installs
packages, downloads server code or falls back to a local Brain.

This client foundation supports Brain-local application commands. CLI-only
application commands retain their CLI ceiling; MCP receives its granular tool
surface through the same connection implementation. Caller-local and mixed
workflows, remote `session run` supervision and general launcher administration
forwarding are not implemented. Generated-CA Linux hosting is implemented below;
native Ubuntu acceptance, additional connection methods and release certification
have separate gates.

## Import and check

Obtain the public profile and its complete fingerprint through a trusted channel.
Obtain separate private CLI and MCP credential files from the operator, with the
needed explicit Brain permissions. Tailscale membership or certificate trust is
not a Brain grant. Profiles require HTTPS; a generated CA is scoped to that
profile and does not modify system trust. No insecure fallback is supported.

Choose a fresh canonical UUID for `connection_id` and a machine-local alias for
`brain_id`. Inspect the exact schemas with
`brain command describe connection.import --owner launcher --json` and the
corresponding `connection.check` or `connection.remove` description. Import uses
absolute source paths and an independently confirmed complete profile fingerprint:

```text
brain connection import --request-json '{"connection_id":"<uuid>","brain_id":"remote","profile_file":"/absolute/profile.json","expected_fingerprint":"sha256:<complete-profile-hash>","cli_credential_file":"/absolute/private/cli.json","mcp_credential_file":"/absolute/private/mcp.json"}' --json
brain connection check --request-json '{"connection_id":"<uuid>"}' --json
brain connection check --request-json '{"connection_id":"<uuid>","authenticated_surface":"cli","verify_no_grant_denial":true}' --json
```

Credential inputs are optional and installed separately by surface. Their files
and parent directory must already be private. Import does not contact the server
or create grants. It refuses different trust or credentials at an occupied
identity; an identical explicit retry is idempotent. Partial or uncertain
publication requires inspection and retry of the same UUID. Set
`provision_runtime: true` only for an explicit managed-runtime installation;
ordinary import/startup does not provision implicitly.

Default check validates actual TLS and the expected service UUID without loading
a credential. Authenticated check additionally verifies a permitted read. The
optional denial probe narrows only its fresh owner's read authorisation and
requires an actual refusal; it requests no grant. It reports real owner closure
and records its private recovery metadata. Trust, endpoint-name and expiry errors
have fixed diagnostics when the TLS backend provides a structured cause;
unclassified errors remain explicit. A parsed profile or installed-file listing
does not certify remote health.

Import, removal and remote default changes currently refuse managed-approval
state that lacks remote-aware reconciliation. They preserve existing policy;
they do not silently replace it. Host application permissions remain independent
of native client approval policy.

## Select and recover

Use `--brain remote`, an existing workspace binding to that alias, or an explicitly
selected default (`brain set-default --request-json '{"brain_id":"remote"}'`).
`--vault` and `BRAIN_VAULT_ROOT` remain filesystem paths. A stale explicit
connection stops at its original selection boundary. Generic MCP startup uses
workspace/default resolution and pins the chosen installed profile through its
managed handoff; it does not start a local-vault proxy for remote connections.

Known commands use installed contracts without requiring discovery or
`session.start` permission first. CLI stderr returns a proof-free private owner
and intent selector. Preserve those selectors and the private recovery files:

```text
brain --brain remote invocation read --connection-owner <owner-record-uuid> --connection-intent <intent-uuid> --json
brain --brain remote result read --connection-owner <owner-record-uuid> --request-json '{"invocation_id":"<accepted-invocation-id>"}' --json
```

The first form is a read-only STATUS lookup, not a replay of the business call.
It requires both selectors and no business payload or operation controls. The
second selects the recorded result holder through a fresh CLI owner; it does not
restore old consent. Local `--operator-key` and `--result-session-file` are not
remote credential selectors. Unknown acceptance, a missing receipt or unavailable
output never proves that work had no effects. Resolve uncertainty before deciding
on a new business invocation. MCP also reconciles an unresolved attempt through
one permitted STATUS lookup and sends no new business call during that lookup.

A client can exit without confirming remote owner closure. Inspect its current
own-principal owners and choose the intended owner; another idle owner may still
belong to a live client. Use the native preview revision to revoke that owner:

```text
brain remote owner list --request-json '{"connection_id":"<uuid>"}' --json
brain remote owner revoke --request-json '{"connection_id":"<uuid>","owner_id":"<owner-id>"}' --dry-run --json
brain remote owner revoke --request-json '{"connection_id":"<uuid>","owner_id":"<owner-id>","expected_revision":"<preview-revision>"}' --json
```

Revocation stops admission and drains accepted work. A `draining` result requires
further inspection; it does not mean that work stopped. Keep recovery records and
resolve unknown outcomes before deciding on another business invocation.

## Remove

`brain connection remove --request-json '{"connection_id":"<uuid>"}' --json`
uses current CLI authority to close positively identified recorded owners before
removing exact local profile, alias/default and credential slots. Missing CLI
authority, unmatched principal-wide owners, pending openings, draining work or
unconfirmed cleanup prevents completion. Unmatched owners may belong to another
installation; they are never automatically reclaimed.

Recovery evidence, unknown files and unrelated installations remain. Removal does
not revoke the server credential or kill client processes. An already-absent
result is a no-effect observation, not a fresh proof of remote owner closure.

## Host a generated-CA Brain on Linux

Use patched Ubuntu, Python 3.12 or newer, an installed local Brain and its verified
managed runtime. Select an existing non-root service account with actual access
to that Brain, its private home and explicit XDG directories. Setup runs as that
account; it does not create users, change ownership recursively or open a firewall.
Choose an unprivileged port and a reachable HTTPS endpoint with explicitly
confirmed DNS names or IP addresses. Generated trust stays scoped to this Brain;
there is no plaintext fallback or automatic Tailscale installation.
Systemd requires an executable path without quotes or backslashes and a Brain
directory whose name does not end in a space; setup refuses these paths before
preparing service state.

Enable the active network manager's wait-online provider for the chosen interface
and address. The managed unit pulls in and orders after `network-online.target`
because binding an explicit address requires network configuration to finish.
This is a boot readiness check; it does not monitor connectivity or adopt changed
addresses. See the [systemd network-online guidance](https://www.freedesktop.org/software/systemd/man/255/systemd.special.html#network-online.target).

Inspect the current request contracts before preparing the installation:

```text
brain command describe remote.setup --owner launcher --json
brain command describe remote-credential.issue --owner launcher --json
brain command describe remote.remove --owner launcher --json
```

Use `brain --brain <local-alias> remote setup --request-json '<request>' --dry-run
--json` for a native preview. Apply the same request with `expected_revision` from
that preview and without `--dry-run`. Setup modes are explicit:

- `bootstrap` registers a strong administrator key only for an empty operator
  registry, publishing the private key file before registration. Existing
  registrations are never taken over. Subsequent administration requires the
  current administrator's private `operator_key_file`.
- `new` prepares generated authority, private host state, public `profile.json`
  and an owned system-unit template. Retain the preview's `resource_id` for apply.
  `prepared` means preparation completed; the service is not yet running.
- `unit` prepares one exact `install`, `enable`, `start`, `stop` or `remove` action.
  It returns a private preview packet and, when `system_distribution` names a
  verified protected installation, the fixed privileged entry argv. It performs
  no automatic elevation. Run that entry directly as root with private stdin,
  preview first, then apply with its root preview revision. Ordinary `brain`
  startup is not the privileged execution path. The protected system distribution
  and interpreter must already be installed; setup does not install them.
- `readiness` uses an explicit installed `connection_id` matching this host and a
  separate issued CLI credential. It reports `remote-ready` only after actual
  TLS/resource, permitted read, intentional no-grant denial and owner closure
  checks all pass. Installing, enabling or submitting startup alone is insufficient.
- `renew` stages an immutable leaf pair; `select` chooses a verified candidate
  only after actual service drain. `reconcile` explicitly quarantines abandoned
  managed-generation state only after proving its original process and recursive
  cgroup have stopped. Unverified or unknown state is preserved and refused.

Issue separate CLI and MCP credentials with `brain remote credential issue`,
using its native preview/revision path and private output files. The operator
must already exist with explicit permissions; credential issue adds no grant.
Import the exported profile and issued CLI credential on the service account
using `connection import` before the readiness step. Export only the public
profile and each intended recipient's private credential through trusted channels.
Keep administrator keys, authority keys and recovery state private. Revoke an
individual credential with `brain remote credential revoke`; this blocks new
authentication without pretending that accepted work has stopped.

`brain remote check` inspects configured host state and certificate metadata; it
does not substitute for the network readiness gate. `brain remote owner list`
and `brain remote owner revoke` use an installed CLI connection and current
owner/admin authority. Revocation stops new owner admission and reports actual
drain state. `brain remote serve --state /absolute/private/state` is the managed
service entry and retains the actual host PID through runtime handoff.

Stop the owned service explicitly before `brain remote remove`. Removal prepares
the same narrow privileged preview/apply workflow and refuses undrained or
unverified generations. It retains Brain content, private host data, credentials,
authority keys, journal, recovery and unrelated files. Partial administration
preserves inspectable state and requires a fresh preview; never infer no effects
from an interrupted response or a missing receipt.
