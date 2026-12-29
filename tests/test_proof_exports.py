"""Proof files can outlive the transaction or travel without their parent folder."""

import json
from pathlib import Path

import pytest

from devops_control_tower import config
from devops_control_tower.db.cwom_models import CWOMEvidencePackModel
from devops_control_tower.worker import pipeline
from tests.test_lease_fencing import _enqueue, _mcp_claim, backend  # noqa: F401
from tests.test_lifecycle_atomicity import _complete, _report
from tests.test_proof_stage import _records, _recover


def _root(run_id):
    return Path(config.settings.dct_trace_root.removeprefix("file://")) / run_id


def _events(root):
    return [
        event
        for event in map(json.loads, (root / "events.jsonl").read_text().splitlines())
        if event["event"] == "evidence_pack_created"
    ]


@pytest.mark.parametrize("experiment", [None, "EXP-TEST", {"id": "EXP-TEST"}])
@pytest.mark.parametrize("verdict", ["pass", "partial", "fail"])
def test_export_identifies_attempt_without_granting_eligibility(
    backend, experiment, verdict  # noqa: F811
):
    criteria = [] if verdict == "pass" else ["one", "two"]
    metadata = {"acceptance_criteria": criteria, "evidence_requirements": ["report"]}
    if experiment:
        metadata["experiment"] = experiment
    task_id = _enqueue(metadata=metadata)
    claim = _mcp_claim(task_id)
    generation = claim["claim_generation"]
    assert _report(task_id, generation)["success"]
    done = _complete(task_id, generation, success=verdict != "fail")
    assert done["success"]
    pack_id = done["evidence_pack"]["id"]
    root = _root(claim["run_id"])
    folder = root / "evidence" / pack_id
    [event] = _events(root)
    files = {p.name: json.loads(p.read_text()) for p in folder.rglob("*.json")}
    assert len(files) == 2 + len(criteria)
    for item in [event, *files.values()]:
        assert item["run_id"] == claim["run_id"]
        assert item["evidence_pack_id"] == pack_id
        assert item["proof_attempt_only"] is True
        if experiment:
            assert item["experiment"] == "EXP-TEST"
            assert item["production_eligible"] is False
        else:
            assert "experiment" not in item
            assert "production_eligible" not in item

    with backend["SM"]() as db:
        pack = db.get(CWOMEvidencePackModel, pack_id)
        result = files["verdict.json"]
        assert event["verdict"] == result["verdict"] == pack.verdict == verdict
        assert result["verdict_reason"] == pack.verdict_reason
        assert ("EXPERIMENTAL" in pack.verdict_reason) == bool(experiment)
        assert files["collected.json"]["evidence_collected"] == pack.evidence_collected
        assert files["collected.json"]["evidence_missing"] == []
        for cr in pack.criteria_results:
            file = files[f"criterion_{cr['index']}.json"]
            assert {k: file[k] for k in cr} == cr


def test_retry_gets_a_distinct_attempt_id(backend, monkeypatch):  # noqa: F811
    tid = _enqueue(metadata={"experiment": "EXP-TEST", "acceptance_criteria": []})
    claim = _mcp_claim(tid)
    assert _report(tid, claim["claim_generation"])["success"]

    def crash(*args, **kwargs):
        raise RuntimeError("after evidence export, before commit")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "apply_review_policy", crash)
        done = _complete(tid, claim["claim_generation"])
    assert done["proof_status"] == "pending"
    rid = claim["run_id"]
    root = _root(rid)
    [first] = _events(root)
    assert _recover(backend) == [rid]
    original, retry = _events(root)
    assert original == first and first["evidence_pack_id"] != retry["evidence_pack_id"]
    with backend["SM"]() as db:
        assert db.get(CWOMEvidencePackModel, first["evidence_pack_id"]) is None
        pack = db.get(CWOMEvidencePackModel, retry["evidence_pack_id"])
        assert pack.evidence_uri.endswith(f"/evidence/{pack.id}/")
    for event in (original, retry):
        key = event["evidence_pack_id"]
        data = json.loads((root / "evidence" / key / "verdict.json").read_text())
        assert data["verdict"] == "pass"
        assert data["evidence_pack_id"] == key
        assert data["proof_attempt_only"] is True
        assert data["production_eligible"] is False


def test_type_only_candidate_survives_completion_and_export(backend):  # noqa: F811
    requirement = "Approval document signed by a second reviewer"
    task_id = _enqueue(
        metadata={"acceptance_criteria": [], "evidence_requirements": [requirement]}
    )
    claim = _mcp_claim(task_id)
    generation = claim["claim_generation"]
    assert _report(task_id, generation, title="Stub Output")["success"]
    done = _complete(task_id, generation)
    assert done["success"] and done["task_status"] == "completed"
    pack_id = done["evidence_pack"]["id"]
    folder = _root(claim["run_id"]) / "evidence" / pack_id
    # The fixture permits automatic approval on pass only.
    backend["restart"]()
    state = _records(backend, claim["run_id"])
    assert state["run"] == state["issue"] == "under_review"
    assert state["reviews"] == []
    with backend["SM"]() as db:
        pack = db.get(CWOMEvidencePackModel, pack_id)
        exported = json.loads((folder / "collected.json").read_text())
        verdict = json.loads((folder / "verdict.json").read_text())
        assert verdict["verdict"] == pack.verdict == "partial"
        assert verdict["summary"] == {
            "checks_passed": 2,
            "checks_failed": 0,
            "checks_skipped": 1,
        }
        assert exported["evidence_missing"] == pack.evidence_missing == []
        assert exported["evidence_collected"] == pack.evidence_collected
        [item] = pack.evidence_collected
        assert item["found"] and item["artifact_uri"] and item["artifact_type"] == "doc"
        assert item["requirement"] == requirement
        assert "Stub Output" in item["notes"] and "person must confirm" in item["notes"]
