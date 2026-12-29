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

| Thread says | Meaning |
|---|---|
| queued, running | Waiting for the timer, or the agent is at work |
| draft pull request, CI passed or failed | Review it; the runner never merges. The CI message lists the acceptance criteria (not judged), what the agent did not verify, and the run's time and cost |
| no check ran | Every workflow run was skipped or neutral, so CI says nothing about the draft pull request. Review it as untested |
| merged as is, merged after changes, closed | The runner saw your decision. The Fluxion receipt is tracked separately. The issue status stays unchanged |
| not published | The patch touched `.github/`, `.gitattributes`, `.gitmodules`, a link or a submodule. It is kept on the host |
| failed, held, error | Check the task and its run. A DCT lease hold needs an operator (`dct-held`) |
| publication uncertain | The patch is kept. A push or draft may already exist. [Reconcile the publication](RECEIPTS.md) before retrying |

Read [the receipt upgrade and recovery steps](RECEIPTS.md) before changing
versions or credentials. Fluxion must support keyed decisions on every writer.

An issue whose run failed, was refused or whose pull request was closed can be
added again. If a tick itself fails, `dct-runner-alert.service` says so in Slack,
at most once in six hours. It can't report a stopped timer or a dead host.

One task at a time, at most 15 minutes, 100 model calls. Runs draw on the model
token's subscription. The pull request's description is the agent's own report,
not a verified result. There is no second-agent review yet.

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
