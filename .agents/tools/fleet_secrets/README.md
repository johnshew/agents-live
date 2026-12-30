# Fleet Secrets Distribution & Sender Verification

`tools/fleet_secrets/fleet_secrets.py` distributes fleet secrets (starting with `AGENT_BUS_WEBHOOK_KEY` and `AGENT_BUS_KEY_FILE`) as **encrypted, Ed25519-signed bundles committed to Git**, and provides **per-machine Ed25519 sender verification** for bus and webhook messages.

## Repository Boundary

- **This repository (`agent-standards`)** holds only the generic tooling (`tools/fleet_secrets/fleet_secrets.py`), documentation, and unit tests. Never commit real host public keys or secret bundles here.
- **Private domain repositories** (for example `<private-personal-repo>` for personal/fleet bus and webhook secrets, or `<private-work-repo>` for work-scoped secrets) hold each domain's public-key registry (`secrets/hosts/<host_id>.json`) and encrypted bundle (`secrets/fleet.bundle.json`).

## Cryptographic Design

- **Per-machine identity**: Each host generates an **X25519** keypair (for key agreement / DEK wrapping) and an **Ed25519** keypair (for bundle and message signing).
- **OS-native private-key protection** (private keys are never written in plaintext or passed on command lines):
  - **Windows**: Windows DPAPI (`System.Security.Cryptography.ProtectedData`, `CurrentUser` scope) at `%USERPROFILE%\.config\agent-secrets\host-identity.dpapi` with user-only `icacls` ACLs.
  - **macOS**: macOS Keychain via `security -i` (stdin mode, never CLI args).
  - **WSL**: Host Windows DPAPI interop via `powershell.exe` at `~/.config/agent-secrets/host-identity.dpapi` (`chmod 600`).
  - **Linux**: `systemd-creds` (`--user`) when available, falling back to `chmod 600` at `~/.config/agent-secrets/host-identity.secret`.
- **Bundle & per-entry encryption and authentication**:
  - Each secret is encrypted with **AES-256-GCM** using a fresh random 256-bit DEK and AAD bound to `(secret_name, sealed_by)`.
  - The DEK is wrapped per authorized recipient host using ephemeral **X25519 + HKDF-SHA256 + AES-256-GCM**.
  - **Per-entry Ed25519 signatures & monotonic `entry_version`**: Every secret entry carries its own signer metadata (`sealed_by`, `sealed_by_ed25519_fp`, `sealed_at`), a signed monotonically increasing integer `entry_version`, and an Ed25519 `signature`, in addition to the outer bundle signature. Resealing a bundle preserves untouched entries' original signer metadata and signatures verbatim.
  - **Per-secret signer limits, receiver-side ownership & no-pin fail-safe**:
    - **Outer bundle signing** (`fleet.bundle.json`) requires the `sealer` or `admin` role in both `--seal` and receiver verification (`--sync`, `--verify`, `--doctor`).
    - `AGENT_BUS_*` secrets and `FLEET_HOST_ALIAS` are restricted strictly to hosts with the `sealer` or `admin` role.
    - Other `FLEET_*` peer secret entries may carry a per-entry signature from any registered host **only when the CA-signed registry is enforced (pinned CA root + verified manifest)** inside a `sealer`/`admin`-signed outer bundle. When no CA pin is configured, the legacy `sealer`/`admin` role requirement remains enforced for all entries.
    - **Receiver-side ownership enforcement**: During `--sync` and `--verify --bundle`, receivers check `(owner_host_id, last_entry_version)` per secret. Any replacement or silent omission/deletion of an owned secret is rejected unless signed by its recorded owner or explicitly removed/superseded by a `sealer`/`admin`-signed tombstone (`deleted: true`, `entry_version = prev + 1`).
  - **Logical-scope monotonic anti-rollback & bounded versions**: Signed registry manifests carry `manifest_version`, bundles carry `bundle_version`, and every entry carries `entry_version`, all bounded to `1 <= v <= 1_000_000_000` (with non-sealer per-entry updates after first sight capped to `+100` per sync; a host more than 100 updates behind on a non-sealer entry requires a `sealer`/`admin` reseal). Consumers persist last-seen versions and owners during `--sync` in `~/.config/agent-secrets/version-state.json` (user-only ACL / `0600`) keyed by **logical scope** (the pinned CA root pubkey fingerprint, or registry key digest when unpinned — never the raw filesystem path, so copying an older bundle to another path cannot bypass rollback checks). `--verify` and `verify-registry` are strictly read-only and never mutate `version-state.json`. Old entries spliced into a higher-numbered bundle are rejected by `entry_version < last_entry_version`, while honest hosts that miss intermediate merges catch up cleanly.
  - Managed secret names must start with `AGENT_BUS_` or `FLEET_` (dangerous OS/runtime variables such as `PATH`, `LD_*`, `DYLD_*`, `PYTHON*`, `NODE_OPTIONS`, `FLEET_SECRETS_CA_*`, etc. and multi-line env values are explicitly rejected).

## Prerequisites

- Python 3.11+ with `cryptography>=42.0` (or run via [`uv`](https://docs.astral.sh/uv/) using the script's inline PEP 723 metadata: `uv run tools/fleet_secrets/fleet_secrets.py ...`).

## Signed registry and onboarding

Use a trusted checkout of the private registry. Initialize `ca-host` once with
`--init-host --host-id ca-host --registry secrets/hosts` if it has no identity.
Independently distribute its host ID and full `ed25519_pub` (unpadded base64url)
to **every** consumer, including CI. Never derive the pin from an untrusted checkout.
Use `--ca-host-id` and `--ca-pubkey` or set these environment variables:

```bash
export FLEET_SECRETS_CA_HOST_ID=ca-host
export FLEET_SECRETS_CA_PUBKEY='<independently supplied public key>'
fleet() { uv run tools/fleet_secrets/fleet_secrets.py "$@"; }

# CA only: review added/changed/removed hosts before signing (pass --yes for non-interactive runs).
fleet sign-registry --registry secrets/hosts
fleet verify-registry --registry secrets/hosts

# CA recovery if registry manifest was lost: pick --version above hosts' last-seen manifest_version.
fleet sign-registry --registry secrets/hosts --version 10 --yes

# New host: initialize locally, without writing to the shared registry.
fleet --init-host --host-id host-b
fleet register-request --registry secrets/hosts > request.json

# CA: confirm host ID and the Ed25519 fingerprint from init over a trusted channel.
fleet approve-host --registry secrets/hosts --input request.json \
  --host-id host-b --fingerprint '<verified fingerprint>' --roles webhook
fleet verify-registry --registry secrets/hosts
```

Send the encrypted request by any transport. It contains the applicant's signed
public record encrypted to the CA's authenticated X25519 key. Approval verifies
the existing registry, refuses replacement, and uses only CA-assigned roles.
The CA operator submits the new record and `secrets/fleet.registry.json` (or `secrets/registry.manifest.json`) together
in a private PR. Require `verify-registry` before merging and on each consumer.
The manifest signs the complete set of host IDs, SHA-256 digests of canonical
JSON records, and a monotonically increasing `manifest_version`. For a custom
`--manifest` outside the hosts directory, pass that path consistently. Whenever
any host record in `secrets/hosts/` is added, removed, or modified, the CA host
must run `sign-registry` in the same commit/PR so pinned consumers never see an
unsigned or stale registry snapshot.

With no pins and no manifest (`fleet.registry.json` / `registry.manifest.json`),
legacy registry reads still work with strict `sealer`/`admin`-only signing.
Whenever **either** CA pin (`FLEET_SECRETS_CA_HOST_ID` or `FLEET_SECRETS_CA_PUBKEY`),
a manifest file, or `--require-signed-registry` is present, verification fails
closed and never falls back to unsigned `hosts/*.json` records. Any wrapper or
daemon runner that filters environment variables **must** explicitly allowlist
`FLEET_SECRETS_CA_HOST_ID` and `FLEET_SECRETS_CA_PUBKEY` (and pass
`--require-signed-registry` in production/CI). Reserve `FLEET_SECRETS_CA_*` for
local configuration, not managed secrets.

## Point-to-point pubsub

With the signed registry and pins above, transport only the compact JSON
exchange and message envelopes. No broker library or Git change is required.

```bash
# host-a
fleet session-init --registry secrets/hosts --to-host host-b --ttl 900 > exchange.json
# host-b
fleet session-accept --registry secrets/hosts --input exchange.json
# Either endpoint: use the session_id from the exchange or acceptance.
fleet session-seal --registry secrets/hosts --session-id "$id" --input payload.bin > message.json
# Other endpoint: stdout is the original binary plaintext; use a protected sink.
umask 077
fleet session-open --registry secrets/hosts --input message.json > received.bin
```

`--input` defaults to stdin. The API is `Sessions(identity, registry_dir,
RegistryTrust(ca_host_id, ca_pubkey), state_dir)` with `session_init`,
`session_accept`, `session_seal` and `session_open`. Recreate it on registry updates.
The initiator signs an ephemeral X25519/HKDF/AES-GCM exchange carrying a random
256-bit key. Both endpoints need synchronized clocks. TTL is 1–86400 seconds
(default 3600); repeat initialization for a new ID and key. Old sessions remain
usable until expiry, and expired rows are purged on subsequent cache access.

AES-256-GCM authenticates the session ID, sender, recipient, random nonce and
per-direction sequence. Sequence gaps are allowed; duplicates and late messages
are rejected. SQLite transactions preserve counters across processes and reject
duplicate exchanges. Keep one local cache per identity under `--state-dir`;
never copy, reset or roll it back during a session. Windows and WSL protect keys
with CurrentUser DPAPI; POSIX uses a private directory and mode 0600 database.
Only the exchange is signed; symmetric messages authenticate a shared key,
not a third-party-verifiable author.

## Quickstart Workflow

Assume `<private-repo>` is your domain's private repository with `secrets/hosts/` (host public-key registry) and `secrets/fleet.bundle.json` (encrypted bundle).

### 1. Initialize each host (`--init-host`, legacy unsigned rollout only)

Run once per machine (`host-a`, `host-b`, `devbox-1`, etc.), then commit and push `<private-repo>/secrets/hosts/<host_id>.json`:

```bash
# On host-a
uv run tools/fleet_secrets/fleet_secrets.py --init-host \
  --host-id host-a \
  --roles board,webhook,sms-relay \
  --registry <private-repo>/secrets/hosts

# On host-b (e.g., secondary workstation)
uv run tools/fleet_secrets/fleet_secrets.py --init-host \
  --host-id host-b \
  --roles board,webhook \
  --registry <private-repo>/secrets/hosts

# On devbox-1 (e.g., remote Dev Box)
uv run tools/fleet_secrets/fleet_secrets.py --init-host \
  --host-id devbox-1 \
  --roles board,webhook \
  --registry <private-repo>/secrets/hosts
```

Commit and push each new `secrets/hosts/<host_id>.json` file in `<private-repo>`, and `git pull` on the sealing host so its registry has all recipient public keys.

### 2. Seal secrets into the bundle (`--seal`)

On a host that already holds the secret (e.g., `host-a`), seal it for authorized roles or specific host IDs, then commit and push `<private-repo>/secrets/fleet.bundle.json`:

```bash
# Seal AGENT_BUS_WEBHOOK_KEY from existing local environment for all hosts with role "webhook"
uv run tools/fleet_secrets/fleet_secrets.py --seal \
  --name AGENT_BUS_WEBHOOK_KEY \
  --from-env AGENT_BUS_WEBHOOK_KEY \
  --roles webhook \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json

# Seal AGENT_BUS_KEY_FILE (reads the key file contents when --from-env AGENT_BUS_KEY_FILE is set)
uv run tools/fleet_secrets/fleet_secrets.py --seal \
  --name AGENT_BUS_KEY_FILE \
  --from-env AGENT_BUS_KEY_FILE \
  --roles board \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json

# Or seal interactively (prompted via getpass) or via stdin for specific hosts
uv run tools/fleet_secrets/fleet_secrets.py --seal \
  --name AGENT_BUS_WEBHOOK_KEY \
  --hosts host-a,devbox-1 \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json
```

### 3. Sync secrets on any authorized host (`--sync`)

Pull `<private-repo>` on the target host (e.g., `devbox-1`), preview with `--dry-run`, then sync:

```bash
git -C <private-repo> pull

# Preview changes without modifying local files or environment
uv run tools/fleet_secrets/fleet_secrets.py --sync \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json \
  --dry-run

# Apply synced secrets (displays each change's signer, roles, and entry_version BEFORE prompting; pass --yes to skip prompt)
uv run tools/fleet_secrets/fleet_secrets.py --sync \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json \
  --require-signed-registry
```

Before prompting (`Apply N secret change(s)? [y/N]:`) or applying any change, `--sync` prints `[change] <NAME>: signer=<host_id> roles=<roles> entry_version=<V> target=<target>` (or `[remove]` for a `sealer`/`admin`-signed tombstone) and checks `manifest_version`, `bundle_version`, per-entry `entry_version`, and recorded secret ownership against `~/.config/agent-secrets/version-state.json`. Pass `--yes` for non-interactive scripts/daemons. You can also verify a bundle and its anti-rollback/ownership state without applying targets via `--verify --registry <dir> --bundle <file> --require-signed-registry`.

### Recovery & Legacy Bundle Migration (`remove-secret`, `--drop-revoked`, `--upgrade-legacy`)

- **Removing a secret or recovering from a retired/re-keyed host** (`sealer`/`admin` only):
  ```bash
  # Write a sealer-signed tombstone (entry_version = prev + 1) so receivers drop the secret and clear ownership
  uv run tools/fleet_secrets/fleet_secrets.py remove-secret \
    --name FLEET_OLD_PEER_SECRET \
    --registry <private-repo>/secrets/hosts \
    --bundle <private-repo>/secrets/fleet.bundle.json

  # Or reseal while automatically tombstoning any entries whose prior signers were retired or re-keyed
  uv run tools/fleet_secrets/fleet_secrets.py --seal --drop-revoked \
    --registry <private-repo>/secrets/hosts \
    --bundle <private-repo>/secrets/fleet.bundle.json
  ```
- **Upgrading a pre-hardening legacy bundle** (`sealer`/`admin` only; unconditionally verifies that the legacy outer bundle was signed by a registered `sealer`/`admin` and cannot be combined with `--drop-revoked`):
  ```bash
  # Upgrade an existing sealer-signed bundle lacking per-entry signatures / entry_version in place
  uv run tools/fleet_secrets/fleet_secrets.py --seal --upgrade-legacy \
    --registry <private-repo>/secrets/hosts \
    --bundle <private-repo>/secrets/fleet.bundle.json
  ```

### Known Operational Limits

- **First-use trust on a brand-new host**: Local anti-rollback and secret-ownership memory (`version-state.json`) begins on a host's first `--sync`. Bootstrap a new host from a trusted, up-to-date checkout with pinned `FLEET_SECRETS_CA_HOST_ID` and `FLEET_SECRETS_CA_PUBKEY`.
- **One version memory per CA root**: Rollback state is keyed by the logical CA root pubkey fingerprint (not filesystem path). Keep additional peer secrets as entries inside the main bundle for that CA root, or use a distinct CA root for separate bundle lifecycles.
- **Outer bundle signing is `sealer`/`admin`-only**: Only hosts with role `sealer` or `admin` can sign or update the outer bundle (there is no separate peer `contribute` command yet).
- **Old-tool reseal recovery**: If an older tool version reseals a hardened bundle, restore the last verified bundle from git history rather than running `--upgrade-legacy`.
- **Equal version on `sealer`/`admin` re-seals**: Anti-rollback strictly rejects versions `<` last seen; an equal version with different content is accepted for `sealer`/`admin` re-seals.
- **Operator commands do not consult receiver `version-state.json`**: `--seal`, `remove-secret`, and `approve-host` operate directly on the bundle/manifest files rather than local receiver `version-state.json`.
- **Empty pin env vars count as no pin**: Setting `FLEET_SECRETS_CA_HOST_ID=""` or `FLEET_SECRETS_CA_PUBKEY=""` is treated as unset; pass `--require-signed-registry` in production/CI to fail closed even if env vars are stripped or empty.
- **Non-sealer `+100` step cap after first sight**: First sight of a secret accepts any valid `1 <= entry_version <= 1_000_000_000`; subsequent non-sealer updates are capped at `+100` per sync (a host more than 100 updates behind on a non-sealer entry requires a `sealer`/`admin` reseal).
- **Non-interactive `--json` sync**: Running `--sync --json` applies verified changes non-interactively without a confirmation prompt (intended for scripts/automation); use interactive `--sync` or `--dry-run` first when manually auditing new signers.
- **Scope of `--drop-revoked`**: During `sealer`/`admin` recovery, `--drop-revoked` unconditionally requires a valid `sealer`/`admin` outer bundle signature (rotate/replace any retiring sealer as outer signer *before* removing it from the registry, or restore the last verified bundle from git history) and tombstones *every* entry whose per-entry signature fails verification against the current registry. Review the kept/dropped entry lists before committing and pushing.

Local targets written by `--sync` match `tools/board_watch.py` and `tools/bus/provision_secrets.py`:

| Secret name | Windows target | macOS / WSL / Linux target |
|---|---|---|
| `AGENT_BUS_WEBHOOK_KEY` | Windows User env (`HKEY_CURRENT_USER\Environment`) | `~/.config/agent-bus/fleet.env` (`chmod 600`, `export ...`) |
| `AGENT_BUS_KEY_FILE` | `%USERPROFILE%\.config\agent-bus\bus.key` (`icacls` user-only) + User env `AGENT_BUS_KEY_FILE` | `~/.config/agent-bus/bus.key` (`chmod 600`) + `fleet.env` `AGENT_BUS_KEY_FILE` |
| `AGENT_BUS_TOKEN` (optional) | `%USERPROFILE%\.config\agent-bus\bus.token` + User env `AGENT_BUS_TOKEN` | `~/.config/agent-bus/bus.token` (`chmod 600`) + `fleet.env` `AGENT_BUS_TOKEN` |
| Other env secrets | Windows User env | `~/.config/agent-bus/fleet.env` (`chmod 600`) |

On macOS / WSL / Linux, source `~/.config/agent-bus/fleet.env` in your shell or service environment to export synced variables. On Windows, open a new shell (or restart background daemons such as `board_watch.py` / bus spool) to pick up updated User environment variables.

### 4. Preflight lint & host health (`--doctor`)

Run `--doctor` in host startup or preflight scripts as a strict, deterministic linter (exits `0` only when all checks pass, `1` otherwise; never prints secret values):

```bash
# Human-readable preflight check
uv run tools/fleet_secrets/fleet_secrets.py --doctor \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json

# Strict JSON preflight for startup scripts (with optional max bundle age & custom required secrets)
uv run tools/fleet_secrets/fleet_secrets.py --doctor \
  --registry <private-repo>/secrets/hosts \
  --bundle <private-repo>/secrets/fleet.bundle.json \
  --max-bundle-age-days 90 \
  --require-secret AGENT_BUS_WEBHOOK_KEY \
  --require-secret AGENT_BUS_KEY_FILE \
  --json
```

`--doctor` fails non-zero with deterministic check codes on:
- Missing or unreadable local private key (`MISSING_IDENTITY`, `UNREADABLE_IDENTITY`)
- Missing registry, unregistered host, or public-key mismatch (`MISSING_REGISTRY`, `UNREGISTERED_HOST`, `KEY_MISMATCH`)
- Missing, invalid, or forged encrypted bundle (`MISSING_BUNDLE`, `INVALID_BUNDLE`, `INVALID_BUNDLE_SIGNATURE`)
- Stale encrypted bundle (`STALE_BUNDLE` when older than `--max-bundle-age-days` or wrapped for a rotated host key) or local target drift (`BUNDLE_DRIFT` when local targets lag behind the bundle)
- Missing or empty required secret/env entries (`MISSING_TARGET`)

## Sender Verification (`--sign` / `--verify` & Python API)

Any host can sign bus/webhook payloads with its Ed25519 private key, and receivers can verify sender identity (and optional required roles) against the host registry:

```bash
# Sign a payload on the sender host
uv run tools/fleet_secrets/fleet_secrets.py --sign --input payload.json > payload.sig.json

# Verify on a receiver host
uv run tools/fleet_secrets/fleet_secrets.py --verify \
  --registry <private-repo>/secrets/hosts \
  --input payload.json \
  --sig payload.sig.json \
  --require-role webhook
```

Python helpers for direct integration:

```python
from pathlib import Path
from tools.fleet_secrets.fleet_secrets import (
    load_registry,
    select_key_store,
    sign_payload,
    verify_payload,
)

identity = select_key_store().load()
sig = sign_payload(b"event-body", identity, context="agent-bus-v1")

registry = load_registry(Path("<private-repo>/secrets/hosts"))
sender = verify_payload(
    b"event-body",
    sig,
    registry,
    expected_context="agent-bus-v1",
    required_roles=("webhook",),
)
```
