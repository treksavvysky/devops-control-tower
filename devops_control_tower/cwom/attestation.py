"""
What a Fluxion attestor needs to know about a reviewed run (DEVOPS-CON-6).

Fluxion governs work: only it decides whether an issue is done. DCT governs
attempts at that work. This report is DCT's side of the handover: which run,
which evidence, who reviewed it, and digests to check it all against. DCT
doesn't send it anywhere or write to Fluxion; an attestor reads it and cites it.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from ..db.cwom_models import (
    CWOMArtifactModel,
    CWOMEvidencePackModel,
    CWOMReviewDecisionModel,
    CWOMRunModel,
)


def attestation_report(db: Session, run: CWOMRunModel) -> Optional[Dict[str, Any]]:
    """The report for a run's latest review, or None if it has no review yet.

    ``report_digest`` covers every other field, so a citation of it stops
    matching if anything reported here changes later (e.g. a new review).
    """
    from ..worker.eligibility import production_eligibility
    from .services import run_executor_id

    review = (
        db.query(CWOMReviewDecisionModel)
        .filter(CWOMReviewDecisionModel.for_run_id == run.id)
        .order_by(
            CWOMReviewDecisionModel.reviewed_at.desc(),
            CWOMReviewDecisionModel.id.desc(),
        )
        .first()
    )
    if review is None:
        return None
    pack = db.get(CWOMEvidencePackModel, review.for_evidence_pack_id)
    artifacts = (
        db.query(CWOMArtifactModel)
        .filter(CWOMArtifactModel.produced_by_id == run.id)
        .order_by(CWOMArtifactModel.created_at, CWOMArtifactModel.id)
        .all()
    )

    report: Dict[str, Any] = {
        "fluxion_issue": run.fluxion_issue,
        "run": {
            "id": run.id,
            "status": run.status,
            "executor_id": run_executor_id(run),
            "task_id": run.task_id,
            "claim_generation": run.claim_generation,
            "artifact_root_uri": run.artifact_root_uri,
        },
        "evidence_pack": {
            "id": pack.id,
            "verdict": pack.verdict,
            "verdict_reason": pack.verdict_reason,
            "checks_passed": pack.checks_passed,
            "checks_failed": pack.checks_failed,
            "checks_skipped": pack.checks_skipped,
            "criteria_results": pack.criteria_results,
            "evidence_missing": pack.evidence_missing,
            "evidence_uri": pack.evidence_uri,
        },
        "review": {
            "id": review.id,
            "decision": review.decision,
            "decision_reason": review.decision_reason,
            "reviewer_kind": review.reviewer_kind,
            "reviewer_id": review.reviewer_id,
            "reviewed_at": review.reviewed_at.isoformat(),
        },
        "artifacts": [
            {
                "id": a.id,
                "title": a.title,
                "uri": a.uri,
                "digest": a.digest,  # None for artifacts DCT only has a link to
                "size_bytes": a.size_bytes,
            }
            for a in artifacts
        ],
        "production_eligibility": production_eligibility(db, pack),
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    report["report_digest"] = f"sha256:{digest}"
    return report
