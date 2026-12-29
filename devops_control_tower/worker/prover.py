"""
DCT Prover - evaluates Run outputs and creates Evidence Packs.

Step 4: Prove → Evidence Pack

v0 Automated Checks:
- Run completed successfully (status=done)
- No execution errors (failure=null)
- Evidence requirements satisfied (artifacts exist)
- Acceptance criteria (marked as "unverified" in v0, v1+ uses LLM)

Verdict Logic:
- FAIL: Run failed or errored
- PARTIAL: Some evidence missing or acceptance criteria unverified
- PASS: All evidence present, nothing unverified, run succeeded
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Set, Tuple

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

# In these phrases an otherwise optional word identifies the action or plan.
# A leading article (e.g. "A migration log") is still optional.
TITLE_PAIRS = frozenset({("opt", "in"), ("sign", "in"), ("plan", "a")})

# Requirement words that allow a match by artifact type instead of title
TYPE_KEYWORDS = {
    "log": frozenset({"test", "tests", "pytest"}),
    "binary": frozenset({"screenshot", "screenshots", "image", "images"}),
    "doc": frozenset({"doc", "docs", "document", "documentation", "readme"}),
}


# Distinct deliverables can also contain a type keyword, e.g. "test patch"
# and "disk image". An explicit title can still identify these by name.
_TEST_DELIVERABLES = frozenset(
    (
        "dataset datasets build builds commit commits patch patches "
        "pr prs link links trace traces"
    ).split()
)
_NONVISUAL_IMAGES = frozenset(
    (
        "container containers docker oci digest digests "
        "disk vm machine firmware boot iso"
    ).split()
)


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


def _choices(words: List[str]) -> Set[Tuple[str, str]]:
    """Explicit alternatives in evidence titles, e.g. sign out or plan B."""
    return {
        (key, label)
        for key, label in zip(words, words[1:])
        if (key in {"sign", "opt"} and label in {"in", "out"})
        or (key == "plan" and len(label) == 1)
    }


def _features(words: List[str]) -> Tuple[Set[str], Set[str]]:
    """Terms in positive and negative phrases. Mixed signals are ambiguous."""
    positive: Set[str] = set()
    negative: Set[str] = set()
    group = None
    for i, word in enumerate(words):
        if word == "with":
            group = positive
        elif word in {"without", "no", "disabled"}:
            group = negative
            # Both "disabled TLS" and "TLS disabled" can appear in titles.
            if word == "disabled" and i and words[i - 1] not in STOP_WORDS:
                negative.add(words[i - 1])
        elif word == "but":
            group = None
        elif group is not None and word not in STOP_WORDS:
            group.add(word)
    return positive, negative


def _conflicts(wanted: List[str], present: List[str]) -> bool:
    """Reject an explicit contradiction even when the type alone fits."""
    offered = _choices(present)
    for key, _ in _choices(wanted) - offered:
        if any(other == key for other, _ in offered):
            return True
    need, exclude = _features(wanted)
    included, absent = _features(present)
    return bool(need & absent or exclude & included)


def _title_fits(requirement: str, title: str) -> bool:
    """Whether the title has every meaningful word of the requirement. Words
    with digits must also follow each other in the same order, so "Phase 1
    step 2" is not "Phase 2 step 1"."""
    wanted, present = _words(requirement), _words(title)
    meaningful = set(wanted) - STOP_WORDS
    if not meaningful or not meaningful <= set(present):
        return False
    # Require the adjacent words, not a stray "in" or "a" elsewhere. This
    # deliberately treats ambiguous "plan a ..." as a possible plan label.
    pairs = TITLE_PAIRS.intersection(zip(wanted, wanted[1:]))
    if pairs and not pairs.issubset(zip(present, present[1:])):
        return False
    if _conflicts(wanted, present):
        return False
    numbers = [w for w in wanted if re.search(r"\d", w)]
    in_title = [w for w in present if re.search(r"\d", w)]
    return any(
        in_title[i : i + len(numbers)] == numbers
        for i in range(len(in_title) - len(numbers) + 1)
    )


def _match_by_type(
    wanted: List[str], artifacts: List[CWOMArtifactModel]
) -> Optional[CWOMArtifactModel]:
    """Find an artifact whose type fits the one kind the requirement names."""
    req_words = set(wanted)
    types = [t for t, keywords in TYPE_KEYWORDS.items() if req_words & keywords]
    if len(types) != 1:
        return None  # no kind named, or unclear which one is meant

    # Only use the requested object for extra exclusions. "Test commit"
    # names a commit, while "test results for a commit" can be a log.
    subject = set()
    for word in wanted:
        if word in {"of", "for", "from", "on", "with", "by"}:
            break
        subject.add(word)
    # In "digest of the container image" the type keyword is in the
    # second phrase. A bare prefix cannot rule out a competing kind.
    if not subject & TYPE_KEYWORDS[types[0]]:
        subject = req_words
    if types[0] == "log" and not subject & {"log", "logs"}:
        if subject & _TEST_DELIVERABLES or (
            "data" in subject and subject & {"set", "sets"}
        ):
            return None
    if subject & {"image", "images"} and subject & _NONVISUAL_IMAGES:
        return None

    for artifact in artifacts:
        if artifact.type != types[0]:
            continue
        if _conflicts(wanted, _words(artifact.title)):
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
    """An item of evidence collected."""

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

        evidence_pack_id = str(uuid.uuid4())

        # Write evidence to this attempt's own folder if store available
        evidence_uri = None
        if trace_store:
            evidence_uri = self._write_evidence(
                trace_store, run, task, result, evidence_pack_id
            )

        # Create EvidencePack record
        evidence_pack = self._create_evidence_pack(
            db=db,
            run=run,
            task=task,
            result=result,
            evidence_uri=evidence_uri,
            commit=commit,
            evidence_pack_id=evidence_pack_id,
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
            matched_by = "Matched artifact"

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
                matched_by = "Matched by artifact type only"

            if found_artifact:
                evidence_collected.append(
                    EvidenceItem(
                        requirement=requirement,
                        index=i,
                        found=True,
                        artifact_uri=found_artifact.uri,
                        artifact_type=found_artifact.type,
                        notes=f"{matched_by}: {found_artifact.title}",
                    )
                )
                checks_passed += 1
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
        elif evidence_missing:
            verdict = "partial"
            verdict_reason = f"Missing evidence: {', '.join(evidence_missing)}"
            if checks_skipped > 0:
                verdict_reason += f" ({checks_skipped} acceptance criteria unverified)"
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

    def _write_evidence(
        self,
        store: TraceStore,
        run: CWOMRunModel,
        task: TaskModel,
        result: ProofResult,
        evidence_pack_id: str,
    ) -> str:
        """Write evidence files to ``evidence/<evidence_pack_id>/``.

        Returns:
            URI to evidence folder
        """
        base = f"evidence/{evidence_pack_id}"
        store.ensure_dir(base)
        store.ensure_dir(f"{base}/criteria")

        # Write verdict.json
        verdict_data = {
            "verdict": result.verdict,
            "verdict_reason": result.verdict_reason,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
            "evaluated_by": {
                "kind": "system",
                "id": self.prover_id,
            },
            "summary": {
                "checks_passed": result.checks_passed,
                "checks_failed": result.checks_failed,
                "checks_skipped": result.checks_skipped,
            },
        }
        store.write_json(f"{base}/verdict.json", verdict_data)

        # Write per-criterion results
        for cr in result.criteria_results:
            criterion_data = {
                "criterion": cr.criterion,
                "index": cr.index,
                "status": cr.status,
                "reason": cr.reason,
                "evidence_refs": cr.evidence_refs,
            }
            store.write_json(
                f"{base}/criteria/criterion_{cr.index}.json", criterion_data
            )

        # Write collected evidence summary
        collected_data = {
            "evidence_collected": [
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
            "evidence_missing": result.evidence_missing,
        }
        store.write_json(f"{base}/collected.json", collected_data)

        # Log event
        store.append_event(
            {
                "event": "evidence_pack_created",
                "evidence_pack_id": evidence_pack_id,
                "verdict": result.verdict,
                "checks_passed": result.checks_passed,
                "checks_failed": result.checks_failed,
                "checks_skipped": result.checks_skipped,
            }
        )

        return f"{store.get_uri()}/{base}/"

    def _create_evidence_pack(
        self,
        db: Session,
        run: CWOMRunModel,
        task: TaskModel,
        result: ProofResult,
        evidence_uri: Optional[str],
        commit: bool = True,
        evidence_pack_id: Optional[str] = None,
        proof_stage_run_id: Optional[str] = None,
    ) -> CWOMEvidencePackModel:
        """Create EvidencePack record in database."""
        evidence_pack_id = evidence_pack_id or str(uuid.uuid4())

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
            evidence_uri=evidence_uri,
            proof_stage_run_id=proof_stage_run_id,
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
