# DEVOPS-CON-17 · Atlas dispatch rehearsal

Run from the DCT checkout with the pilot dependencies installed.

```sh
.venv/bin/python -m pytest -q -o addopts='' tests/test_dispatch.py
```

The tests use the real local intake API and a simulated Atlas endpoint.
No worker, route, credentials or persistent scheduler are installed.

## Contract

- Use a private, trusted pilot directory. The operator and independent verifier
  sign separate records. The planner must enqueue the exact candidate before
  `dispatch(directory, task, transport)` can submit it. The dispatcher rechecks
  the signed snapshots, registered planner, unclaimed queue row, scope, prior
  evidence, expiry and stop controls before submitting. DCT intake stays queued
  in this isolated experiment. Never attach the normal DCT worker to this DB.
- The trusted host supplies `Atlas(run, route, max_seconds)`. The callback
  receives an argument list and stdin bytes and returns the decoded JSON object
  even on a refusal. It must bound I/O and preserve caller identity. Commands
  are fixed to the reviewed `codex-job` client. Prompts travel via stdin.
  The route label and time limit are trusted capabilities supplied by the host,
  never task input. The [commissioning bridge](COMMISSION.md) supplies a fixed SSH client.
- Only `dct-review@atlas-xxl` is accepted. The ChatGPT route cannot be used. Atlas enforces 900 seconds. The original 300-second
  candidates are refused. Only a separately signed 1,800-second objective
  admits two 900-second checks. No existing grant gains more time.
  The CLI has no per-request timeout field. A standing route requires an
  authorised commissioner and a verified server-enforced limit. A shorter
  client timeout cannot enforce the job budget.
- `dispatch.sqlite3` persists the exact request and a deterministic request ID.
  The request contains the commit and may contain prior findings. Protect it
  with the same access and retention rules as the evidence. The adapter holds
  `dispatch.lock` across the call. A busy refusal permits a later identical
  retry after all controls are checked again. No automatic retry loop is run.
- If the response is lost, use `poll(directory, task_key, transport)`. A new
  dispatch of the same task also queries the existing request. Unknown outcomes
  stay held for reconciliation, including a crash between committing the intent
  and sending it. Never delete the ledger to force a retry. A stop requested
  during transport may race the remote start. `cancel` records the local stop
  and checks the remote status again after requesting cancellation. Only a
  terminal remote response establishes that the job ended.
- `result` checks the original request digest, IDs, revision and terminal
  response. An independent verifier must inspect the actual evidence and sign
  the updated history before the guidance check can be admitted. The adapter
  never sets a Fluxion status or declares a criterion satisfied.

The protocol follows `infrastructure/hosts/codex-job` at `dafd362`, including
lookup by request ID, response identity fields and canonical request bytes.
Do not enable dispatch on a shared API until every execution path is gated.
