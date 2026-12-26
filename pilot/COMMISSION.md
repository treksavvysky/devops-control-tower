# Commissioning the dedicated review bridge

Proposed rollout for DEVOPS-CON-19 and DEVOPS-CON-20. This is a single
bounded review route. Do not attach ordinary workers or start the shared API.
The operator must commission both sides before enabling submissions.

## Provisioning and authority

1. On Codejourney provision a locked non-login service account dct. Use a
   root-owned checkout in /opt/dct, a pinned Python 3.12 environment per
   [runtime setup](RUNTIME.md), private /var/lib/dct owned by dct (0700)
   and /etc/dct owned by root:dct (0750). Keep the checkout and environment
   read-only to dct. Start paused. Use a fresh ledger, never a rehearsal DB.
2. Keep the operator and verifier private Ed25519 keys on separate signing
   systems. Have each owner sign a unique commissioning challenge. Check
   signatures against independently confirmed public keys and record the
   fingerprints, owner and revocation contact. Never derive either from
   a test fixture. Install trust.json and the separately signed snapshot.json
   in /etc/dct as root:dct 0640. For this service path local state cannot
   supply authority. See [signature format](OBJECTIVES.md). The operator
   signs the objective and grant, the verifier binds that signature to
   fresh history with a strictly increasing sequence on any change.
3. Generate a distinct SSH key only for the route. Use /etc/dct/review.key
   readable only by dct and a root-owned /etc/dct/known_hosts entry for
   atlas-xxl verified against the host console. Do not reuse personal keys.
   Install the public key only via the restricted infrastructure rollout in
   hosts/codex-job/dct. Confirm Codejourney uses the allowed Tailscale source.
   Confirm the service clock, the pinned revisions and the active 900-second
   supervisor cap. Use only a separate signed 1,800-second review scope.
4. Use the loopback launcher in pilot.runtime with --state /var/lib/dct,
   a single fresh planner credential matching trust.json, and
   DCT_ALLOWED_REPO_PREFIXES=treksavvysky/. Enqueue only the exact current
   candidate. Do not publish the listener. Stop the launcher after intake.
   No other service should claim these rows. Authenticated intake remains
   queued while the dispatch ledger records the actual execution.

## Canary

Run from /opt/dct as dct with a clean environment. Remove the pause only
after independently checking both sides, current evidence and the rollback
route. The signed verifier feed must be live. A stale snapshot blocks intake.

- Run `.venv/bin/python -m pilot.commission proposal`. Independently compare
  the canonical request, SHA256, request UUID and expiry to the approved
  task. Only an authorised Atlas operator installs the reviewed entry in
  /etc/codex-job/dct-requests.json. A proposal cannot approve itself.
- Run `.venv/bin/python -m pilot.commission dispatch` once. A missing reply
  requires `status TASK_KEY` via the same module. Confirm a single job ID.
  A lost response must never be handled by clearing state or minting a new ID.
- Use `observe TASK_KEY ...` once per minute for the complete active set.
  Do not send task contents to the observer. Use `result TASK_KEY` only in
  a protected session. The independent verifier reviews evidence before
  issuing a fresh history. No unattended scheduler is enabled by these steps.
- Revoke by pausing locally and removing the Atlas allowlist entry. Publish
  newer signed revoked history and invalidate the planner credential when
  needed. A running job needs `cancel TASK_KEY` and confirmed terminal status.
  Retain status access until every outcome is reconciled. If key ownership
  changes, stop both sides and rotate the pinned trust and credentials.
- To roll back, preserve the paused state and protected evidence, stop the
  launcher, remove the dedicated Atlas access per the infrastructure runbook
  and disable only the new service credentials. Leave ChatGPT and its socket
  unchanged. See [recovery](RECOVERY.md) before operating on backups.
