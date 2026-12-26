# Approved review rehearsal · DEVOPS-CON-14

Follow [runtime setup](RUNTIME.md). Run both tracks together with
`.venv/bin/python -m pytest -o addopts='' tests/test_runtime.py tests/test_objective.py`.
The integration test uses disposable keys, a synthetic approval and a local
ledger. It enqueues a pinned analysis, stops the API and repeats the request.
Expect 409 with the original task ID, the criterion in the stored inputs and
one queued row. A conflicting ID alone is insufficient evidence of equivalence.

## Preview contract

Run `.venv/bin/python -m pilot.objective objective.json grant.json history.json`.
The command reads three local snapshots and prints a candidate or wait state.
It has no Fluxion client and makes no network requests. Use the example in
`tests/test_objective.py::scenario` for an entirely synthetic rehearsal.

- Objective names the Fluxion issue, revision, fixed purpose, two immutable
  commits, total seconds and ordered criteria. The fixed template maps each
  criterion to one 300-second read-only analysis for totals of 600–900.
  A new signed 1,800-second objective selects two 900-second analyses. It accepts no arbitrary
  command, repository, additional dependency or release action.
- The grant names the operator, expiry, revocation state and fingerprint over
  the objective and instructions. This digest detects changes. It cannot
  authenticate a person. Only a trusted reader may supply the grant in a
  future integration. **Never accept these files as live authority.**
- History supplies parent status, outstanding task keys and independently
  verified task key to receipt digest mappings. The reader must check
  provenance, bind receipts to the exact attempt and retain immutable evidence.
  A missing history must never be treated as an empty history.
- Only the first unverified step is proposed. Unknown attempts require
  reconciliation. Both receipts allow parent review, never automatic closure.
  The test for DEVOPS-ASS-3 exercises a synthetic closed-state snapshot only.

## Release gates

At DCT main 1383042, PRs 12, 13, 14, 17 and 18 contain lifecycle fencing
(DEVOPS-CON-10/11), agent authentication (5), Fluxion references (6), patch
output (13) and dependency pins (9). Those merges do not establish deployment
or close those issues. The AetherMux experiment (7) remains separate.
The isolated launcher replaces dependence on a previous scratch environment
for intake only. No worker or recovery daemon is commissioned.

## Signed pilot intake

The launcher accepts only the next planned review on POST /tasks/enqueue.
Other write paths, including MCP, are refused. There is no ungated test
switch. The shared application outside the launcher remains unchanged.

In a private state directory the operator provisions trust.json with the
operator and verifier Ed25519 public keys (raw bytes as hex) and the planner
identity matching a DCT credential. Access to this directory is trusted.
An external writer atomically replaces snapshot.json with the Snapshot
model from authority.py. Operator and verifier sign the exact approval_bytes
and history_bytes respectively. The latter covers the operator signature,
history, timestamp and monotonically increasing per-issue sequence. Signatures
are hex encoded. The private keys belong outside the runtime. The test
provisioner generates synthetic identities. Never install those in production.

Intake and dispatch each verify the approval, caller, distinct verifier,
two-minute history freshness, rollback protection, scope and evidence.
The three-file preview CLI is advisory only. A valid signature proves key
possession, so production also needs a trusted association to the approver,
a source of current revocations and an independent verifier that checks
actual evidence. A missing or expired snapshot blocks new work. Revocation
does not itself stop an already running job. Use the cancellation procedure.

Run all linked tests with
`.venv/bin/python -m pytest -o addopts='' tests/test_{runtime,objective,authority,dispatch,recovery}.py`.
See [dispatch](DISPATCH.md) and [recovery](RECOVERY.md) before rollout.
