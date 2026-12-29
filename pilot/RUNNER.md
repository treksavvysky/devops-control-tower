# Unattended runner

One approved Fluxion issue goes from the DCT queue to a draft pull request without
anyone watching. Each step is posted to one Slack thread.

```
runner.py add ──▶ DCT (deploy unit, atlas-xxl :8060) ◀── runner.py tick (timer)
                                                             │
                                  run_task.py: sandbox, no network, changes.patch
                                                             │
                                  publish.py: draft PR ──▶ CI ──▶ Slack
```

DCT is the deploy unit `dct` in the infrastructure repo. The runner runs on the
host as a user service, because the sandbox needs bubblewrap and a user session.

## Use

```bash
python pilot/runner.py add DEVOPS-ASS-5 --repo treksavvysky/DevOpsAssistant
python pilot/runner.py status
```

`add` reads the issue from Fluxion and pins the repository's current commit. Only
tasks queued with `add` are run. Adding an issue is the approval to work on it.
`add` refuses an issue that is Done or Cancelled.

### When the queue fills

The MCP list includes only the 100 newest queued code changes. It also checks
for expired claims. The runner still makes that call once per tick. If the
page is full it checks up to eight missing, locally approved task IDs with
individual DCT reads, each with a three-second socket timeout. It checks
the task ID, queued status, operation, Fluxion issue, configured repository
and full commit saved by `add` before considering any such task. It starts
at most one task from the visible page and these lookups together, oldest
queue time first within that set. Times are compared as instants, treating
SQLite timestamps without offsets as UTC. There is no global ordering
guarantee. For new approvals, the executor checks the task again before
checkout and claim. A final mismatch stops the attempt. Reconcile any
refusal against DCT and the original approval before authorizing a retry.

If more than eight local IDs need checking, `queue.after` in the state
directory records where to resume. It affects ordering only. If it cannot
be saved the runner signals a partial tick and checks the first batch.
Resolve the file or directory fault before relying on rotation.

A failed lookup, inconsistent reply or older off-page record without a
saved commit triggers the existing partial-tick alert. A healthy neighbor
can still run. Old records on the original page keep their original checks.
Compare the affected ID with DCT, the original approval and the pinned
revision before taking action. A server row without a local record, including
one left after a missing enqueue reply, does not authorize execution. Never
invent a pin, remove history or submit under a different key to force a retry.

| Thread says | Meaning |
|---|---|
| queued, running | Waiting for the timer, or the agent is at work |
| draft pull request, CI passed or failed | Review it; the runner never merges. The CI message lists the acceptance criteria (not judged), what the agent did not verify, and the run's time and cost |
| no check ran | Every workflow run was skipped or neutral, so CI says nothing about the draft pull request. Review it as untested |
| merged as is, merged after changes, closed | The runner saw what you did and wrote a Fluxion change log. It does not change the issue's status |
| not published | The patch touched `.github/`, `.gitattributes`, `.gitmodules`, a link or a submodule. It is kept on the host |
| failed, held, error | Nothing was published. `held` needs an operator (`dct-held`) |

An issue whose run failed, was refused or whose pull request was closed can be
added again. If a tick itself fails, `dct-runner-alert.service` says so in Slack,
at most once in six hours. It can't report a stopped timer or a dead host.

One task at a time, at most 15 minutes, 100 model calls. Runs draw on the model
token's subscription. The pull request's description is the agent's own report,
not a verified result. There is no second-agent review yet.

## When old PRs accumulate

The timer allows 25 minutes for an entire tick. The execution budget for one
new task is 15 minutes. Serial follow-up on all earlier PRs can use up the
service window before the runner even asks for new work.

The runner first recovers any task saved as running. For routine records it
starts at most 24 observations per tick and starts no more once 90 seconds
have elapsed in that pass. This includes CI polls, open PR follow-up and
pending draft lookups where supported. Calls in progress can finish. The
limits reserve time for the existing queue checks and publication. They do
not enforce a wall-clock deadline on an execution, publication or tick.
No timer, task budget or selection rule changes.

Before each observation, the runner atomically saves its task ID in
`follow.after` in the state directory. This file only sets the starting point
for the next pass. After interruption the next ID in lexical order goes
first, wrapping at the end. A stable backlog of 101 items needs five passes
if all 24 slots fit each time. A deferred CI check consumes no poll. Delays
can extend the 60-poll window and defer notices. Inspect the PR directly
when a decision cannot wait.

A scheduled record this version cannot handle, such as a publication hold
left by a newer runner, uses a turn and signals a partial tick. Preserve the
hold and reconcile the versions. A cursor save that crosses the limit
defers the read and restores the previous position when possible.

An unreadable or unwritable cursor causes a partial tick and a journal
message. The bounded pass can still run and the queue is still checked.
Rotation may stall until the problem is resolved. Inspect the state
directory and preserve any damaged file before repair. Never edit a task
record to advance the cursor. The separate `queue.after` cursor covers
approved tasks outside the MCP page.

## Partial progress and recovery

An unreadable task file, duplicate field, unknown phase or inconsistent PR
history yields a partial result. `status` lists the usable records and exits
nonzero. Only a PR phase can have a closure that permits another attempt.
`tick` leaves the file alone, continues follow-up and can start one other
approved task before failing for the existing alert. A queued task whose
repository or supplied Fluxion identifier differs from the local record also
stays put. Check the user service journal for the
affected filename or ID. Match it against DCT and the original approval before
repairing the state. Never delete the record to force a retry. `add` requires
readable history because it decides whether an earlier attempt can be retried.

Each GitHub CI or PR lookup has a 15-second subprocess timeout. A failed PR
lookup or an incomplete closure or merge leaves the outcome pending. A
result needs a timestamp with a timezone before it can generate a notice or
Fluxion change log. Failed, malformed and pending CI reads each
use one poll. After 60 polls without a usable result the saved phase becomes
`ci_unknown` and the runner attempts one notice. Check GitHub for the exact
commit before relying on it. Sixty polls can take longer than an hour.
A runner restart between posting and saving can repeat a notice.

## Install (runner account)

```bash
git clone https://github.com/treksavvysky/devops-control-tower ~/dct-runner/app
uv venv --python 3.12 ~/dct-runner/venv
VIRTUAL_ENV=~/dct-runner/venv uv pip install -c ~/dct-runner/app/constraints/ci-py312.txt mcp
install -D -m 600 ~/dct-runner/app/pilot/runner.example.json ~/.config/dct-runner/config.json
cp ~/dct-runner/app/pilot/systemd/dct-runner* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now dct-runner.timer   # only once DCT is deployed
```

`keys.env` holds `RUNNER_KEY` and `SUBMITTER_KEY`, two different identities that
also appear in the deploy unit's `DCT_AGENT_KEYS`. The account needs `gh` and
`git` able to push to the listed repositories, `slack-bot`, `claude`, and a
Fluxion MCP entry in `~/.claude.json`.

## Stop

`systemctl --user disable --now dct-runner.timer`. A run in progress finishes;
`systemctl --user stop dct-runner.service` ends it, and DCT then holds the task.
