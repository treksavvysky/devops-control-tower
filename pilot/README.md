# Pilot: delegated work in a minimal container

A trial of the whole path (DEVOPS-CON-12) before any AetherMux work. DCT itself never starts containers; `run_task.py` is an ordinary DCT client.

1. Someone enqueues a task that names its Fluxion issue (`fluxion_issue`) and what to run (`inputs.launch`).
2. `run_task.py` claims it with its own key, runs it in the container and reports the results.
3. A different identity reviews the run.
4. The reviewer reads `GET /cwom/runs/{id}/attestation` and posts it to the Fluxion issue with Fluxion's `check_criterion`, under its own Fluxion key. DCT holds no Fluxion key.

```bash
DCT_KEY=... python pilot/run_task.py TASK_ID \
    --server http://127.0.0.1:8000 --repo owner/name=/path/to/clone
```

`inputs.launch` is `{"argv": [...], "collect": ["report.md"], "env": {}}`. Use `--read-only PATH` to make a toolchain visible inside.

## The container

`sandbox.py` uses bubblewrap and a systemd user scope, so it needs neither root nor Docker. The command gets a copy of the repository, no network and no credentials. If a limit isn't in effect, it doesn't run. Defaults: 1 GB memory, 128 processes, 1 CPU, and the task's time budget up to 15 minutes.

If it can't confirm that everything has stopped, it leaves the claim to expire, and DCT holds the task for an operator.

It has no seccomp filter, and the host's `/usr` is visible read-only.

## Not included

Running an AI agent inside. That needs a model credential and network access limited to the model's API.
