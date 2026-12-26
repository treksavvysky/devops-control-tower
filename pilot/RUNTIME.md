# Restartable DCT intake rehearsal (DEVOPS-CON-15)

Run from the checkout root on macOS or Linux. Use a dedicated checkout at the
same revision for both starts. This exercises the real API with a private
SQLite ledger. No worker, model broker, deployment or Fluxion client is started.
Never point a worker at this rehearsal. By default only the exact next review from the
local snapshot can enter. See [the contract](OBJECTIVES.md). This is a
test environment under one trusted operating system user.

## Set up and verify

```sh
uv venv --python 3.12
uv pip install -c constraints/ci-py312.txt -r requirements-dev.txt -e .
uv pip check
.venv/bin/python -m pytest -q tests/test_runtime.py
```

The tests use disposable credentials, ports and state. An unknown caller and
the parent process's shared key must both get 401. An authenticated task
must survive SIGTERM and restart with the same task ID and trace ID. Duplicate
intake returns 409 with a single queued row. A second owner must be refused.

## Run manually

The default gate reads `snapshot.json` in the private state directory on
each submission. It contains the three objects `objective`, `grant` and
`history` described in the contract. Without it, writes are refused.
The explicit `--intake-test-only` flag starts a generic ungated DCT API
for testing authentication and persistence alone. Never use that flag
with real work. Always use a separate empty state directory for that test.

Use a new private directory outside the checkout. Retain the directory to
replay the same ledger. Use only fresh pilot credentials, never a live key.

```sh
export DCT_AGENT_KEYS="$(.venv/bin/python -c 'import json,secrets; print(json.dumps({"Tester@pytest":secrets.token_urlsafe()}))')"
export DCT_ALLOWED_REPO_PREFIXES=treksavvysky/
.venv/bin/python -m pilot.runtime --state ../dct-rehearsal --port 8765
```

From another shell, check liveness with
`curl --noproxy '*' -fsS http://127.0.0.1:8765/health`.
Stop with Ctrl-C or SIGTERM and confirm that the port is closed. Re-run the
last command to resume. Unset both variables after stopping. To roll back,
leave the API stopped and preserve the state directory for investigation.

## Rollout limits

Single user, one process, sequential requests, private test schema created
from ORM metadata. Never reuse this ledger across schema changes. Before
a standing service, validate Alembic on the target PostgreSQL release, test
backup and restore, secure the service identity and verify admission on
all dispatch paths. A successful restart here establishes intake persistence
only. Worker recovery, live dispatch and operator alerts need separate tests.
