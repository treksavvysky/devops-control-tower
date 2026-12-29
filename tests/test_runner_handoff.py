"""The last DCT read precedes checkout and claim. Neither may use a changed pin."""
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import run_task  # noqa: E402
import runner  # noqa: E402

REF = "1" * 40
ID = "c1111111-1111-4111-8111-111111111111"


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    token = tmp_path / "empty"
    token.write_text("")
    cfg = SimpleNamespace(
        state_dir=tmp_path,
        key=lambda n: "fixture",
        repos={"Org/Project": {}},
        channel="unused",
        claude=token,
        token_file=token,
        model="unused",
        server="http://fixture.invalid",
    )
    state = runner.State(tmp_path)
    state.tasks[ID] = dict(
        issue="OPS-1",
        repo="Org/Project",
        phase="queued",
        approved_ref=REF,
        title="Verify",
    )
    state.save(ID)
    detail = dict(
        task_id=ID,
        status="queued",
        operation="code_change",
        fluxion_issue="OPS-1",
        target={"repo": "org/project", "ref": REF},
        inputs={"prompt": "do not print"},
        constraints={
            "allow_network": False,
            "allow_secrets": False,
            "time_budget_seconds": 90,
        },
        queued_at="2026-12-20T05:00:00",
    )
    listed = dict(
        task_id=ID,
        status="queued",
        operation="code_change",
        fluxion_issue="OPS-1",
        target_repo="org/project",
        target_ref=REF,
        queued_at="2026-12-20 05:00:00",
    )
    seen = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def initialize(self):
            pass

        async def call_tool(self, name, args):
            seen.append(name)
            assert name == "dct_get_task"
            answer = json.dumps({"success": True, "task": detail})
            if detail.get("double"):
                answer = answer.replace(
                    '"status": "queued"', '"status":"held","status":"queued"'
                )
            return SimpleNamespace(
                isError=False, content=[SimpleNamespace(text=answer)]
            )

    @asynccontextmanager
    async def pair(*args, **kw):
        yield ()

    async def queue(config):
        return [listed]

    def checkout(clone, ref, destination):
        seen.append(ref)
        raise run_task.TaskRefused("fixture stops before claiming")

    monkeypatch.setattr(runner, "queued", queue)
    monkeypatch.setattr(runner, "api", lambda *a, **kw: {"status": "queued"})
    monkeypatch.setattr(
        runner, "Slack", lambda *a: SimpleNamespace(post=lambda *args: None)
    )
    monkeypatch.setattr(runner, "clone_of", lambda *a: tmp_path)
    monkeypatch.setattr(run_task, "sse_client", pair)
    monkeypatch.setattr(run_task, "ClientSession", Session)
    monkeypatch.setattr(run_task, "check_out", checkout)
    return cfg, detail, seen


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": "different"},
        {"status": "held"},
        {"operation": "other"},
        {"target": {"repo": "org/project", "ref": "a" * 40}},
        {"target": {"repo": "another/project", "ref": REF}},
        {"fluxion_issue": "OPS-42"},
        {"fluxion_issue": None},
        {"double": True},
    ],
)
def test_changed_after_selection_stops_before_checkout_and_claim(handoff, change):
    cfg, detail, seen = handoff
    detail.update(change)
    runner.tick(cfg)
    assert seen == ["dct_get_task"]
    entry = runner.State(cfg.state_dir, validate=True).tasks[ID]
    assert entry["phase"] == "runner_refused"
    assert "do not print" not in entry["error"]


def test_matching_response_reaches_the_saved_commit(handoff):
    cfg, _, seen = handoff
    runner.tick(cfg)
    assert seen == ["dct_get_task", REF]
