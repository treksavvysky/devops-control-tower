# Pilot recovery and monitoring (DEVOPS-CON-18)

Run from the repository root in the pilot environment.
`.venv/bin/python -m pytest -q -o addopts='' tests/test_recovery.py`
starts a disposable DCT API, uses simulated Atlas replies and delivers observer
notifications to a local file. No production timer, notifier, route or external
storage is configured by this module.

## Pause, cancel and reconcile

```sh
.venv/bin/python -m pilot.recovery --state "$STATE" pause
```

Admission and dispatch check the pause marker before accepting new work.
A request already past that check can still run. Wait for the dispatcher to
quiesce. For each task needing cancellation use
`pilot.dispatch.cancel(directory, task_key, transport)`. This persists a
per-task stop marker first. A cancelling state, lost reply or rejected call
does not prove termination. Continue status reconciliation by request ID.
The pause and cancellation controls allow status reads. Keep other tasks
moving when only one cancellation is needed.

## Offline backup

Use private directories (0700) on protected storage. The ledgers contain
task data, review findings and identifiers. Pause, stop the API and dispatcher,
and freeze operator and verifier writes, including cancellation, for the copy.
A backup requires all three initialized databases. It refuses a running API
or an active dispatcher lock. Use a new destination outside the state directory.

```sh
.venv/bin/python -m pilot.recovery --state "$STATE" backup "$NEW_BACKUP"
```

Record the printed manifest digest independently of the backup. Transfer the
backup through the approved encrypted storage route. The command creates a
local copy only. It takes SQLite backups of intake, attempts and approval
sequence records, verifies database integrity and references, and copies
cancellation markers and receipts referenced by the authenticated history or
prior task inputs. Receipt bytes must match their digest. The task key, job ID
and revision must agree with a successful dispatch. Grants, keys, heartbeat
and raw Atlas artifacts are outside this backup.

## Restore drill

Use the same code revision and a **new** target. Obtain the trusted digest
from the independent record.

```sh
.venv/bin/python -m pilot.recovery --state "$NEW_STATE" restore "$BACKUP" "$DIGEST"
```

Restore checks the manifest, file digests and SQLite integrity before publishing
the directory. The restored pilot starts paused. Keep the original offline.
Reconcile attempts against Atlas by request ID, including jobs commissioned
since the backup. Reconcile later cancellations and the latest authority
sequence with the trusted operator and verifier, then provision current trust
and signed records independently. Never infer permission to retry from missing
state. Resolve any ambiguous result before the authorised operator removes the
`paused` marker. Preserve individual cancellation markers.

## Independent observation

During active work call `pilot.recovery.observe(directory, task_keys, transport)`
once a minute with the full nonempty set of expected Atlas jobs. The heartbeat
updates only after every poll succeeds. A heartbeat confirms the observer is
working. It cannot prove job progress or task completion.

Deliver the heartbeat timestamp through a trusted channel to a separate host
with synchronised time. Arm this check only while observations are expected.
On that host schedule one non-overlapping check every minute.

```sh
.venv/bin/python -m pilot.recovery --state "$WATCH_STATE" monitor "$HEARTBEAT" "$NOTIFIER"
```

The private watcher directory must already exist. Use a trusted executable
on an independent alert route. It reads one fixed message on standard input,
must confirm delivery by returning zero within ten seconds, and receives no
task content. A missing, malformed, future or two-minute-old heartbeat raises
an alarm. The monitor returns 2 while stale and 0 while healthy. It sends once
per outage and once on recovery. Failed sends raise an error for retry on the
next scheduled check. Supervise the independent timer and its delivery errors
separately. Verify the route with an end-to-end outage drill before live use.
