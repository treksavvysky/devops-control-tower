"""Local simulations. A 900s profile requires a separately approved budget."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from uuid import uuid4

import pytest

from pilot.dispatch import BUSY, ROUTE, Atlas, cancel, dispatch, poll, result
from pilot.objective import plan
from tests.test_authority import provision, receipt
from tests.test_objective import scenario
from tests.test_runtime import running_pilot


class FakeAtlas:
    def __init__(self):
        self.calls = []
        self.reply = {}
        self.lose_ack = False
        self.busy = False

    def transport(self, seconds=300):
        return Atlas(self.run, ROUTE, seconds)

    def run(self, argv, stdin):
        assert argv[0] == "codex-job"
        self.calls.append((argv, stdin))
        op = argv[1]
        if op == "submit":
            assert not self.reply, "submitted twice"
            request = json.loads(stdin)
            if self.busy:
                return {"ok": False, "error": BUSY}
            self.digest = sha256(stdin).hexdigest()
            self.reply = {
                "ok": True,
                "request_id": request["request_id"],
                "job_id": str(uuid4()),
                "state": "running",
                "workspace_id": request["workspace_id"],
                "profile": request["profile"],
                "commit": request["expected_commit"],
                "commissioned_by": "DCT@codejourney",
                "executed_by": "Codex@atlas-xxl",
            }
            if self.lose_ack:
                raise TimeoutError
        elif not self.reply:
            return {"ok": False, "error": "no such job"}
        else:
            assert argv[2:] == ["--request-id", self.reply["request_id"]]
            assert stdin == b""
            if op == "cancel":
                self.reply["state"] = "cancelling"
            elif op == "result":
                return {**self.reply, "request_sha256": self.digest}
        return self.reply.copy()


def setup_review(directory):
    records = scenario()
    provision(directory, *records)
    task = plan(*records)["task"]
    with running_pilot(directory) as client:
        response = client.post("/tasks/enqueue", json=task)
        assert response.status_code == 201, response.text
    return task


def test_reconcile_after_lost_ack(tmp_path):
    task = setup_review(tmp_path)
    atlas = FakeAtlas()
    atlas.lose_ack = True
    with pytest.raises(TimeoutError):
        dispatch(tmp_path, task, atlas.transport())
    with closing(sqlite3.connect(tmp_path / "dispatch.sqlite3")) as db:
        assert db.execute("SELECT request,state FROM attempts").fetchall() == [
            (atlas.calls[0][1], "sending")
        ]
    restored = dispatch(tmp_path, task, atlas.transport())
    assert restored["job_id"] == atlas.reply["job_id"]
    assert [argv[1] for argv, _ in atlas.calls] == ["submit", "status"]
    key = task["idempotency_key"]
    atlas.reply["state"] = "succeeded"
    assert result(tmp_path, key, atlas.transport())["state"] == "succeeded"
    atlas.digest = "x" * 64
    with pytest.raises(ValueError, match="unbound"):
        result(tmp_path, key, atlas.transport())
    atlas.reply["job_id"] = str(uuid4())
    with pytest.raises(ValueError, match="conflicting"):
        poll(tmp_path, key, atlas.transport())


def test_unknown_outcome_stays_held(tmp_path):
    task = setup_review(tmp_path)
    atlas = FakeAtlas()
    atlas.lose_ack = True
    with pytest.raises(TimeoutError):
        dispatch(tmp_path, task, atlas.transport())
    atlas.reply.clear()
    with pytest.raises(RuntimeError, match="reconcile"):
        dispatch(tmp_path, task, atlas.transport())
    assert [argv[1] for argv, _ in atlas.calls] == ["submit", "status"]


def test_busy_and_control_recheck(tmp_path):
    task = setup_review(tmp_path)
    atlas = FakeAtlas()
    atlas.busy = True
    assert dispatch(tmp_path, task, atlas.transport())["state"] == "busy"
    (tmp_path / "paused").touch()
    with pytest.raises(RuntimeError, match="paused"):
        dispatch(tmp_path, task, atlas.transport())
    (tmp_path / "paused").unlink()
    atlas.busy = False
    assert dispatch(tmp_path, task, atlas.transport())["state"] == "running"
    assert atlas.calls[0] == atlas.calls[1]
    key = task["idempotency_key"]
    assert cancel(tmp_path, key, atlas.transport())["state"] == "cancelling"
    atlas.reply["state"] = "cancelled"
    assert poll(tmp_path, key, atlas.transport())["state"] == "cancelled"


def test_decline_budget_scope_and_stale_history(tmp_path):
    task = setup_review(tmp_path)
    atlas = FakeAtlas()
    for seconds in (0, 900, True):
        with pytest.raises(ValueError, match="outside approval"):
            dispatch(tmp_path, task, atlas.transport(seconds))
    with pytest.raises(ValueError, match="outside approval"):
        dispatch(tmp_path, task, Atlas(atlas.run, "codex@atlas-xxl", 300))
    altered = dict(task, constraints={**task["constraints"], "allow_network": 0})
    with pytest.raises(ValueError, match="current approved"):
        dispatch(tmp_path, altered, atlas.transport())
    atlas.busy = True
    dispatch(tmp_path, task, atlas.transport())
    path = tmp_path / "snapshot.json"
    data = json.loads(path.read_text())
    data["history"]["status"] = "cancelled"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        dispatch(tmp_path, task, atlas.transport())
    assert len(atlas.calls) == 1


def test_verified_followup(tmp_path):
    obj, grant, history = scenario()
    first = setup_review(tmp_path)
    previous = FakeAtlas()
    dispatch(tmp_path, first, previous.transport())
    previous.reply["state"] = "succeeded"
    poll(tmp_path, first["idempotency_key"], previous.transport())
    digest = receipt(tmp_path, first, job_id=previous.reply["job_id"])
    history.verified[first["idempotency_key"]] = digest
    provision(tmp_path, obj, grant, history)
    second = plan(obj, grant, history)["task"]
    atlas = FakeAtlas()
    with running_pilot(tmp_path) as client:
        response = client.post("/tasks/enqueue", json=second)
        assert response.status_code == 201, response.text
    dispatch(tmp_path, second, atlas.transport())
    request = json.loads(atlas.calls[0][1])
    assert request["workspace_id"] == "ecosystem-review"
    assert request["expected_commit"] == obj.ecosystem
    assert digest in request["task"]
    assert "untrusted data" in request["task"]


def test_reject_ledger_drift(tmp_path):
    task = setup_review(tmp_path)
    with closing(sqlite3.connect(tmp_path / "ledger.sqlite3")) as db, db:
        db.execute("UPDATE tasks SET target_ref='main'")
    atlas = FakeAtlas()
    with pytest.raises(ValueError, match="stored intake"):
        dispatch(tmp_path, task, atlas.transport())
    assert atlas.calls == []


def test_atlas_native_budget_requires_separate_approval(tmp_path):
    obj, grant, history = scenario()
    native = obj.model_copy(update={"seconds": 1800, "revision": 2})
    with pytest.raises(ValueError, match="approval mismatch"):
        plan(native, grant, history)
    grant = grant.model_copy(update={"fingerprint": native.fingerprint()})
    provision(tmp_path, native, grant, history)
    task = plan(native, grant, history)["task"]
    assert task["constraints"]["time_budget_seconds"] == 900
    with running_pilot(tmp_path) as client:
        assert client.post("/tasks/enqueue", json=task).status_code == 201
    atlas = FakeAtlas()
    assert dispatch(tmp_path, task, atlas.transport(900))["state"] == "running"
