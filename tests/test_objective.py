"""DEVOPS-CON-16. Synthetic grants only, never use a live agent key."""

from datetime import datetime, timedelta, timezone

import pytest

from pilot.objective import Grant, History, Objective, plan


def scenario():
    objective = Objective(
        issue="DEVOPS-CON-14",
        revision=1,
        purpose="review-interrupted-jobs",
        infrastructure="dafd3623951c7b0e06301563d00d49825282fdc9",
        ecosystem="0fe284d05ba24ca1efee32c7991b24e725c0a93a",
        criteria=["implementation", "guidance"],
        seconds=600,
    )
    grant = Grant(
        actor="human/george",
        fingerprint=objective.fingerprint(),
        expires=datetime.now(timezone.utc) + timedelta(hours=1),
        revoked=False,
    )
    return objective, grant, History(status="open", verified={}, unresolved=[])


def test_dependencies():
    obj, grant, history = scenario()
    first = plan(obj, grant, history)["task"]
    assert first == plan(obj, grant, history)["task"]
    assert first["operation"] == "analysis"
    assert first["constraints"] == {
        "time_budget_seconds": 300,
        "allow_network": False,
        "allow_secrets": False,
    }
    key = first["idempotency_key"]
    history.unresolved.append(key)
    assert plan(obj, grant, history) == {"state": "reconcile"}
    history.unresolved.clear()
    history.verified[key] = "a" * 64
    second = plan(obj, grant, history)["task"]
    assert second["inputs"]["prior_receipts"] == {key: "a" * 64}
    assert second["target"]["ref"] == obj.ecosystem
    history.verified[second["idempotency_key"]] = "b" * 64
    assert plan(obj, grant, history) == {"state": "ready_for_parent_review"}
    del history.verified[key]
    with pytest.raises(ValueError, match="prerequisite"):
        plan(obj, grant, history)


def test_closed_historical_issue():
    obj, grant, _ = scenario()
    closed = History(status="done", verified={}, unresolved=[])
    historical = obj.model_copy(update={"issue": "DEVOPS-ASS-3"})
    assert plan(historical, grant, closed) == {"state": "closed"}


def test_scope_and_authority():
    obj, grant, history = scenario()
    for change in [{"revision": 2}, {"ecosystem": "e" * 40}]:
        with pytest.raises(ValueError, match="mismatch"):
            plan(obj.model_copy(update=change), grant, history)
    for change in [{"seconds": 599}, {"deploy": True}, {"infrastructure": "main"}]:
        with pytest.raises(ValueError):
            Objective(**{**obj.model_dump(), **change})
    with pytest.raises(ValueError):
        Grant(**{**grant.model_dump(), "actor": "agent"})
    for change in [{"expires": datetime.now(timezone.utc)}, {"revoked": True}]:
        with pytest.raises(ValueError, match="inactive"):
            plan(obj, grant.model_copy(update=change), history)
    obj.criteria.reverse()
    renewed = grant.model_copy(update={"fingerprint": obj.fingerprint()})
    with pytest.raises(ValueError, match="dependency"):
        plan(obj, renewed, history)


def test_restart_replay(tmp_path):
    from tests.test_authority import provision
    from tests.test_runtime import running_pilot

    obj, grant, history = scenario()
    with running_pilot(tmp_path) as client:
        task = plan(obj, grant, history)["task"]
        assert client.post("/tasks/enqueue", json=task).status_code == 403
        revoked = grant.model_copy(update={"revoked": True})
        provision(tmp_path, obj, revoked, history)
        assert client.post("/tasks/enqueue", json=task).status_code == 403
        provision(tmp_path, obj, grant, history)
        pause = tmp_path / "paused"
        pause.touch()
        assert client.post("/tasks/enqueue", json=task).status_code == 403
        pause.unlink()
        assert client.post("/mcp", json=task).status_code == 403
        changed = dict(task, operation="code_change")
        assert client.post("/tasks/enqueue", json=changed).status_code == 403
        assert client.get("/tasks").json() == []
        response = client.post("/tasks/enqueue", json=plan(obj, grant, history)["task"])
        assert response.status_code == 201, response.text
        task_id = response.json()["task_id"]
    with running_pilot(tmp_path) as client:
        retry = client.post("/tasks/enqueue", json=plan(obj, grant, history)["task"])
        assert retry.status_code == 409, retry.text
        assert retry.json()["task_id"] == task_id
        stored = client.get(f"/tasks/{task_id}").json()
        assert stored["fluxion_issue"] == obj.issue
        assert stored["inputs"]["criterion"] == first_criterion(obj, grant, history)
        assert len(client.get("/tasks").json()) == 1


def first_criterion(obj, grant, history):
    return plan(obj, grant, history)["task"]["acceptance_criteria"][0]


@pytest.mark.parametrize("seconds", [599, 901, 1799, 1801, True, "1800"])
def test_invalid_time_tiers(seconds):
    obj, _, _ = scenario()
    with pytest.raises(ValueError):
        Objective(**{**obj.model_dump(), "seconds": seconds})
