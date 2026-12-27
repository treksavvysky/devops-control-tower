"""The pilot executor against a real DCT server (DEVOPS-CON-12)."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from devops_control_tower import config
from devops_control_tower.api import app
from tests.conftest import TEST_KEYS, auth_as
from tests.test_mcp_http_auth import base_url  # noqa: F401
from tests.test_pilot_sandbox import _available

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import run_task  # noqa: E402
import sandbox  # noqa: E402

pytestmark = pytest.mark.skipif(
    not _available(), reason="needs bubblewrap and a systemd user session"
)


@pytest.fixture
def clone(tmp_path):
    repo = tmp_path / "clone"
    repo.mkdir()
    (repo / "check.py").write_text(
        "import json; json.dump({'n': 1}, open('out.json', 'w')); print('checked')"
    )
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-qb", "main"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run(git + args, check=True)
    return repo


@pytest.fixture
def pilot(base_url, clone, tmp_path, monkeypatch):  # noqa: F811
    """Enqueue a task as the reviewer, run it as the tester."""
    monkeypatch.setattr(config.settings, "dct_trace_root", f"file://{tmp_path}/runs")
    client = TestClient(app, headers=auth_as("Reviewer@pytest"))

    def go(launch, **extra):
        body = {
            "requested_by": {"kind": "agent", "id": "x"},
            "objective": "Check the repository",
            "operation": "analysis",
            "target": {"repo": "testorg/repo"},
            "inputs": {"launch": launch},
            "evidence_requirements": ["container-report.json"],
            "fluxion_issue": "DEVOPS-CON-12",
            **extra,
        }
        task_id = client.post("/tasks/enqueue?create_cwom=true", json=body).json()[
            "task_id"
        ]
        key = TEST_KEYS["Tester@pytest"]
        error = done = None
        try:
            done = asyncio.run(
                run_task.run_task(base_url, key, task_id, {"testorg/repo": clone}, [])
            )
        except BaseException as exc:  # an ExceptionGroup from the MCP client
            error = exc
        return done, client.get(f"/tasks/{task_id}").json(), client, error

    return go


def test_a_task_runs_and_is_reported(pilot):
    done, task, client, error = pilot(
        {"argv": ["python3", "check.py"], "collect": ["out.json"]}
    )
    assert error is None, error
    assert task["status"] == "completed" and task["assigned_to"] == "Tester@pytest"
    # The objective stands in as the criterion, and v0 can't verify it
    assert done["evidence_pack"]["verdict"] == "partial"
    assert done["evidence_pack"]["verdict_reason"] == (
        "All automated checks passed, but 1 acceptance criteria unverified"
    )
    run = client.get(f"/cwom/runs/{done['run_id']}").json()
    assert run["fluxion_issue"] == "DEVOPS-CON-12"
    artifacts = {
        Path(p).name.split("-", 1)[1]: Path(p).read_text()
        for p in Path(run["artifact_root_uri"][7:], "artifacts").iterdir()
    }
    assert artifacts["out.json"] == '{"n": 1}'  # JSON text arrives unchanged
    assert artifacts["output.log"] == "checked\n"
    report = json.loads(artifacts["container-report.json"])
    assert report["exit_code"] == 0 and report["termination_confirmed"]


def test_a_failing_command_fails_the_task(pilot):
    _, task, _, error = pilot({"argv": ["false"]})
    assert error is None and task["status"] == "failed"


def test_a_refused_container_fails_the_task(pilot, monkeypatch):
    monkeypatch.setattr(sandbox, "scope_properties", lambda env: [])
    _, task, _, error = pilot({"argv": ["true"]})
    assert error is not None and task["status"] == "failed"
    assert "limits not in effect" in task["error"]


def test_unconfirmed_termination_is_left_for_an_operator(pilot, monkeypatch):
    monkeypatch.setattr(sandbox, "_gone", lambda cgroup: False)
    _, task, _, error = pilot({"argv": ["true"]})
    assert error is not None and task["status"] == "running"


def test_a_task_it_cannot_run_is_not_claimed(pilot):
    for launch in (None, {}, {"argv": []}):
        _, task, _, error = pilot(launch)
        assert error is not None and task["status"] == "queued"
