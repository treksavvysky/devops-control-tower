"""Pilot executor: run one DCT task in the minimal container (DEVOPS-CON-12).

A DCT client like any other agent: it claims the task over MCP with its own key
(DCT_KEY), runs it in the sandbox, reports the results and completes it. DCT
never starts containers, and neither key nor claim ever enters the sandbox.

    DCT_KEY=... python pilot/run_task.py TASK_ID \\
        --server http://127.0.0.1:8000 --repo owner/name=/path/to/clone

The task says what to run in ``inputs.launch``::

    {"argv": ["python3", "check.py"], "collect": ["report.md"], "env": {}}

or, for an AI agent, gives it a prompt in ``inputs.prompt``. That needs
``--model-token-file``: the token goes to the broker, never into the container.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from mcp import ClientSession
from mcp.client.sse import sse_client

sys.path.insert(0, str(Path(__file__).parent))
import sandbox  # noqa: E402
from broker import Broker  # noqa: E402
from task_json import distinct_fields  # noqa: E402


@dataclass(frozen=True)
class ClaudeCode:
    """Claude Code, headless. It gets editing tools only for a code change.

    What keeps it contained is the sandbox, not this list of tools. A code
    change comes back as a patch for a person to review; nothing applies it.
    """

    binary: Path
    token: str
    model: str
    max_calls: int = 100

    PORT = 8080
    TOOLS = "Read,Grep,Glob,Bash"
    PATCH = "changes.patch"

    def argv(self, prompt: str, edit: bool = False) -> List[str]:
        tools = self.TOOLS + (",Edit,Write" if edit else "")
        # fmt: off
        return [
            str(self.binary), "-p", prompt, "--output-format", "json",
            "--model", self.model, "--tools", tools,
            "--allowedTools", tools, "--strict-mcp-config",
            "--setting-sources", "", "--no-session-persistence",
        ]
        # fmt: on

    def env(self) -> Dict[str, str]:
        return {
            "HOME": "/tmp/home",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.PORT}",
            "CLAUDE_CODE_OAUTH_TOKEN": "placeholder-the-broker-has-the-real-one",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def run(
        self,
        prompt: str,
        source: Path,
        wall_clock_s: int,
        read_only: Sequence[Path] = (),
        edit: bool = False,
    ) -> sandbox.Result:
        envelope = sandbox.Envelope(
            wall_clock_s=wall_clock_s, memory_mb=4096, tmp_mb=256, pids=256, cpus=2
        )
        with tempfile.TemporaryDirectory(prefix="dct-broker-") as tmp:
            path = Path(tmp, "model.sock")
            with Broker(path, self.token, self.max_calls) as broker:
                result = sandbox.run(
                    self.argv(prompt, edit),
                    source,
                    envelope,
                    read_only=[self.binary, *read_only],
                    env=self.env(),
                    services={self.PORT: path},
                    patch=self.PATCH if edit else "",
                )
        result.enforced["broker"] = {"calls": broker.calls, "refused": broker.refused}
        self._read_reply(result)
        if edit and not result.files.get(self.PATCH, b"").strip():
            missing = self.PATCH not in result.files
            result.files.pop(self.PATCH, None)
            if not result.collect_error:
                result.collect_error = (
                    "the agent returned no patch"
                    if missing
                    else "the agent changed nothing"
                )
        return result

    @staticmethod
    def _read_reply(result: sandbox.Result) -> None:
        """Turn the CLI's JSON reply into report.md and usage figures."""

        def failure(reason: str) -> None:
            previous = result.collect_error
            result.collect_error = f"{previous}; {reason}" if previous else reason

        def unique_fields(pairs):
            fields = dict(pairs)
            if len(fields) != len(pairs):
                raise ValueError("duplicate CLI field")
            return fields

        try:
            if result.log_truncated:
                raise ValueError("incomplete CLI log")
            # --output-format json gives one result alongside diagnostics.
            # Split on physical lines. A literal U+2028 is legal JSON text.
            objects = (
                json.loads(line, object_pairs_hook=unique_fields)
                for line in result.log.split("\n")
                if line.lstrip().startswith("{")
            )
            (reply,) = (obj for obj in objects if "result" in obj or "is_error" in obj)
            text, failed = reply["result"], reply["is_error"]
            if not isinstance(text, str) or not isinstance(failed, bool):
                raise ValueError("invalid result or is_error")
            # Validate the report and usage metadata before saving either.
            json.dumps(reply, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (KeyError, ValueError, RecursionError):
            failure("the agent gave no readable reply")
            return
        keep = ("num_turns", "duration_ms", "total_cost_usd", "permission_denials")
        result.enforced["agent"] = {name: reply.get(name) for name in keep}
        models = reply.get("modelUsage")
        result.enforced["agent"]["models"] = (
            sorted(models) if isinstance(models, dict) else []
        )
        if failed:
            failure(f"the agent failed: {text[:300]}")
        else:
            result.files["report.md"] = text.encode()


class TaskRefused(RuntimeError):
    """This executor can't run the task. It was not claimed."""


class StillRunning(RuntimeError):
    """The container's end could not be confirmed."""


async def call(session: ClientSession, tool: str, **arguments: Any) -> Dict[str, Any]:
    reply = await session.call_tool(tool, arguments)
    text = reply.content[0].text
    if reply.isError:
        raise RuntimeError(f"{tool}: {text}")
    result = json.loads(text, object_pairs_hook=distinct_fields)
    if not result["success"]:
        raise RuntimeError(f"{tool}: {result['error']}")
    return result


def check_out(clone: Path, ref: str, into: Path) -> str:
    """Export ``ref`` without git metadata. Returns the commit."""
    git = ["git", "-C", str(clone)]
    commit = subprocess.run(
        git + ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    archive = subprocess.Popen(git + ["archive", commit], stdout=subprocess.PIPE)
    with tarfile.open(fileobj=archive.stdout, mode="r|") as tar:
        tar.extractall(into, filter="data")
    if archive.wait() != 0:
        raise RuntimeError(f"git archive failed for {commit}")
    return commit


def launch_of(task: Dict[str, Any], agent: Optional[ClaudeCode]) -> Dict[str, Any]:
    inputs = task["inputs"] or {}
    launch = inputs.get("launch")
    if isinstance(inputs.get("prompt"), str) and inputs["prompt"].strip():
        if agent is None:
            raise TaskRefused("the task needs an agent; no model token was given")
        launch = {"prompt": inputs["prompt"]}
    elif task.get("operation") == "code_change":
        raise TaskRefused("a code_change needs inputs.prompt and an editing agent")
    elif not isinstance(launch, dict) or not launch.get("argv"):
        raise TaskRefused("the task has neither inputs.prompt nor inputs.launch.argv")
    elif "prompt" in launch:
        raise TaskRefused("a model prompt belongs in inputs.prompt, not inputs.launch")
    elif not isinstance(launch.get("collect", []), list) or any(
        not isinstance(name, str) for name in launch.get("collect", [])
    ):
        raise TaskRefused("inputs.launch.collect must be a list of filenames")
    elif any(Path(name).name == ClaudeCode.PATCH for name in launch.get("collect", [])):
        raise TaskRefused("changes.patch is reserved for the agent's workspace diff")
    if task["constraints"]["allow_network"] or task["constraints"]["allow_secrets"]:
        raise TaskRefused("this container offers neither network nor secrets")
    return launch


async def run_task(
    server: str,
    key: str,
    task_id: str,
    repos: Dict[str, Path],
    read_only: List[Path],
    agent: Optional[ClaudeCode] = None,
    out: Optional[Path] = None,
    *,
    approval: Optional[Tuple[str, str]] = None,
) -> Dict[str, Any]:
    """Run one task. With ``out``, the collected files are also saved there."""
    headers = {"Authorization": f"Bearer {key}"}
    async with sse_client(f"{server}/mcp/sse", headers) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            task = (await call(session, "dct_get_task", task_id=task_id))["task"]
            # Reconcile the final read before checkout. The runner gives us
            # one approved repository in repos and the issue and commit here.
            if approval is not None and (
                task.get("task_id") != task_id
                or task.get("status") != "queued"
                or task.get("operation") != "code_change"
                or (task.get("fluxion_issue"), task["target"].get("ref")) != approval
            ):
                raise TaskRefused("DCT task differs from the runner approval")
            launch = launch_of(task, agent)
            slug = task["target"]["repo"]
            if slug not in repos:
                raise TaskRefused(f"no local clone given for {slug}")
            budget = task["constraints"]["time_budget_seconds"]
            wall_clock_s = min(budget, 900)

            with tempfile.TemporaryDirectory(prefix="dct-source-") as tmp:
                ref = task["target"]["ref"]
                commit = check_out(repos[slug], ref, Path(tmp))
                claim = await call(session, "dct_claim_task", task_id=task_id)
                held = {
                    "task_id": task_id,
                    "claim_generation": claim["claim_generation"],
                }
                try:
                    if agent and "prompt" in launch:
                        result = await asyncio.to_thread(
                            agent.run,
                            launch["prompt"],
                            Path(tmp),
                            wall_clock_s,
                            read_only,
                            task["operation"] == "code_change",
                        )
                    else:
                        result = await asyncio.to_thread(
                            sandbox.run,
                            launch["argv"],
                            Path(tmp),
                            sandbox.Envelope(wall_clock_s=wall_clock_s),
                            launch.get("collect", []),
                            read_only,
                            launch.get("env"),
                        )
                    if not result.termination_confirmed:
                        raise StillRunning("something in the container may still run")
                    if out is not None:
                        save(out, result)
                    return await report(
                        session,
                        held,
                        result,
                        {"commit": commit, "launch": launch},
                    )
                except StillRunning:
                    # Leave the claim to expire: DCT then holds the task for an
                    # operator instead of treating it as finished
                    raise
                except Exception as exc:
                    await call(
                        session,
                        "dct_complete_task",
                        success=False,
                        summary="The executor could not run or report the command",
                        error_message=str(exc),
                        **held,
                    )
                    raise


def save(out: Path, result: sandbox.Result) -> None:
    """Keep the exact bytes: what DCT records has been decoded to text."""
    out.mkdir(parents=True, exist_ok=True)
    for name, body in result.files.items():
        (out / Path(name).name).write_bytes(body)
    usage = result.enforced.get("agent")
    if usage:  # turns, duration, cost and models, for the runner's message
        (out / "usage.json").write_text(json.dumps(usage))


async def report(
    session: ClientSession,
    held: Dict[str, Any],
    result: sandbox.Result,
    record: Dict[str, Any],
) -> Dict[str, Any]:
    """Send DCT the container's report, output and files; complete the task."""
    # MCP needs content or a URI. An empty body has neither. Preserve the
    # actual failure instead of abandoning the report on an artifact error.
    for name, body in result.files.items():
        if not body and not result.collect_error:
            result.collect_error = f"empty artifact: {name}"
    record = {**record, **result.report()}
    artifacts = [("container-report.json", "report", json.dumps(record, indent=2))]
    if result.log:
        artifacts.append(("output.log", "log", result.log))
    for name, body in result.files.items():
        if not body:
            continue
        kind = "code_patch" if name == ClaudeCode.PATCH else "report"
        artifacts.append((name, kind, body.decode("utf-8", "replace")))
    for title, kind, content in artifacts:
        await call(
            session,
            "dct_report_artifact",
            title=title,
            artifact_type=kind,
            content=content,
            **held,
        )

    problem = "time limit reached" if result.timed_out else result.collect_error
    summary = f"Exit code {result.exit_code} at {record['commit'][:12]}"
    if problem:
        summary += f"; {problem}"
    success = result.exit_code == 0 and not problem
    return await call(
        session,
        "dct_complete_task",
        success=success,
        summary=summary,
        error_message="" if success else summary,
        **held,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one DCT task in the container")
    parser.add_argument("task_id")
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--repo", action="append", required=True, metavar="SLUG=PATH")
    parser.add_argument("--read-only", action="append", default=[], type=Path)
    parser.add_argument("--model-token-file", type=Path)
    parser.add_argument("--model", default="claude-opus-5-6")
    parser.add_argument("--claude", type=Path, default=shutil.which("claude"))
    parser.add_argument("--out", type=Path, help="also save the collected files here")
    args = parser.parse_args()
    key = os.environ.get("DCT_KEY")
    if not key:
        sys.exit("set DCT_KEY to this executor's key")
    repos = {slug: Path(p) for slug, p in (r.split("=", 1) for r in args.repo)}
    agent = None
    if args.model_token_file:
        token = args.model_token_file.read_text().strip()
        agent = ClaudeCode(Path(args.claude).resolve(), token, args.model)
    done = asyncio.run(
        run_task(args.server, key, args.task_id, repos, args.read_only, agent, args.out)
    )
    print(json.dumps(done, indent=2))


if __name__ == "__main__":
    main()
