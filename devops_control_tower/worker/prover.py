"""
DCT Prover - evaluates Run outputs and creates Evidence Packs.

Step 4: Prove → Evidence Pack

v0 Automated Checks:
- Run completed successfully (status=done)
- No execution errors (failure=null)
- Evidence requirements matched by title (type alone needs confirmation)
- Acceptance criteria (marked as "unverified" in v0, v1+ uses LLM)

Verdict Logic:
- FAIL: Run failed or errored
- PARTIAL: Missing or type-only evidence, or unverified acceptance criteria
- PASS: All required titles matched, nothing unverified, run succeeded
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy.orm import Session

from ..db.audit_service import AuditService
from ..db.cwom_models import (
    CWOMArtifactModel,
    CWOMContextPacketModel,
    CWOMEvidencePackModel,
    CWOMRunModel,
)
from ..db.models import TaskModel
from .storage import TraceStore

logger = logging.getLogger(__name__)

# Words that say nothing about which artifact a requirement asks for
STOP_WORDS = frozenset("a an and by for from in of on the to with".split())

# Requirement words that allow a match by artifact type instead of title
TYPE_KEYWORDS = {
    "log": frozenset({"test", "tests", "pytest"}),
    "binary": frozenset({"screenshot", "screenshots", "image", "images"}),
    "doc": frozenset({"doc", "docs", "document", "documentation", "readme"}),
}


# Check the type and subtype (RFC 6838 section 4.2), not file contents or
# registration. Parameters after the first semicolon do not name the type.
_IMAGE_TYPE = re.compile(
    r"image/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}", re.IGNORECASE | re.ASCII
)


# A version or date such as 1.1, v2.0.1 or 2026-01-12 is one word, and so is C++.
# Otherwise punctuation and "_" separate words.
_WORD = re.compile(r"[^\W_]*\d(?:[._:-]\d+)+|[^\W_]+(?:[+#]+(?![^\W_]))?")


def _words(text: str) -> List[str]:
    """Split text into lowercase whole words, in order."""
    return _WORD.findall(text.lower())


def _title_fits(requirement: str, title: str) -> bool:
    """Whether the title has every meaningful word of the requirement. Words
    with digits must also follow each other in the same order, so "Phase 1
    step 2" is not "Phase 2 step 1"."""
    wanted, present = _words(requirement), _words(title)
    meaningful = set(wanted) - STOP_WORDS
    if not meaningful or not meaningful <= set(present):
        return False
    numbers = [w for w in wanted if re.search(r"\d", w)]
    in_title = [w for w in present if re.search(r"\d", w)]
    return any(
        in_title[i : i + len(numbers)] == numbers
        for i in range(len(in_title) - len(numbers) + 1)
    )


def _match_by_type(
    words: List[str], artifacts: List[CWOMArtifactModel]
) -> Optional[CWOMArtifactModel]:
    """Suggest a candidate for human confirmation, never proof on its own."""
    req_words = set(words)
    types = [t for t, keywords in TYPE_KEYWORDS.items() if req_words & keywords]
    if len(types) != 1:
        # In "screenshot of the documentation page" the document is the
        # subject. Merely mentioning screenshots or asking for two things
        # does not resolve a mixed request.
        phrase = words[1:] if words and words[0] in {"a", "the"} else words
        if (
            set(types) != {"binary", "doc"}
            or len(phrase) < 3
            or phrase[0] not in {"screenshot", "screenshots"}
            or phrase[1] != "of"
            or req_words & {"and", "or", "plus", "with", "without"}
        ):
            return None
        types = ["binary"]
    for artifact in artifacts:
        if artifact.type != types[0]:
            continue
        # "binary" covers any file; only an image can be a screenshot
        if artifact.type == "binary":
            media = (artifact.media_type or "").partition(";")[0].rstrip(" \t")
            if not _IMAGE_TYPE.fullmatch(media):
                continue
        return artifact
    return None


@dataclass
class CriterionResult:
    """Result of evaluating a single acceptance criterion."""

    criterion: str
    index: int
    status: str  # "satisfied", "not_satisfied", "unverified", "skipped"
    reason: Optional[str] = None
    evidence_refs: List[str] = field(default_factory=list)


@dataclass
class EvidenceItem:
    """An artifact can be found without satisfying the requirement."""

    requirement: str
    index: int
    found: bool
    artifact_uri: Optional[str] = None
    artifact_type: Optional[str] = None
    notes: Optional[str] = None


@dataclass
class ProofResult:
    """Result of the prove phase."""

    verdict: str  # "pass", "fail", "partial", "pending"
    verdict_reason: str
    criteria_results: List[CriterionResult]
    evidence_collected: List[EvidenceItem]
    evidence_missing: List[str]
    checks_passed: int
    checks_failed: int
    checks_skipped: int


class Prover:
    """Evaluates Run outputs and creates Evidence Packs.

    v0: Automated checks only
    - Check run status
    - Check for evidence artifacts
    - Mark acceptance criteria as "unverified" (v1 will use LLM)
    """

    def __init__(self, prover_id: Optional[str] = None):
        """Initialize prover.

        Args:
            prover_id: Unique identifier for this prover instance
        """
        self.prover_id = prover_id or f"prover-{uuid.uuid4().hex[:8]}"
        logger.info(f"Prover initialized: {self.prover_id}")

    def prove(
        self,
        db: Session,
        run: CWOMRunModel,
        task: TaskModel,
        trace_store: Optional[TraceStore] = None,
        commit: bool = True,
        proof_stage_run_id: Optional[str] = None,
    ) -> CWOMEvidencePackModel:
        """Evaluate a Run and create an Evidence Pack.

        ``commit=False`` flushes instead, so the evidence pack commits with the
        caller's proof stage (review C1). ``proof_stage_run_id`` marks the pack
        as the proof stage's pack for that run: the database allows only one
        (re-review R1).

        Evidence files go to ``evidence/<pack id>/``, a folder only this
        attempt writes. A proof attempt that loses (rolls back, or is
        superseded) cannot overwrite the files of the pack that committed;
        the committed pack's ``evidence_uri`` names its own folder.

        Args:
            db: Database session
            run: The CWOM Run to evaluate
            task: The Task associated with this run
            trace_store: Optional TraceStore for writing evidence files

        Returns:
            CWOMEvidencePackModel with verdict and evidence
        """
        logger.info(f"Proving run {run.id} for task {task.id}")

        # Get acceptance criteria and evidence requirements from task/context
        acceptance_criteria = self._get_acceptance_criteria(db, run, task)
        evidence_requirements = self._get_evidence_requirements(db, run, task)

        # Collect artifacts produced by this run
        artifacts = self._get_run_artifacts(db, run)

        # Perform checks
        result = self._evaluate(
            run=run,
            acceptance_criteria=acceptance_criteria,
            evidence_requirements=evidence_requirements,
            artifacts=artifacts,
        )

        evidence_pack = self._create_evidence_pack(
            db=db,
            run=run,
            task=task,
            result=result,
            trace_store=trace_store,
            commit=commit,
            proof_stage_run_id=proof_stage_run_id,
        )

        logger.info(
            f"Evidence pack created: {evidence_pack.id}, verdict={result.verdict}"
        )

        return evidence_pack

    def _get_acceptance_criteria(
        self, db: Session, run: CWOMRunModel, task: TaskModel
    ) -> List[str]:
        """Get acceptance criteria from task metadata or context packet."""
        # First check task metadata
        task_meta = task.task_metadata or {}
        if "acceptance_criteria" in task_meta:
            return task_meta["acceptance_criteria"]

        # Check context packet meta
        context_packet = (
            db.query(CWOMContextPacketModel)
            .filter(CWOMContextPacketModel.for_issue_id == run.for_issue_id)
            .first()
        )

        if context_packet and context_packet.meta:
            meta = context_packet.meta
            if "acceptance_criteria" in meta:
                return meta["acceptance_criteria"]

        return []

    def _get_evidence_requirements(
        self, db: Session, run: CWOMRunModel, task: TaskModel
    ) -> List[str]:
        """Get evidence requirements from task metadata or context packet."""
        # First check task metadata
        task_meta = task.task_metadata or {}
        if "evidence_requirements" in task_meta:
            return task_meta["evidence_requirements"]

        # Check context packet meta
        context_packet = (
            db.query(CWOMContextPacketModel)
            .filter(CWOMContextPacketModel.for_issue_id == run.for_issue_id)
            .first()
        )

        if context_packet and context_packet.meta:
            meta = context_packet.meta
            if "evidence_requirements" in meta:
                return meta["evidence_requirements"]

        return []

    def _get_run_artifacts(
        self, db: Session, run: CWOMRunModel
    ) -> List[CWOMArtifactModel]:
        """Get all artifacts produced by this run."""
        return (
            db.query(CWOMArtifactModel)
            .filter(CWOMArtifactModel.produced_by_id == run.id)
            .all()
        )

    def _evaluate(
        self,
        run: CWOMRunModel,
        acceptance_criteria: List[str],
        evidence_requirements: List[str],
        artifacts: List[CWOMArtifactModel],
    ) -> ProofResult:
        """Perform automated checks and produce proof result.

        v0 checks:
        1. Run status is 'done'
        2. No failure recorded
        3. Evidence requirements have matching artifacts
        4. Acceptance criteria marked as 'unverified' (v1 will evaluate)
        """
        checks_passed = 0
        checks_failed = 0
        checks_skipped = 0

        criteria_results: List[CriterionResult] = []
        evidence_collected: List[EvidenceItem] = []
        evidence_missing: List[str] = []
        type_only: List[str] = []

        # Check 1: Run status
        run_succeeded = run.status == "done"
        if run_succeeded:
            checks_passed += 1
        else:
            checks_failed += 1

        # Check 2: No failure
        has_failure = run.failure is not None
        if not has_failure:
            checks_passed += 1
        else:
            checks_failed += 1

        # Check 3: Evidence requirements
        artifact_map = {a.title.lower(): a for a in artifacts}

        for i, requirement in enumerate(evidence_requirements):
            req_lower = requirement.lower()

            # Try to match by title, then by type
            found_artifact = None
            by_type = False

            # Check exact title match
            if req_lower in artifact_map:
                found_artifact = artifact_map[req_lower]

            # Check for a title with all meaningful words of the requirement
            if not found_artifact:
                for title, artifact in artifact_map.items():
                    if _title_fits(requirement, title):
                        found_artifact = artifact
                        break

            # Check for type matches (e.g., "pytest output" -> "log" type)
            if not found_artifact:
                found_artifact = _match_by_type(_words(requirement), artifacts)
                by_type = found_artifact is not None

            if found_artifact:
                if by_type:
                    notes = (
                        f"Matched by artifact type only: {found_artifact.title}. "
                        "A person must confirm that it meets the requirement."
                    )
                    type_only.append(requirement)
                    checks_skipped += 1
                else:
                    notes = f"Matched artifact: {found_artifact.title}"
                    checks_passed += 1
                evidence_collected.append(
                    EvidenceItem(
                        requirement=requirement,
                        index=i,
                        found=True,
                        artifact_uri=found_artifact.uri,
                        artifact_type=found_artifact.type,
                        notes=notes,
                    )
                )
            else:
                evidence_collected.append(
                    EvidenceItem(
                        requirement=requirement,
                        index=i,
                        found=False,
                        notes="No matching artifact found",
                    )
                )
                evidence_missing.append(requirement)
                checks_failed += 1

        # Check 4: Acceptance criteria (v0: mark as unverified)
        for i, criterion in enumerate(acceptance_criteria):
            criteria_results.append(
                CriterionResult(
                    criterion=criterion,
                    index=i,
                    status="unverified",
                    reason=(
                        "v0: Automated verification not available. "
                        "Requires LLM evaluation in v1."
                    ),
                )
            )
            checks_skipped += 1

        # Determine verdict
        if not run_succeeded or has_failure:
            verdict = "fail"
            verdict_reason = (
                f"Run {'failed' if has_failure else 'did not complete successfully'}"
            )
            if has_failure and isinstance(run.failure, dict):
                verdict_reason += f": {run.failure.get('message', 'Unknown error')}"
        elif evidence_missing or type_only:
            verdict = "partial"
            reasons = []
            if evidence_missing:
                reasons.append(f"Missing evidence: {', '.join(evidence_missing)}")
            if type_only:
                reasons.append(
                    f"A person must confirm type-only matches: {', '.join(type_only)}"
                )
            verdict_reason = ". ".join(reasons)
            if criteria_results:
                verdict_reason += (
                    f" ({len(criteria_results)} acceptance criteria unverified)"
                )
        elif checks_skipped > 0:
            verdict = "partial"
            verdict_reason = (
                "All automated checks passed, but "
                f"{checks_skipped} acceptance criteria unverified"
            )
        else:
            verdict = "pass"
            verdict_reason = "All automated checks passed"

        return ProofResult(
            verdict=verdict,
            verdict_reason=verdict_reason,
            criteria_results=criteria_results,
            evidence_collected=evidence_collected,
            evidence_missing=evidence_missing,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            checks_skipped=checks_skipped,
        )

    def _write_evidence(self, store: TraceStore, pack: CWOMEvidencePackModel) -> str:
        """Export one proof attempt. Its database transaction can still roll back."""
        base = f"evidence/{pack.id}"
        store.ensure_dir(base)
        store.ensure_dir(f"{base}/criteria")

        # Each file can be read separately. Only the experimental exclusion
        # is permanent. Other eligibility depends on the current review.
        scope = {
            "run_id": pack.for_run_id,
            "evidence_pack_id": pack.id,
            "proof_attempt_only": True,
        }
        if pack.meta.get("experiment"):
            scope.update(experiment=pack.meta["experiment"], production_eligible=False)

        counts = {
            "checks_passed": pack.checks_passed,
            "checks_failed": pack.checks_failed,
            "checks_skipped": pack.checks_skipped,
        }
        store.write_json(
            f"{base}/verdict.json",
            {
                **scope,
                "verdict": pack.verdict,
                "verdict_reason": pack.verdict_reason,
                "evaluated_at": datetime.now(timezone.utc).isoformat(),
                "evaluated_by": {
                    "kind": pack.evaluated_by_kind,
                    "id": pack.evaluated_by_id,
                },
                "summary": counts,
            },
        )
        for criterion in pack.criteria_results:
            store.write_json(
                f"{base}/criteria/criterion_{criterion['index']}.json",
                {**criterion, **scope},
            )
        store.write_json(
            f"{base}/collected.json",
            {
                **scope,
                "evidence_collected": pack.evidence_collected,
                "evidence_missing": pack.evidence_missing,
            },
        )
        store.append_event(
            {
                "event": "evidence_pack_created",
                **scope,
                "verdict": pack.verdict,
                **counts,
            }
        )
        return f"{store.get_uri()}/{base}/"

    def _create_evidence_pack(
        self,
        db: Session,
        run: CWOMRunModel,
        task: TaskModel,
        result: ProofResult,
        trace_store: Optional[TraceStore],
        commit: bool = True,
        proof_stage_run_id: Optional[str] = None,
    ) -> CWOMEvidencePackModel:
        """Create EvidencePack record in database."""
        evidence_pack_id = str(uuid.uuid4())

        from .eligibility import EXPERIMENTAL_TAG, experiment_id

        exp = experiment_id(task.task_metadata)
        verdict_reason = result.verdict_reason
        tags: list = []
        meta: dict = {}
        if exp:
            verdict_reason = (
                f"[EXPERIMENTAL {exp}: not production evidence] {verdict_reason}"
            )
            tags = [EXPERIMENTAL_TAG]
            meta = {"experiment": exp, "production_eligible": False}

        evidence_pack = CWOMEvidencePackModel(
            id=evidence_pack_id,
            kind="EvidencePack",
            trace_id=task.trace_id,
            for_run_id=run.id,
            for_run_kind="Run",
            for_issue_id=run.for_issue_id,
            for_issue_kind="Issue",
            verdict=result.verdict,
            verdict_reason=verdict_reason,
            tags=tags,
            meta=meta,
            evaluated_by_kind="system",
            evaluated_by_id=self.prover_id,
            criteria_results=[
                {
                    "criterion": cr.criterion,
                    "index": cr.index,
                    "status": cr.status,
                    "reason": cr.reason,
                    "evidence_refs": cr.evidence_refs,
                }
                for cr in result.criteria_results
            ],
            evidence_collected=[
                {
                    "requirement": e.requirement,
                    "index": e.index,
                    "found": e.found,
                    "artifact_uri": e.artifact_uri,
                    "artifact_type": e.artifact_type,
                    "notes": e.notes,
                }
                for e in result.evidence_collected
            ],
            evidence_missing=result.evidence_missing,
            checks_passed=result.checks_passed,
            checks_failed=result.checks_failed,
            checks_skipped=result.checks_skipped,
            proof_stage_run_id=proof_stage_run_id,
        )

        # Serialize the same classified pack that will be inserted. Preserve
        # the existing order: export first, then persist in the caller's stage.
        if trace_store:
            evidence_pack.evidence_uri = self._write_evidence(
                trace_store, evidence_pack
            )

        db.add(evidence_pack)

        # Audit log
        audit = AuditService(db, commit=commit)
        audit.log_create(
            entity_kind="EvidencePack",
            entity_id=evidence_pack_id,
            after=evidence_pack.to_dict(),
            actor_kind="system",
            actor_id=self.prover_id,
            note=f"Evidence pack created with verdict: {result.verdict}",
            trace_id=task.trace_id,
        )

        if commit:
            db.commit()
        else:
            db.flush()

        return evidence_pack
