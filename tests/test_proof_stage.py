"""
Regression tests for the PR #12 re-review (Codex, 2026-12-01): R1, the proof
stage had no exclusive owner or replay guard; L1, the launch guarantee.

The R1 tests invert Codex's probes (hub
``reports/evidence/dct-pr12-rereview-20261201/test_codex_rereview.py``), which
asserted duplicate evidence/approvals and an overwritten human rejection. They
run on file-backed SQLite and PostgreSQL. Where a competitor must wait for the
proof stage's lock it runs in a thread (``_Concurrent``) and the test checks it
was still blocked while the owner worked. The process-kill tests start a real
Python process, kill it at a transaction boundary with SIGKILL, and inspect and
recover from new sessions.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

import devops_control_tower.worker.loop as loop_module
import devops_control_tower.worker.pipeline as pipeline_module
from devops_control_tower import config
from devops_control_tower.cwom.services import ReviewDecisionService
from devops_control_tower.db.cwom_models import (
    CWOMEvidencePackModel,
    CWOMIssueModel,
    CWOMReviewDecisionModel,
    CWOMRunModel,
)
from devops_control_tower.db.models import TaskModel
from devops_control_tower.worker.prover import Prover
from tests.test_lease_fencing import (  # noqa: F401  (fixtures)
    _enqueue,
    _mcp_claim,
    _task,
    backend,
    clock,
)
from tests.test_lifecycle_atomicity import _complete, _Concurrent, _hold, _report

BLOCKED = 0.5  # seconds a competitor is given to (wrongly) get past the lock


# ----------------------------------------------------------------- helpers
def _claimed(backend):
    tid = _enqueue(budget=300)
    c = _mcp_claim(tid)
    assert _report(tid, c["claim_generation"])["success"]
    return tid, c


def _pending(backend, monkeypatch):
    """An accepted result whose proof stage did not commit (left pending)."""
    tid, c = _claimed(backend)
    with monkeypatch.context() as m:

        def crash(*a, **k):
            raise RuntimeError("proof stage crashed")

        m.setattr(pipeline_module, "complete_proof", crash)
        out = _complete(tid, c["claim_generation"])
    assert out["success"] and out["proof_status"] == "pending", out
    return tid, c


def _recover(backend):
    with backend["SM"]() as s:
        return pipeline_module.recover_pending_proofs(s)


def _records(backend, run_id):
    with backend["SM"]() as s:
        run = s.get(CWOMRunModel, run_id)
        issue = s.get(CWOMIssueModel, run.for_issue_id)
        packs = (
            s.query(CWOMEvidencePackModel)
            .filter(CWOMEvidencePackModel.for_run_id == run_id)
            .all()
        )
        reviews = (
            s.query(CWOMReviewDecisionModel)
            .filter(CWOMReviewDecisionModel.for_run_id == run_id)
            .order_by(CWOMReviewDecisionModel.created_at)
            .all()
        )
        return {
            "run": run.status,
            "issue": issue.status,
            "proof": run.proof_status,
            "packs": [(p.id, p.evidence_uri, p.proof_stage_run_id) for p in packs],
            "reviews": [(r.decision, r.reviewer_id) for r in reviews],
        }


def _reject(backend, run_id):
    with backend["SM"]() as s:
        ep = (
            s.query(CWOMEvidencePackModel)
            .filter(CWOMEvidencePackModel.for_run_id == run_id)
            .one()
        )
        ReviewDecisionService(s).create(
            {
                "for_evidence_pack": {"id": ep.id},
                "for_run": {"id": run_id},
                "for_issue": {"id": ep.for_issue_id},
                "reviewer": {"actor_kind": "human", "actor_id": "independent-reviewer"},
                "decision": "rejected",
                "decision_reason": "Reject this result",
            }
        )


def _evidence_dirs(run_id):
    root = Path(config.settings.jct_trace_root.removeprefix("file://")) / run_id
    ev = root / "evidence"
    return sorted(p.name for p in ev.iterdir() if p.is_dir()) if ev.exists() else []


def _assert_authoritative_files(rec, run_id):
    """The committed pack names its own evidence folder, and that folder
    holds the verdict."""
    [(pack_id, uri, stage_key)] = rec["packs"]
    assert stage_key == run_id
    assert uri.rstrip("/").endswith(f"/evidence/{pack_id}")
    assert (Path(uri.removeprefix("file://")) / "verdict.json").exists()
    return pack_id


# ======================================================= R1: exclusive stage
def test_r1_completion_and_recovery_overlap_prove_once(backend, monkeypatch):
    """Codex probe 1 inverted. Completion A owns the proof stage and is inside
    the prover; recovery B observes the pending run. B waits for A's stage
    lock, then finds it done and does nothing: one pack, one approval."""
    tid, c = _claimed(backend)
    real = Prover.prove
    seen = {}

    def interleave(self, *a, **k):
        if "b" not in seen:
            seen["b"] = _Concurrent(lambda: seen.setdefault("out", _recover(backend)))
            time.sleep(BLOCKED)
            seen["blocked"] = seen["b"].thread.is_alive()
        return real(self, *a, **k)

    monkeypatch.setattr(Prover, "prove", interleave)
    out = _complete(tid, c["claim_generation"])
    seen["b"].join()
    assert out["success"] and "evidence_pack" in out, out
    assert seen["blocked"], "recovery got past the proof stage lock"
    assert seen["b"].error is None and seen["out"] == []
    rec = _records(backend, c["run_id"])
    assert rec["reviews"] == [("approved", "auto-approve")]
    assert (rec["run"], rec["issue"], rec["proof"]) == ("done", "done", "done")
    pack_id = _assert_authoritative_files(rec, c["run_id"])
    assert _evidence_dirs(c["run_id"]) == [pack_id]  # B wrote no evidence


def test_r1_rejection_after_overlapping_stage_stands(backend, monkeypatch):
    """Codex probe 2 inverted, at the probe's pause point (before run_prove,
    now inside the owned stage). Recovery B can't produce evidence while A
    owns the stage, so nothing can be reviewed until A commits. The human
    rejection that follows is final: later recovery and replays change
    nothing."""
    monkeypatch.setattr(config.settings, "jct_review_auto_approve", False)
    tid, c = _claimed(backend)
    real = pipeline_module.run_prove
    seen = {}

    def interleave(*a, **k):
        if "b" not in seen:
            seen["b"] = _Concurrent(lambda: seen.setdefault("out", _recover(backend)))
            time.sleep(BLOCKED)
            seen["blocked"] = seen["b"].thread.is_alive()
        return real(*a, **k)

    monkeypatch.setattr(pipeline_module, "run_prove", interleave)
    out = _complete(tid, c["claim_generation"])
    seen["b"].join()
    assert out["success"] and out["review"]["status"] == "awaiting_manual_review"
    assert seen["blocked"] and seen["b"].error is None and seen["out"] == []
    _reject(backend, c["run_id"])
    assert _recover(backend) == []
    replay = _complete(tid, c["claim_generation"])
    assert not replay["success"]  # the accepted attempt can't be completed twice
    rec = _records(backend, c["run_id"])
    assert rec["reviews"] == [("rejected", "independent-reviewer")]
    assert (rec["run"], rec["issue"], rec["proof"]) == ("failed", "failed", "done")
    assert len(rec["packs"]) == 1


@pytest.mark.parametrize("stale", ["completion", "recovery"])
def test_r1_stale_entrant_resumed_after_human_rejection(backend, monkeypatch, stale):
    """Codex probe 2's outcome, with the stale entrant paused before it takes
    the stage: either the original completion or a recovery pass holding an
    old snapshot of the pending run. Meanwhile another recovery proves and a
    human rejects. The stale entrant resumes, finds the stage done and
    returns the committed outcome without proving or applying policy."""
    monkeypatch.setattr(config.settings, "jct_review_auto_approve", False)
    real = pipeline_module.acquire_proof_stage
    calls = []

    def interleave(db, run_id):
        calls.append(run_id)
        if len(calls) == 1:  # the stale entrant, before taking the stage
            assert _recover(backend) == [run_id]  # second call: real
            _reject(backend, run_id)
        return real(db, run_id)

    if stale == "completion":
        tid, c = _claimed(backend)
        monkeypatch.setattr(pipeline_module, "acquire_proof_stage", interleave)
        out = _complete(tid, c["claim_generation"])
        assert out["success"] and out["proof_already_completed"], out
        assert "review" not in out
    else:
        tid, c = _pending(backend, monkeypatch)
        monkeypatch.setattr(pipeline_module, "acquire_proof_stage", interleave)
        assert _recover(backend) == []
    rec = _records(backend, c["run_id"])
    assert rec["reviews"] == [("rejected", "independent-reviewer")]
    assert (rec["run"], rec["issue"], rec["proof"]) == ("failed", "failed", "done")
    assert len(rec["packs"]) == 1


def test_r1_two_recovery_passes_prove_once(backend, monkeypatch):
    """Two recovery workers select the same pending run. One owns the stage;
    the other waits, then skips it."""
    tid, c = _pending(backend, monkeypatch)
    real = Prover.prove
    seen = {}

    def interleave(self, *a, **k):
        if "b" not in seen:
            seen["b"] = _Concurrent(lambda: seen.setdefault("out", _recover(backend)))
            time.sleep(BLOCKED)
            seen["blocked"] = seen["b"].thread.is_alive()
        return real(self, *a, **k)

    monkeypatch.setattr(Prover, "prove", interleave)
    first = _recover(backend)
    seen["b"].join()
    assert first == [c["run_id"]]
    assert seen["blocked"] and seen["b"].error is None and seen["out"] == []
    rec = _records(backend, c["run_id"])
    assert rec["reviews"] == [("approved", "auto-approve")]
    assert (rec["run"], rec["issue"], rec["proof"]) == ("done", "done", "done")
    pack_id = _assert_authoritative_files(rec, c["run_id"])
    assert _evidence_dirs(c["run_id"]) == [pack_id]


def test_r1_database_refuses_a_second_stage_commit(backend):
    """Backstop: with the stage lock bypassed, the database still refuses a
    second stage pack or policy decision for the run (unique
    proof_stage_run_id); the committed outcome is untouched."""
    tid, c = _claimed(backend)
    assert _complete(tid, c["claim_generation"])["success"]
    before = _records(backend, c["run_id"])
    with backend["SM"]() as s:
        run = s.get(CWOMRunModel, c["run_id"])
        task = s.get(TaskModel, tid)
        with pytest.raises(IntegrityError):
            pipeline_module.run_prove(
                s, run, task, None, commit=False, proof_stage_run_id=run.id
            )
        s.rollback()
        review = (
            s.query(CWOMReviewDecisionModel)
            .filter(CWOMReviewDecisionModel.proof_stage_run_id == run.id)
            .one()
        )
        clone = {col.key: getattr(review, col.key) for col in review.__table__.columns}
        clone["id"] = clone["id"] + "-dup"
        s.add(CWOMReviewDecisionModel(**clone))
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()
    assert _records(backend, c["run_id"]) == before


def test_r1_unrelated_packs_are_not_constrained(backend):
    """The identity applies only to the proof stage's pack: other packs for
    the run (e.g. a future re-evaluation) are still allowed."""
    tid, c = _claimed(backend)
    assert _complete(tid, c["claim_generation"])["success"]
    with backend["SM"]() as s:
        run = s.get(CWOMRunModel, c["run_id"])
        pipeline_module.run_prove(s, run, s.get(TaskModel, tid), None, commit=True)
    assert len(_records(backend, c["run_id"])["packs"]) == 2


def test_r1_failed_stage_leaves_no_authoritative_evidence(backend, monkeypatch):
    """A stage that writes evidence files and then fails rolls back; its
    folder is referenced by nothing. The retry commits its own pack and
    folder."""
    tid, c = _claimed(backend)
    with monkeypatch.context() as m:

        def boom(*a, **k):
            raise RuntimeError("review policy crashed")

        m.setattr(pipeline_module, "apply_review_policy", boom)
        out = _complete(tid, c["claim_generation"])
    assert out["success"] and out["proof_status"] == "pending"
    assert len(_evidence_dirs(c["run_id"])) == 1  # the failed attempt's files
    assert _records(backend, c["run_id"])["packs"] == []
    assert _recover(backend) == [c["run_id"]]
    rec = _records(backend, c["run_id"])
    pack_id = _assert_authoritative_files(rec, c["run_id"])
    assert len(_evidence_dirs(c["run_id"])) == 2 and pack_id in _evidence_dirs(
        c["run_id"]
    )
    assert rec["reviews"] == [("approved", "auto-approve")]


# ===================================================== real process death
def _spawn(code, *args):
    return subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _kill_when_ready(p):
    try:
        line = p.stdout.readline().strip()
        if line != "READY":
            p.kill()
            raise AssertionError(f"child failed: {line} {p.communicate()[1]}")
        p.kill()
        p.communicate(timeout=15)
        assert p.returncode == -9
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate(timeout=15)


def _url(backend):
    return backend["engine"].url.render_as_string(hide_password=False)


def test_kill_before_accept_commit_rolls_back(backend):
    """Codex crash case 1: SIGKILL after finish, before commit."""
    tid = _enqueue(budget=300)
    c = _mcp_claim(tid)
    code = """
import sys, time
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from devops_control_tower import lifecycle as lc
from devops_control_tower.db import models, cwom_models, audit_models
s = Session(create_engine(sys.argv[1]))
lc.finish(s, lc.ClaimToken(sys.argv[2], 'exec-A@test', int(sys.argv[3])), True)
print('READY', flush=True)
time.sleep(60)
"""
    _kill_when_ready(_spawn(code, _url(backend), tid, c["claim_generation"]))
    with backend["SM"]() as s:
        assert s.get(TaskModel, tid).status == "running"
        assert s.get(CWOMRunModel, c["run_id"]).status == "running"


def test_kill_after_accept_recovers_once(backend):
    """Codex crash case 2: SIGKILL after real MCP acceptance, before proof."""
    tid, c = _claimed(backend)
    code = """
import sys, time
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from devops_control_tower import mcp, config
from devops_control_tower.worker import pipeline
mcp._get_db = sessionmaker(bind=create_engine(sys.argv[1]), autoflush=False)
config.settings.jct_actor_id = 'exec-A@test'
config.settings.jct_trace_root = sys.argv[4]
def pause(*a, **k):
    print('READY', flush=True)
    time.sleep(60)
pipeline.complete_proof = pause
mcp.jct_complete_task(task_id=sys.argv[2], success=True, summary='accepted',
                      claim_generation=int(sys.argv[3]))
"""
    _kill_when_ready(
        _spawn(
            code,
            _url(backend),
            tid,
            c["claim_generation"],
            config.settings.jct_trace_root,
        )
    )
    assert _task(backend, tid).status == "completed"
    assert _records(backend, c["run_id"])["proof"] == "pending"
    assert _recover(backend) == [c["run_id"]]
    assert _recover(backend) == []
    rec = _records(backend, c["run_id"])
    assert rec["proof"] == "done" and len(rec["packs"]) == 1
    assert rec["reviews"] == [("approved", "auto-approve")]


def test_kill_while_owning_proof_stage_releases_it(backend, monkeypatch):
    """SIGKILL while a process owns the proof stage (lock held, evidence being
    produced): its transaction dies with it, and recovery then proves once."""
    tid, c = _pending(backend, monkeypatch)
    code = """
import sys, time
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from devops_control_tower.db import models, cwom_models, audit_models
from devops_control_tower.db.cwom_models import CWOMRunModel
from devops_control_tower.db.models import TaskModel
from devops_control_tower.worker import pipeline
def pause(*a, **k):
    print('READY', flush=True)
    time.sleep(60)
pipeline.run_prove = pause
s = Session(create_engine(sys.argv[1]))
run = s.get(CWOMRunModel, sys.argv[2])
pipeline.complete_proof(s, run, s.get(TaskModel, run.task_id), None, 'p', 'p', True)
"""
    _kill_when_ready(_spawn(code, _url(backend), c["run_id"]))
    assert _records(backend, c["run_id"])["proof"] == "pending"
    assert _recover(backend) == [c["run_id"]]
    rec = _records(backend, c["run_id"])
    assert rec["proof"] == "done" and len(rec["packs"]) == 1
    assert rec["reviews"] == [("approved", "auto-approve")]


# ======================================= L1: launch is not execution control
def test_l1_execution_can_start_after_a_hold_its_result_is_discarded(
    backend, monkeypatch
):
    """Documents a limitation, not a guarantee (Codex L1). Registration
    fencing makes the launch transaction and a hold serialize, but a hold that
    commits after registration and before the executor is invoked does not
    stop the invocation: the executor can start with the task already held.
    What DCT guarantees is that the result is discarded: the run is blocked
    and no evidence or review is produced. Stopping or never starting
    execution after a hold needs a launch/termination handshake at the
    execution boundary (contract stage 5)."""
    tid = _enqueue(budget=300)
    w = loop_module.WorkerLoop(executor_type="stub")
    original = w._build_context
    seen = []

    def context(*a, **k):  # launch registration has committed
        _hold(backend, tid)
        return original(*a, **k)

    monkeypatch.setattr(w, "_build_context", context)
    execute = w.executor.execute

    def observe(*a, **k):
        seen.append(_task(backend, tid).status)
        return execute(*a, **k)

    monkeypatch.setattr(w.executor, "execute", observe)
    with backend["SM"]() as s:
        task = w._claim_task(s)
        w._process_task(s, task)
    assert seen == ["held"]  # execution started after the hold
    assert _task(backend, tid).status == "held"
    with backend["SM"]() as s:
        runs = s.query(CWOMRunModel).filter(CWOMRunModel.task_id == tid).all()
        assert [r.status for r in runs] == ["blocked"]
        assert (
            s.query(CWOMEvidencePackModel)
            .filter(CWOMEvidencePackModel.for_run_id == runs[0].id)
            .count()
            == 0
        )
