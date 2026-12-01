"""
Shared pipeline functions for prove and review steps.

Used by both WorkerLoop (poll-based executor) and MCP server (agent-based executor).
Extracted from loop.py to avoid duplication.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db.audit_service import AuditService
from ..db.cwom_models import CWOMEvidencePackModel, CWOMIssueModel, CWOMRunModel
from ..db.models import TaskModel
from .prover import Prover
from .storage import TraceStore

logger = logging.getLogger(__name__)


def run_prove(
    db: Session,
    run: CWOMRunModel,
    task: TaskModel,
    store: Optional[TraceStore] = None,
    prover_id: str = "prover-v0",
    commit: bool = True,
    proof_stage_run_id: Optional[str] = None,
) -> CWOMEvidencePackModel:
    """Run the prover and create an EvidencePack.

    This always evaluates and inserts a new pack; it is not a replay guard.
    Exactly-once proof for an accepted result is :func:`complete_proof`'s job:
    it holds the run's proof stage and passes ``proof_stage_run_id``, which
    the database keeps unique (PR #12 re-review R1).

    Args:
        db: Database session (artifacts must be committed before calling)
        run: The CWOM Run to evaluate
        task: The Task associated with this run
        store: Optional TraceStore for writing evidence files
        prover_id: Identifier for this prover instance
        proof_stage_run_id: Set by the proof stage (see above)

    Returns:
        CWOMEvidencePackModel with verdict and evidence
    """
    prover = Prover(prover_id=prover_id)
    evidence_pack = prover.prove(
        db=db,
        run=run,
        task=task,
        trace_store=store,
        commit=commit,
        proof_stage_run_id=proof_stage_run_id,
    )
    logger.info(
        f"Evidence pack {evidence_pack.id} created with verdict: "
        f"{evidence_pack.verdict}"
    )
    return evidence_pack


def apply_review_policy(
    db: Session,
    task: TaskModel,
    run: CWOMRunModel,
    evidence_pack: CWOMEvidencePackModel,
    actor_id: str = "worker",
    trace_id: Optional[str] = None,
    proof_stage_run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply review policy after prove. Does not commit (caller's transaction).

    Call it only from the proof stage (:func:`complete_proof`), which applies
    it once per run, right after acceptance, so it never overrides a later
    human decision (PR #12 re-review R1).

    Auto-approve path: create ReviewDecision(approved), leave done.
    Manual review path: transition Run/Issue to under_review.

    Args:
        db: Database session
        task: The completed task
        run: The CWOM Run
        evidence_pack: The evidence pack from prove step
        actor_id: ID of the actor applying the policy
        trace_id: Trace ID for audit logging

    Returns:
        Dict with keys:
        - status: "auto_approved" | "awaiting_manual_review"
        - review_id: (if auto-approved) ID of the ReviewDecision
        - message: Human-readable status message
    """
    settings = get_settings()
    auto_approve = settings.jct_review_auto_approve
    allowed_verdicts = [
        v.strip() for v in settings.jct_review_auto_approve_verdicts.split(",")
    ]
    verdict_qualifies = evidence_pack.verdict in allowed_verdicts

    from .eligibility import evidence_is_experimental

    if evidence_is_experimental(evidence_pack):
        # Experimental runs are never auto-approved (DEVOPS-CON-11).
        auto_approve = False
    _trace_id = trace_id or task.trace_id

    if auto_approve and verdict_qualifies:
        from ..cwom.services import ReviewDecisionService

        review_service = ReviewDecisionService(db)
        review_data = {
            "for_evidence_pack": {
                "kind": "EvidencePack",
                "id": evidence_pack.id,
            },
            "for_run": {"kind": "Run", "id": run.id},
            "for_issue": {"kind": "Issue", "id": run.for_issue_id},
            "reviewer": {
                "actor_kind": "system",
                "actor_id": "auto-approve",
                "display": "Automatic Review (Policy-Based)",
            },
            "decision": "approved",
            "decision_reason": (f"Auto-approved: verdict={evidence_pack.verdict}"),
            "tags": ["auto-approved", "v0"],
        }

        # Issue must be under_review for service.create to work
        issue = (
            db.query(CWOMIssueModel)
            .filter(CWOMIssueModel.id == run.for_issue_id)
            .first()
        )
        if issue:
            issue.status = "under_review"
            run.status = "under_review"
            db.flush()

        review = review_service.create(
            review_data=review_data,
            actor_kind="system",
            actor_id=actor_id,
            trace_id=_trace_id,
            commit=False,
            proof_stage_run_id=proof_stage_run_id,
        )
        logger.info(
            f"Auto-approved: review {review.id} for evidence pack "
            f"{evidence_pack.id}"
        )
        return {
            "status": "auto_approved",
            "review_id": review.id,
            "message": f"Auto-approved with verdict={evidence_pack.verdict}",
        }
    else:
        # Manual review: transition Run/Issue to under_review
        logger.info(
            f"Evidence pack {evidence_pack.id} requires manual review "
            f"(verdict: {evidence_pack.verdict})"
        )

        issue = (
            db.query(CWOMIssueModel)
            .filter(CWOMIssueModel.id == run.for_issue_id)
            .first()
        )

        old_run_status = run.status
        run.status = "under_review"
        run.updated_at = datetime.now(timezone.utc)

        audit = AuditService(db, commit=False)
        audit.log_status_change(
            entity_kind="Run",
            entity_id=run.id,
            old_status=old_run_status,
            new_status="under_review",
            actor_kind="system",
            actor_id=actor_id,
            note="Awaiting manual review",
            trace_id=_trace_id,
        )

        if issue:
            old_issue_status = issue.status
            issue.status = "under_review"
            issue.updated_at = datetime.now(timezone.utc)

            audit.log_status_change(
                entity_kind="Issue",
                entity_id=issue.id,
                old_status=old_issue_status,
                new_status="under_review",
                actor_kind="system",
                actor_id=actor_id,
                note="Awaiting manual review",
                trace_id=_trace_id,
            )

        logger.info(
            f"Run {run.id} and Issue "
            f"{issue.id if issue else 'N/A'} set to under_review"
        )
        return {
            "status": "awaiting_manual_review",
            "message": (
                f"Verdict={evidence_pack.verdict} requires manual review. "
                f"Use POST /cwom/reviews or jct_submit_review to decide."
            ),
        }


PROOF_PENDING = "pending"
PROOF_DONE = "done"


class ProofStageSkipped(Exception):
    """The run's proof stage can't run: its task/run binding is inconsistent."""


def acquire_proof_stage(db: Session, run_id: str) -> bool:
    """Take the run's proof stage for the current transaction.

    A conditional no-op UPDATE that matches only while ``proof_status`` is
    ``pending``. It write-locks the run row (PostgreSQL) or the database
    (SQLite) until the caller commits or rolls back, so every entrant (MCP
    completion, WorkerLoop completion, any number of recovery passes) is
    serialized on it. A waiter re-evaluates the condition after the owner
    commits ``done`` and matches nothing. Returns whether this transaction
    owns the stage (PR #12 re-review R1).
    """
    result = db.execute(
        update(CWOMRunModel)
        .where(
            CWOMRunModel.id == run_id,
            CWOMRunModel.proof_status == PROOF_PENDING,
        )
        .values(proof_status=CWOMRunModel.proof_status)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _completed_outcome(db: Session, run_id: str) -> Dict[str, Any]:
    """What a non-owner reports: the stage's committed outcome, unchanged."""
    pack = (
        db.query(CWOMEvidencePackModel)
        .filter(CWOMEvidencePackModel.proof_stage_run_id == run_id)
        .first()
    )
    run = db.get(CWOMRunModel, run_id)
    return {
        "evidence_pack": pack,
        "already_completed": True,
        "proof_status": run.proof_status if run is not None else None,
        "run_status": run.status if run is not None else None,
    }


def complete_proof(
    db: Session,
    run: CWOMRunModel,
    task: TaskModel,
    store: Optional[TraceStore],
    prover_id: str,
    actor_id: str,
    review: bool,
) -> Dict[str, Any]:
    """The proof stage after a result was accepted: owned, once, one transaction.

    1. :func:`acquire_proof_stage` takes the run's stage, or reports that it
       is no longer pending: then the committed outcome is returned as is
       (``already_completed``) and nothing is proved or reviewed again.
    2. Under the stage lock, run and task are re-read; the binding
       (task, claim generation, finished task) is checked.
    3. Evidence (files under ``evidence/<pack id>/``), the review policy
       (only for a successful result whose run is still ``done``), audit, and
       ``proof_status = "done"`` commit together. The stage pack and policy
       decision carry ``proof_stage_run_id``, unique in the database.

    On any error everything rolls back and the run stays ``pending`` for
    :func:`recover_pending_proofs`. Because the stage completes exactly once,
    a review made after it (e.g. a human rejection) is never overwritten.
    """
    run_id = run.id
    try:
        if not acquire_proof_stage(db, run_id):
            db.rollback()
            return _completed_outcome(db, run_id)

        db.refresh(run)
        db.refresh(task)
        if (
            run.task_id != str(task.id)
            or (task.claim_generation or 0) != run.claim_generation
            or task.status not in ("completed", "failed")
        ):
            raise ProofStageSkipped(
                f"run {run_id} is not the finished attempt of task {task.id}"
            )

        evidence_pack = run_prove(
            db=db,
            run=run,
            task=task,
            store=store,
            prover_id=prover_id,
            commit=False,
            proof_stage_run_id=run_id,
        )
        out: Dict[str, Any] = {"evidence_pack": evidence_pack}
        if review and task.status == "completed" and run.status == "done":
            out["review"] = apply_review_policy(
                db=db,
                task=task,
                run=run,
                evidence_pack=evidence_pack,
                actor_id=actor_id,
                trace_id=task.trace_id,
                proof_stage_run_id=run_id,
            )
        run.proof_status = PROOF_DONE
        db.commit()
        return out
    except Exception:
        db.rollback()
        raise


def recover_pending_proofs(db: Session, actor_id: str = "proof-recovery") -> list:
    """Retry the proof stage for accepted results whose proof didn't commit.

    Safe to run concurrently with completions and other recovery passes: each
    candidate goes through :func:`complete_proof`, which owns the stage or
    skips it. The candidate list is only a snapshot. Returns the run IDs this
    call proved.
    """
    from ..config import get_settings
    from .storage import create_trace_store

    done = []
    pending = (
        db.query(CWOMRunModel.id, CWOMRunModel.task_id)
        .filter(CWOMRunModel.proof_status == PROOF_PENDING)
        .all()
    )
    for run_id, task_id in pending:
        run = db.get(CWOMRunModel, run_id)
        task = db.get(TaskModel, task_id) if task_id else None
        if run is None or task is None:
            continue
        try:
            store = create_trace_store(get_settings().jct_trace_root, run_id)
            out = complete_proof(
                db,
                run,
                task,
                store,
                prover_id=actor_id,
                actor_id=actor_id,
                review=True,
            )
            if not out.get("already_completed"):
                done.append(run_id)
        except ProofStageSkipped as exc:
            logger.debug("Proof recovery skipped run %s: %s", run_id, exc)
        except Exception as exc:
            logger.warning("Proof recovery failed for run %s: %s", run_id, exc)
    return done
