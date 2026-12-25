"""The Fluxion issue reference and the attestation report (DEVOPS-CON-6)."""

import json
import uuid

import pytest

from devops_control_tower import mcp as dct_mcp
from devops_control_tower.db.cwom_models import CWOMRunModel
from devops_control_tower.db.models import TaskModel
from devops_control_tower.worker.loop import WorkerLoop
from tests.conftest import TestSessionLocal, auth_as


@pytest.fixture(autouse=True)
def use_test_db(monkeypatch, tmp_path):
    from devops_control_tower import config

    monkeypatch.setattr(dct_mcp, "_session_factory", TestSessionLocal)
    monkeypatch.setattr(config.settings, "dct_trace_root", f"file://{tmp_path}")
    monkeypatch.setattr(config.settings, "dct_actor_id", "Executor@pytest")


def enqueue(client, payload, **extra):
    payload = {**payload, "idempotency_key": str(uuid.uuid4()), **extra}
    return client.post("/tasks/enqueue", json=payload)


class TestReference:
    @pytest.mark.parametrize("issue", ["FLX-106", "DEVOPS-CON-6", "ECOSYSTEM--1"])
    def test_rest_intake_stores_and_returns_it(self, client, valid_task_payload, issue):
        response = enqueue(client, valid_task_payload, fluxion_issue=issue)
        assert response.status_code == 201, response.text
        task_id = response.json()["task_id"]
        assert client.get(f"/tasks/{task_id}").json()["fluxion_issue"] == issue
        with TestSessionLocal() as db:
            assert db.get(TaskModel, uuid.UUID(task_id)).fluxion_issue == issue

    @pytest.mark.parametrize(
        "issue",
        ["", "flx-1", "FLX", "FLX-", "FLX-1x", "1-1", "FLX-1\n", " FLX-1", "A" * 70],
    )
    def test_malformed_identifiers_are_refused(self, client, valid_task_payload, issue):
        response = enqueue(client, valid_task_payload, fluxion_issue=issue)
        assert response.status_code == 422

    def test_it_is_optional(self, client, valid_task_payload):
        response = enqueue(client, valid_task_payload)
        assert response.status_code == 201
        assert response.json()["task"]["fluxion_issue"] is None

    def test_mcp_refuses_a_malformed_identifier(self):
        result = json.loads(
            dct_mcp.dct_enqueue_task(
                objective="Check the link",
                operation="analysis",
                target_repo="testorg/repo",
                fluxion_issue="not an issue",
            )
        )
        assert result["success"] is False

    def test_the_worker_copies_it_to_its_run(self, client, valid_task_payload):
        body = enqueue(client, valid_task_payload, fluxion_issue="FLX-106").json()
        worker = WorkerLoop()
        while worker._poll_and_process():  # other tests may have queued tasks too
            pass
        with TestSessionLocal() as db:
            runs = db.query(CWOMRunModel).filter_by(task_id=body["task_id"]).all()
            assert [r.fluxion_issue for r in runs] == ["FLX-106"]


def mcp_run_for(issue):
    """Enqueue, claim, report and complete a task over MCP. Returns the run id."""
    task = json.loads(
        dct_mcp.dct_enqueue_task(
            objective="Check the link",
            operation="analysis",
            target_repo="testorg/repo",
            fluxion_issue=issue,
        )
    )
    assert task["success"], task
    queued = json.loads(dct_mcp.dct_list_tasks(limit=50))["tasks"]
    assert issue in [t["fluxion_issue"] for t in queued]
    claim = json.loads(dct_mcp.dct_claim_task(task["task_id"]))
    assert claim["success"], claim
    held = {"task_id": task["task_id"], "claim_generation": claim["claim_generation"]}
    artifact = json.loads(
        dct_mcp.dct_report_artifact(
            title="findings", artifact_type="doc", content="abc", **held
        )
    )
    assert artifact["success"], artifact
    done = json.loads(dct_mcp.dct_complete_task(success=True, summary="ok", **held))
    assert done["success"], done
    return done["run_id"], done["evidence_pack"]["id"], artifact


class TestAttestation:
    def test_report_after_review(self, client):
        run_id, pack_id, artifact = mcp_run_for("DEVOPS-CON-6")

        # Nothing to attest before the review
        assert client.get(f"/cwom/runs/{run_id}/attestation").status_code == 409
        before = json.loads(dct_mcp.dct_get_run(run_id))["run"]
        assert before["fluxion_issue"] == "DEVOPS-CON-6"
        assert before["attestation"] is None

        issue_id = before["for_issue"]["id"]
        review = client.post(
            "/cwom/reviews",
            headers=auth_as("Reviewer@pytest"),
            json={
                "for_evidence_pack": {"kind": "EvidencePack", "id": pack_id},
                "for_run": {"kind": "Run", "id": run_id},
                "for_issue": {"kind": "Issue", "id": issue_id},
                "reviewer": {"actor_kind": "agent", "actor_id": "ignored"},
                "decision": "approved",
                "decision_reason": "checked",
            },
        )
        assert review.status_code == 201, review.text

        report = client.get(f"/cwom/runs/{run_id}/attestation").json()
        assert report["fluxion_issue"] == "DEVOPS-CON-6"
        assert report["run"]["id"] == run_id
        assert report["run"]["executor_id"] == "Executor@pytest"
        assert report["evidence_pack"]["id"] == pack_id
        assert report["evidence_pack"]["verdict"]
        assert report["review"]["id"] == review.json()["review"]["id"]
        assert report["review"]["reviewer_id"] == "Reviewer@pytest"
        assert report["artifacts"][0]["digest"] == artifact["digest"]
        assert report["report_digest"].startswith("sha256:")

        # MCP gives the same report, and the digest is stable and covers it
        assert json.loads(dct_mcp.dct_get_run(run_id))["run"]["attestation"] == report
        with TestSessionLocal() as db:
            db.get(CWOMRunModel, run_id).status = "failed"
            db.commit()
        changed = client.get(f"/cwom/runs/{run_id}/attestation").json()
        assert changed["report_digest"] != report["report_digest"]

        # DCT's own issue says what its status means
        issue = client.get(f"/cwom/issues/{issue_id}").json()
        assert issue["status_scope"] == "dct_execution"

    def test_unknown_run_is_404(self, client):
        assert client.get("/cwom/runs/nope/attestation").status_code == 404
