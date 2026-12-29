# Recover a draft or decision after interruption

## Upgrade order

1. Pause new approvals and the timer. Let the current tick finish. Preserve the
   state directory, run folders, service journal and current commit. Identify
   the account that owns the runner and its existing per-agent Fluxion identity.
2. Check earlier interrupted publications against GitHub. Check every earlier
   uncertain decision against Fluxion by task ID, including PRs whose result
   might have been written just before a crash. An older runner could leave
   no local sign of an accepted call. Resolve discrepancies before resuming.
   Never re-add a task or remove history to recover a missing acknowledgement.
3. Confirm [FLX-156](https://github.com/treksavvysky/fluxion-core/pull/10) on
   **every** Fluxion writer before activating this runner. The client checks
   the tool list per attempt. A load balancer could direct the list and write
   to different versions. Keep the same per-agent identity across retries.
   Stop and reconcile pending receipts before switching identity or rolling
   back either component. Keep ordinary approval and release gates in force.
4. With the new runner, inspect the saved task files and compare the first
   observed draft or decision to its remote record. An observed PR result
   in Slack alone confirms neither CI nor a Fluxion receipt.

## Publication

After preparing a commit the runner atomically replaces the task file with
a **local** hold before it can push. A process restart can recover this
state. This is separate from a DCT lease hold. The remote DCT task can
already be completed. There is no guarantee against losing or rolling back
the disk.

A normal response from draft creation supplies one canonical PR URL. If a
response is missing or uncertain the next ticks only read GitHub. Each
lookup gets five seconds, with at most three attempts saved before reading.
A single open draft must match the configured repository, owner, branch,
complete base branch, full commit, URL and the full task ID in its original
header. The runner saves the CI transition before announcing the draft. It
never pushes or creates again from this state. Unavailable, changed or
ambiguous results stay held. After exhaustion or invalid intent it attempts
a notice. Notices are best effort. A stop during delivery can lose a
notice.

Check `pending_draft` in the task file, the preserved patch, the original
approval, the remote branch and **all** PR states. Compare the original
commit and the full task ID. If only the branch exists, or a PR was edited,
closed or merged, leave the hold for explicit owner reconciliation. Record
the result and preserve the file before any authorized repair. A held
publication alone never authorizes a new attempt, a merge or a deployment.
A local refusal before publication still follows the ordinary refusal path.

## Decisions

For a new result the runner saves its observation and
`dct-outcome-v1:<task-id>` in `outcome_key` before announcing the result.
On the first successful issue read it freezes the full request in
`outcome_request` before sending. An issue transfer cannot change the
payload of a retry. It counts each attempt on disk before making the
request. Interruptions consume attempts. Each attempt has a 15-second async
timeout. It records the returned opaque ID in `outcome_receipt` and sets
`recorded` to true only after receiving a Decision receipt. A lost response
can be retried under the same identity and key. Changed content conflicts.
No fallback writes an unkeyed event.

On an unsupported server the journal reports missing keyed receipts. After
60 failed attempts, or immediately for a saved result without the expected
key or with an inconsistent payload, the runner marks `recorded` false and
attempts a notice. The write might already exist. Check the original task,
issue, PR, actor, event time and log body in Fluxion. Preserve the key and
original content when resolving a lost response. Escalate a conflict or an
older unkeyed write to the owner. Do not infer acceptance or change the
issue status.

The limits apply per task. Pending records and other network calls can
still extend a tick. Test changed behavior offline with `pytest
tests/test_runner_receipts.py tests/test_runner.py` in the project test
environment. The tests intercept all publication, Slack and MCP calls.
