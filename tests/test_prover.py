"""Verdict logic of the prover (DEVOPS-CON-27) and evidence matching (DEVOPS-CON-30)."""

import pytest

from devops_control_tower.db.cwom_models import CWOMArtifactModel, CWOMRunModel
from devops_control_tower.worker.prover import Prover


def _evaluate(status="done", failure=None, criteria=(), evidence=(), artifacts=()):
    return Prover()._evaluate(
        run=CWOMRunModel(status=status, failure=failure),
        acceptance_criteria=list(criteria),
        evidence_requirements=list(evidence),
        artifacts=list(artifacts),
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


def _artifact(title, type="report", media_type=None):
    return CWOMArtifactModel(
        title=title, type=type, media_type=media_type, uri=f"file:///{title}"
    )


def _assert_missing(requirement, artifact):
    result = _evaluate(evidence=[requirement], artifacts=[artifact])
    assert result.verdict == "partial"
    assert result.evidence_missing == [requirement]
    assert not result.evidence_collected[0].found


def _assert_found(requirement, artifact, notes):
    result = _evaluate(evidence=[requirement], artifacts=[artifact])
    assert result.verdict == "pass"
    assert result.evidence_missing == []
    assert result.evidence_collected[0].artifact_uri == artifact.uri
    assert result.evidence_collected[0].notes == f"{notes}: {artifact.title}"


@pytest.mark.parametrize("type", ["log", "trace"])
@pytest.mark.parametrize(
    "requirement",
    [
        "Signed approval from a second reviewer",
        "Screenshot of a deployed page",
        "Migration log",
    ],
)
def test_unrelated_artifact_is_not_evidence(requirement, type):
    _assert_missing(requirement, _artifact("Execution trace log", type))


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("Stub Output", "stub output"),
        ("container-report.json", "container-report.json"),
        ("Log of the migration", "Database migration log"),
        ("migration log", "migration_log.txt"),
        ("report-1.1.md", "Final report-1.1.md"),
        ("scan 2026-01-12", "scan-2026-01-12.json"),
        ("Phase 1 step 2", "phase_1_step_2.log"),
        ("the", "The"),  # same title, although no meaningful word
    ],
)
def test_title_match(requirement, title):
    _assert_found(requirement, _artifact(title), "Matched artifact")


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("port", "container-report.json"),  # only inside another word
        ("coverage report", "container-report.json"),  # one word of two
        ("of the", "State of the system"),  # no meaningful word
        ("", "Execution trace log"),
        # Another version, date or number
        ("report-1.1.md", "report-1.0.md"),
        ("report-1.1.md", "report-2.1.md"),
        ("report-1.1.md", "report-1.1.2.md"),
        ("release-notes-v1.2.md", "release-notes-v2.1.md"),
        ("scan-2026-01-12.json", "scan-2026-12-01.json"),
        ("scan_2026_01_12", "scan_2026_12_01"),
        ("Phase 1 step 1", "Phase 1 step 2"),
        ("Phase 1 step 2", "Phase 2 step 1"),
        ("C++ output", "C compiler output"),
    ],
)
def test_partial_title_match_is_missing(requirement, title):
    _assert_missing(requirement, _artifact(title))


@pytest.mark.parametrize(
    "requirement, title, kind, media_type",
    [
        ("pytest output", "Attachment", "log", "text/plain"),
        ("Updated README", "Attachment", "doc", "text/markdown"),
        ("Approval document signed by a second reviewer", "Stub Output", "doc", None),
        ("Screenshot of the deployed page", "unrelated.png", "binary", "image/png"),
        ("Screenshot of the documentation page", "docs.png", "binary", "image/png"),
        ("Screenshot of the documentation page", "docs.png", "binary", "Image/PNG"),
        ("Screenshot", "Attachment", "binary", "IMAGE/JPEG"),
        ("Screenshot", "Attachment", "binary", "iMaGe/SVG+xml \t; charset=utf-8"),
        ("Screenshot", "Attachment", "binary", "image/" + "x" * 127),
    ],
)
def test_type_only_preserves_candidate_without_passing(
    requirement, title, kind, media_type
):
    artifact = _artifact(title, kind, media_type)
    result = _evaluate(evidence=[requirement], artifacts=[artifact])
    [item] = result.evidence_collected
    assert (
        item.found and item.artifact_uri == artifact.uri and item.artifact_type == kind
    )
    assert result.evidence_missing == []
    assert result.verdict == "partial"
    assert title in item.notes and "type only" in item.notes
    assert "person must confirm" in item.notes
    assert requirement in result.verdict_reason
    assert (result.checks_passed, result.checks_failed, result.checks_skipped) == (
        2,
        0,
        1,
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("title", ["Updated README", "Updated project README.md"])
def test_title_still_wins_over_type_in_either_order(reverse, title):
    selected = _artifact(title, "doc")
    items = [_artifact("Attachment", "doc"), selected]
    result = _evaluate(
        evidence=["Updated README"], artifacts=items[::-1] if reverse else items
    )
    [item] = result.evidence_collected
    assert result.verdict == "pass"
    assert item.artifact_uri == selected.uri
    assert item.notes == f"Matched artifact: {title}"
    assert (result.checks_passed, result.checks_skipped) == (3, 0)


def test_type_only_does_not_hide_other_reasons_or_inflate_criteria():
    result = _evaluate(
        evidence=["Updated README", "Build manifest", "pytest output", "report"],
        criteria=["Review changes"],
        artifacts=[
            _artifact("doc.txt", "doc"),
            _artifact("output.log", "log"),
            _artifact("report"),
        ],
    )
    assert result.verdict == "partial"
    assert result.evidence_missing == ["Build manifest"]
    assert (result.checks_passed, result.checks_failed, result.checks_skipped) == (
        3,
        1,
        3,
    )
    assert "Missing evidence: Build manifest" in result.verdict_reason
    assert "Updated README" in result.verdict_reason
    assert "pytest output" in result.verdict_reason
    assert "1 acceptance criteria unverified" in result.verdict_reason
    assert "person must confirm" in result.verdict_reason


@pytest.mark.parametrize(
    "run", [{"status": "failed"}, {"failure": {"message": "boom"}}]
)
def test_type_match_cannot_mask_failure(run):
    result = _evaluate(
        evidence=["Updated README"], artifacts=[_artifact("File", "doc")], **run
    )
    assert result.verdict == "fail"
    assert "person must confirm" in result.evidence_collected[0].notes
    assert (result.checks_passed, result.checks_failed, result.checks_skipped) == (
        1,
        1,
        1,
    )


@pytest.mark.parametrize(
    "requirement, type, media_type",
    [
        ("pytest output", "trace", None),  # an execution trace is no test output
        ("Screenshot of a deployed page", "binary", "application/zip"),
        ("Screenshot of a deployed page", "binary", None),
        ("Screenshot of the test page", "log", None),
        ("Screenshot of the documentation page", "doc", "text/markdown"),
        ("Screenshot of the documentation page", "binary", "application/zip"),
        ("Latest numbers", "log", None),  # "test" only inside a word
        ("Docker digest", "doc", None),  # "doc" only inside a word
    ],
)
def test_type_that_does_not_fit_is_missing(requirement, type, media_type):
    _assert_missing(requirement, _artifact("Attachment", type, media_type))


@pytest.mark.parametrize(
    "media_type",
    [
        "",
        "/png",
        "X-Image/PNG",
        "application/zip; name=image/png",
        "Image",
        "image/",
        "Image/; charset=utf-8",
        "image/*",
        "image//png",
        "image/+xml",
        "image/png fake",
        "image/png\n",
        "image/pñg",
        "image/" + "x" * 128,
    ],
)
def test_screenshot_needs_a_concrete_image_subtype(media_type):
    _assert_missing("Screenshot", _artifact("Attachment", "binary", media_type))


def test_invalid_subtype_does_not_hide_a_later_image():
    image = _artifact("Capture", "binary", "Image/PNG")
    result = _evaluate(
        evidence=["Screenshot"],
        artifacts=[_artifact("Broken", "binary", "image/"), image],
    )
    assert result.verdict == "partial"
    assert result.evidence_collected[0].artifact_uri == image.uri


def test_exact_title_wins_over_mixed_case_image_candidate():
    exact = _artifact("Screenshot", "binary", "application/zip")
    result = _evaluate(
        evidence=["Screenshot"],
        artifacts=[_artifact("Capture", "binary", "Image/PNG"), exact],
    )
    [item] = result.evidence_collected
    assert result.verdict == "pass"
    assert item.artifact_uri == exact.uri
    assert item.notes == "Matched artifact: Screenshot"


def test_exact_title_still_wins_over_word_and_type_matches():
    artifacts = [
        _artifact("Other", "doc"),
        _artifact("Updated project README.md", "doc"),
        _artifact("updated README", "doc"),
    ]
    result = _evaluate(evidence=["Updated README"], artifacts=artifacts)
    assert result.verdict == "pass"
    assert result.evidence_collected[0].artifact_uri == artifacts[-1].uri


def test_documentation_screenshot_uses_image_candidate_only():
    image = _artifact("docs.png", "binary", "image/png")
    result = _evaluate(
        evidence=["Screenshot of the documentation page"],
        artifacts=[_artifact("manual", "doc"), _artifact("data", "binary"), image],
    )
    assert result.verdict == "partial"
    assert result.evidence_collected[0].artifact_uri == image.uri
    assert not result.evidence_missing


@pytest.mark.parametrize(
    "requirement",
    [
        "Document describing how to take screenshots",
        "Test log without screenshots",
        "pytest output and screenshot",
        "Screenshot of the documentation page and a test log",
        "Document of screenshots",
    ],
)
def test_mentioning_screenshots_does_not_choose_a_kind_for_mixed_requests(requirement):
    _assert_missing(requirement, _artifact("docs.png", "binary", "image/png"))


@pytest.mark.parametrize(
    "requirement",
    ["A screenshot of the documentation page", "Screenshots of the README"],
)
def test_direct_screenshot_request_identifies_a_candidate(requirement):
    image = _artifact("file.png", "binary", "image/png")
    result = _evaluate(evidence=[requirement], artifacts=[image])
    assert result.verdict == "partial"
    assert result.evidence_collected[0].artifact_uri == image.uri
    assert "person must confirm" in result.evidence_collected[0].notes
