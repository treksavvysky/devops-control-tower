"""Verdict logic of the prover (DEVOPS-CON-27)."""

import pytest

from devops_control_tower.db.cwom_models import CWOMRunModel
from devops_control_tower.worker.prover import Prover


def _evaluate(status="done", failure=None, criteria=(), evidence=()):
    return Prover()._evaluate(
        run=CWOMRunModel(status=status, failure=failure),
        acceptance_criteria=list(criteria),
        evidence_requirements=list(evidence),
        artifacts=[],
    )


def test_nothing_unverified_is_pass():
    result = _evaluate()
    assert result.verdict == "pass"
    assert result.verdict_reason == "All automated checks passed"


@pytest.mark.parametrize("count", [1, 3])
def test_unverified_criteria_are_partial_and_counted(count):
    result = _evaluate(criteria=["c"] * count)
    assert result.verdict == "partial"
    assert f"{count} acceptance criteria unverified" in result.verdict_reason
    assert result.checks_skipped == count


def test_missing_evidence_reason_also_counts_unverified():
    result = _evaluate(criteria=["a", "b"], evidence=["report"])
    assert result.verdict == "partial"
    assert result.verdict_reason == (
        "Missing evidence: report (2 acceptance criteria unverified)"
    )


@pytest.mark.parametrize(
    "run", [{"status": "failed"}, {"failure": {"message": "boom"}}]
)
def test_failure_is_fail_even_with_unverified_criteria(run):
    assert _evaluate(criteria=["a"], **run).verdict == "fail"
