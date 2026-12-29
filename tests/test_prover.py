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
    "requirement, type, media_type",
    [
        ("pytest output", "log", "text/plain"),
        ("Screenshot of a deployed page", "binary", "image/png"),
        ("Updated README", "doc", "text/markdown"),
    ],
)
def test_type_match_says_so(requirement, type, media_type):
    _assert_found(
        requirement,
        _artifact("Attachment", type, media_type),
        "Matched by artifact type only",
    )


@pytest.mark.parametrize(
    "requirement, type, media_type",
    [
        ("pytest output", "trace", None),  # an execution trace is no test output
        ("Screenshot of a deployed page", "binary", "application/zip"),
        ("Screenshot of a deployed page", "binary", None),
        ("Screenshot of the test page", "log", None),  # names two kinds
        ("Latest numbers", "log", None),  # "test" only inside a word
        ("Docker digest", "doc", None),  # "doc" only inside a word
    ],
)
def test_type_that_does_not_fit_is_missing(requirement, type, media_type):
    _assert_missing(requirement, _artifact("Attachment", type, media_type))


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("Opt-in", "Opt-out record"),
        ("Sign-in log", "Sign-out log"),
        ("Plan A results", "Plan B results"),
        ("opt IN", "Opt out in January"),
        ("sign_in LOG", "Sign-out log in the source"),
        ("plan a results", "A report of Plan B results"),
        ("Daily sign-in log", "Daily sign-out log"),
    ],
)
def test_short_words_that_identify_the_requested_evidence(requirement, title):
    _assert_missing(requirement, _artifact(title))


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("A migration log", "Migration log"),
        ("a migration log", "Migration log"),
        ("A log of the migration", "migration-log.txt"),
        ("A sign-in log", "Daily SIGN_IN log"),
        ("Opt-in", "Final opt in record"),
        ("Plan A results", "plan-a-results.csv"),
        ("Sign-in log 2026-01-12", "sign_in_log_2026-01-12.json"),
    ],
)
def test_articles_and_whole_word_pairs_still_match(requirement, title):
    _assert_found(requirement, _artifact(title), "Matched artifact")


@pytest.mark.parametrize("media_type", ["Image/PNG", "IMAGE/JPEG", "iMaGe/webp"])
def test_image_media_type_is_case_insensitive(media_type):
    _assert_found(
        "Screenshot of a deployed page",
        _artifact("Attachment", "binary", media_type),
        "Matched by artifact type only",
    )


@pytest.mark.parametrize("media_type", ["X-Image/PNG", "APPLICATION/ZIP", "Image"])
def test_other_media_do_not_become_images(media_type):
    _assert_missing(
        "Screenshot of a deployed page", _artifact("Attachment", "binary", media_type)
    )


@pytest.mark.parametrize(
    "requirement, kind, media_type",
    [
        ("Container image", "binary", "image/png"),
        ("Container image digest", "binary", "image/png"),
        ("Docker images", "binary", "image/png"),
        ("OCI image manifest", "binary", "image/jpeg"),
        ("Image digest", "binary", "image/png"),
        ("Test dataset", "log", "text/plain"),
        ("Training datasets for tests", "log", "text/plain"),
        ("Test data set", "log", "text/plain"),
        ("Test data-sets", "log", "text/plain"),
    ],
)
def test_different_artifact_classes_are_not_type_matches(requirement, kind, media_type):
    _assert_missing(requirement, _artifact("Attachment", kind, media_type))


@pytest.mark.parametrize(
    "media_type",
    [
        "image/",
        "Image/",
        "image/ ",
        "image/*",
        "image//foo",
        "image/+xml",
        "image/; charset=utf-8",
        "image/png fake",
        "image/png\n",
        "image/pñg",
        "image/" + "x" * 128,
    ],
)
def test_screenshot_needs_a_concrete_image_subtype(media_type):
    _assert_missing("Screenshot", _artifact("Attachment", "binary", media_type))


@pytest.mark.parametrize(
    "media_type",
    ["image/svg+xml", "Image/PNG; param=value", "image/webp \t; q=1", "image/x-icon"],
)
def test_image_subtype_and_optional_parameters(media_type):
    _assert_found(
        "Screenshot",
        _artifact("Attachment", "binary", media_type),
        "Matched by artifact type only",
    )


@pytest.mark.parametrize(
    "requirement, kind",
    [("Container image", "container_image"), ("Test dataset", "dataset")],
)
def test_names_of_other_artifact_classes_still_match_titles(requirement, kind):
    _assert_found(
        requirement, _artifact("Final " + requirement, kind), "Matched artifact"
    )


def test_invalid_subtype_does_not_hide_a_later_image():
    usable = _artifact("Capture", "binary", "Image/PNG")
    result = _evaluate(
        evidence=["Screenshot"],
        artifacts=[_artifact("Broken", "binary", "image/"), usable],
    )
    assert result.verdict == "pass"
    assert result.evidence_collected[0].artifact_uri == usable.uri


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("Report with TLS", "Report without TLS"),
        ("Report with a signature", "Report without signature"),
        ("Build with checks", "Build_without_CHECKS.md"),
        ("Report with TLS and with logs", "Report with TLS without logs"),
    ],
)
def test_with_feature_is_not_met_by_without_that_feature(requirement, title):
    _assert_missing(requirement, _artifact(title))


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("Report with TLS", "TLS report"),
        ("Report with TLS", "Report with TLS without secrets"),
        ("Test with a flag", "Test with a flag without a password"),
        ("Report with TLS without passwords", "Report without passwords with TLS"),
    ],
)
def test_with_does_not_require_a_literal_preposition(requirement, title):
    _assert_found(requirement, _artifact(title), "Matched artifact")


@pytest.mark.parametrize(
    "requirement, wrong, compatible, kind, media",
    [
        ("Sign-in screenshot", "Sign-out page", "Sign-in page", "binary", "IMAGE/JPEG"),
        ("Opt-in screenshot", "Opt-out form", "Opt-in form", "binary", "Image/PNG"),
        (
            "Plan A test results",
            "Plan B test results",
            "Plan A run",
            "log",
            "text/plain",
        ),
        (
            "Test report with TLS",
            "Test report without TLS",
            "Test log with TLS",
            "log",
            "text/plain",
        ),
        ("Screenshot with TLS", "Without TLS", "Home with TLS", "binary", "Image/PNG"),
        (
            "Screenshot without passwords",
            "With passwords",
            "Without passwords",
            "binary",
            "Image/PNG",
        ),
        ("Opt-out document", "Opt-in", "Opt-out", "doc", "text/plain"),
        ("Plan B document", "Plan A", "Plan B", "doc", "text/plain"),
    ],
)
def test_conflicting_title_cannot_win_by_type(
    requirement, wrong, compatible, kind, media
):
    bad = _artifact(wrong, kind, media)
    good = _artifact(compatible, kind, media)
    _assert_missing(requirement, bad)
    _assert_found(requirement, good, "Matched by artifact type only")
    for artifacts in ([bad, good], [good, bad]):
        result = _evaluate(evidence=[requirement], artifacts=artifacts)
        assert result.verdict == "pass"
        assert result.evidence_collected[0].artifact_uri == good.uri
    exact = _artifact(requirement, kind, media)
    result = _evaluate(evidence=[requirement], artifacts=[bad, good, exact])
    assert result.evidence_collected[0].artifact_uri == exact.uri
    assert result.evidence_collected[0].notes == f"Matched artifact: {requirement}"


@pytest.mark.parametrize(
    "requirement, title",
    [
        ("Report with TLS", "Report without valid TLS"),
        ("Report with TLS", "Report with no TLS"),
        ("Report with TLS", "Report with TLS without TLS"),
        ("Report with TLS", "Report with TLS without TLS errors"),
    ],
)
def test_negated_or_ambiguous_feature_needs_clearer_title(requirement, title):
    _assert_missing(requirement, _artifact(title))


@pytest.mark.parametrize(
    "requirement",
    ["Test code patch", "Test commit", "Test build", "Build for tests", "PR for tests"],
)
def test_request_for_a_deliverable_is_not_a_request_for_logs(requirement):
    _assert_missing(requirement, _artifact("Execution log", "log", "text/plain"))


@pytest.mark.parametrize(
    "requirement",
    ["Disk image", "VM image", "Machine image", "Firmware image"],
)
def test_nonvisual_images_do_not_match_pictures(requirement):
    _assert_missing(requirement, _artifact("Logo", "binary", "image/png"))


@pytest.mark.parametrize(
    "requirement, kind, media",
    [
        ("Screenshot of the dataset page", "binary", "image/png"),
        ("Image of the Docker dashboard", "binary", "image/png"),
        ("Test results for a commit", "log", "text/plain"),
        ("Test log for a data set", "log", "text/plain"),
        ("Test build log", "log", "text/plain"),
    ],
)
def test_describing_a_subject_does_not_change_the_requested_kind(
    requirement, kind, media
):
    _assert_found(
        requirement,
        _artifact("Attachment", kind, media),
        "Matched by artifact type only",
    )


@pytest.mark.parametrize(
    "requirement, kind, media",
    [
        ("Digest of the container image", "binary", "Image/PNG"),
        ("Digest of Docker image", "binary", "image/png"),
        ("SHA256 of the OCI image", "binary", "Image/PNG"),
        ("Checksum for disk image", "binary", "Image/PNG"),
        ("Copy of the VM image", "binary", "Image/PNG"),
        ("Copy of the test dataset", "log", "text/plain"),
    ],
)
def test_requested_kind_can_appear_after_the_preposition(requirement, kind, media):
    _assert_missing(requirement, _artifact("Attachment", kind, media))


@pytest.mark.parametrize(
    "title",
    ["No TLS", "TLS disabled", "Disabled TLS", "Capture with no TLS"],
)
def test_explicit_absence_conflicts_with_a_required_feature(title):
    _assert_missing("Screenshot with TLS", _artifact(title, "binary", "Image/PNG"))


def test_unrelated_absence_does_not_negate_a_feature():
    _assert_found(
        "Screenshot with TLS",
        _artifact("Capture with TLS and analytics disabled", "binary", "Image/PNG"),
        "Matched by artifact type only",
    )
