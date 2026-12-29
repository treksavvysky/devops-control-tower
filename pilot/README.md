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

Use command mode for analysis, docs and ops. Only an agent with an
`inputs.prompt` can take a `code_change` in this pilot. A command-only
edit or a request to collect a file named `changes.patch` is refused before
claim. The task stays queued. Inspect the original submission and reconcile
it with the operator before retrying. No automatic conversion to a model
call occurs. A command with a nested `inputs.launch.prompt` is ambiguous
and also stays queued. Use the top-level `inputs.prompt` for a model.

## The container

`sandbox.py` uses bubblewrap and a systemd user scope, so it needs neither root nor Docker. The command gets a copy of the repository, no network and no credentials. If a limit isn't in effect, it doesn't run. Defaults: 1 GB memory, 128 processes, 1 CPU, and the task's time budget up to 15 minutes.

If it can't confirm that everything has stopped, it leaves the claim to expire, and DCT holds the task for an operator.

It has no seccomp filter, and the host's `/usr` is visible read-only.

## Running an AI agent

Give the task `inputs.prompt` instead of `inputs.launch`, and add `--model-token-file FILE`. Claude Code runs headless in the container and its reply becomes the `report.md` artifact.

The container still has no network. `broker.py`, on the host, is its only way out. It accepts model calls, adds the token and sends them to `api.anthropic.com`. The token never enters the container. The broker refuses other paths, and model calls that could reach further: web search or fetch, remote MCP servers, code execution, and content fetched by URL. It allows 100 calls per task.

A `code_change` task also gives the agent editing tools. It works on its own copy, and everything it changed comes back as the `changes.patch` artifact. The standalone executor leaves the original checkout untouched. The [unattended runner](RUNNER.md) can apply a patch in a separate clone to open a draft PR for review. Neither merges or deploys. New files that the repository's `.gitignore` names are left out. If nothing changed, the task fails.

An empty or missing edit produces a failed result and no patch. The
container report preserves the error. The executor keeps zero-byte output
sizes in the report, omits those empty uploads and reports a collection
failure if no earlier error explained them. When collection and the agent
both fail, the report keeps both reasons. The pilot requires one complete
JSON result with a text report and a boolean error flag. Duplicate fields,
ambiguous replies and truncated logs fail the task. A failed run can still
retain its patch for diagnosis. Give each standalone run a new
`--out` directory. The executor leaves files from earlier runs alone.

Use `--read-only PATH` to give the agent the project's test tools, such as a virtual environment and the Python it was made from.

The agent sees the repository, so its contents go to the model.
