"""DEVOPS-CON-39: off-page recovery still requires local approval."""
import io
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import runner  # noqa: E402

REF = "1" * 40
REPO = "Org/Project"


def ident(n):
    return str(UUID(int=n))


def local(**overrides):
    return (
        dict(phase="queued", repo=REPO, title="Verify", issue="OPS-1", approved_ref=REF)
        | overrides
    )


def detail(n, **overrides):
    return (
        dict(
            task_id=ident(n),
            status="queued",
            operation="code_change",
            fluxion_issue="OPS-1",
            target={"repo": REPO.lower(), "ref": REF},
            queued_at="2026-11-01T12:30:00+00:00",
            inputs={"prompt": "private"},
        )
        | overrides
    )


def listed(n, **overrides):
    row = detail(n)
    row.pop("target")
    row.pop("inputs")
    return (
        dict(
            row,
            target_repo=REPO.lower(),
            target_ref=REF,
            queued_at="2026-12-01T00:00:00Z",
        )
        | overrides
    )


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = SimpleNamespace(
        state_dir=tmp_path, repos={REPO: {}}, key=lambda name: name, channel="unused"
    )
    page = [listed(i) for i in range(1001, 1101)]
    replies, lookups, selections = {}, [], []

    def put(n, **kw):
        state = runner.State(tmp_path)
        state.tasks[ident(n)] = local(**kw)
        state.save(ident(n))
        replies[ident(n)] = detail(n)

    async def queued(cfg):
        return list(page)

    def read(cfg, key, path, *, timeout):
        assert key == "RUNNER_KEY" and timeout == 3
        task_id = path.removeprefix("/tasks/")
        lookups.append(task_id)
        row = replies[task_id]
        if isinstance(row, Exception):
            raise row
        return row

    def run(cfg, state, slack, task):
        task_id = task["task_id"]
        assert "inputs" not in task
        selections.append(task_id)
        state.tasks[task_id]["phase"] = "failed"  # terminal simulated attempt

    monkeypatch.setattr(runner, "queued", queued)
    monkeypatch.setattr(runner, "api", read)
    monkeypatch.setattr(runner, "run_one", run)
    monkeypatch.setattr(runner, "Slack", lambda channel: None)
    return SimpleNamespace(
        cfg=config, put=put, page=page, replies=replies, reads=lookups, ran=selections
    )


def test_full_page_recovers_older_approved_work_once_before_newer_work(rig):
    rig.put(1)
    rig.put(1001)
    runner.tick(rig.cfg)
    assert rig.ran == [ident(1)]
    assert rig.reads == [ident(1)]
    runner.tick(rig.cfg)
    assert rig.ran == [ident(1), ident(1001)]
    assert rig.reads == [ident(1)]


@pytest.mark.parametrize("full", [True, False])
def test_never_adopt_a_server_only_record_or_read_an_ineligible_id(rig, full):
    rig.put(1, phase="held")
    rig.put(2, repo="Elsewhere/repo")
    rig.put(3, phase="failed")
    if not full:
        rig.page.pop()
        rig.put(4)
    runner.tick(rig.cfg)
    assert not rig.reads and not rig.ran


@pytest.mark.parametrize(
    "bad",
    [
        TimeoutError("private"),
        RuntimeError("private"),
        None,
        [],
        {},
        detail(9),
        detail(1, queued_at="private"),
        detail(1, queued_at=None),
        detail(1, status="held"),
        detail(1, status="running"),
        detail(1, status="completed"),
        detail(1, operation="read_only"),
        detail(1, fluxion_issue="OPS-2"),
        detail(1, fluxion_issue=None),
        detail(1, target={}),
        detail(1, target={"repo": "Org/Another", "ref": REF}),
        detail(1, target={"repo": REPO, "ref": REF[:12] + "0" * 28}),
        detail(1, target={"repo": REPO, "ref": "main"}),
    ],
)
def test_failed_lookup_does_not_hide_a_valid_neighbor(rig, bad, capsys):
    rig.put(1)
    rig.put(2)
    rig.replies[ident(1)] = bad
    before = (rig.cfg.state_dir / "tasks" / f"{ident(1)}.json").read_bytes()
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(2)]
    assert rig.reads == [ident(1), ident(2)]
    assert (rig.cfg.state_dir / "tasks" / f"{ident(1)}.json").read_bytes() == before
    err = capsys.readouterr().err
    assert "private" not in err and ident(1) in err


def test_more_stale_entries_than_the_bound_rotate_across_restarts(rig):
    for n in range(1, 20):
        rig.put(n)
        if n != 19:
            rig.replies[ident(n)] = TimeoutError()
    for idx in range(3):
        with pytest.raises(SystemExit):
            runner.tick(rig.cfg)
        assert len(rig.reads) == 8 * (idx + 1)
    assert rig.reads[:19] == [ident(n) for n in range(1, 20)]
    assert rig.ran == [ident(19)]


def test_cursor_cannot_grant_approval_or_overwrite_a_link(rig):
    for n in range(1, 11):
        rig.put(n)
    target = rig.cfg.state_dir / "other"
    target.write_text(ident(555))
    (rig.cfg.state_dir / "queue.after").symlink_to(target)
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert target.read_text() == ident(555)
    assert rig.reads == [ident(n) for n in range(1, 9)]
    assert rig.ran == [ident(1)]


def test_off_page_legacy_and_invalid_ids_are_never_looked_up(rig):
    state = runner.State(rig.cfg.state_dir)
    for task_id in (ident(1), "not-an-id"):
        entry = local()
        if task_id == ident(1):
            entry.pop("approved_ref")
        state.tasks[task_id] = entry
        state.save(task_id)
    rig.put(2)
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.reads == [ident(2)] and rig.ran == [ident(2)]


@pytest.mark.parametrize("ref", ["main", "", REF[:-1], [], None])
def test_malformed_local_pin_reports_partial_work(rig, ref):
    rig.put(1, approved_ref=ref)
    rig.put(1001)
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1001)] and not rig.reads


@pytest.mark.parametrize(
    "change",
    [
        {"target_ref": "2" * 40},
        {"status": "held"},
        {"operation": "other"},
        {"fluxion_issue": None},
    ],
)
def test_new_approvals_check_the_pin_on_the_list_too(rig, change):
    rig.put(1001)
    rig.put(1002)
    rig.page[0].update(change)
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1002)] and not rig.reads


def test_get_rejects_duplicate_fields(monkeypatch):
    cfg = SimpleNamespace(server="https://unused.invalid")
    data = b'{"status":"held","status":"queued"}'
    monkeypatch.setattr(
        runner.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(data)
    )
    with pytest.raises(ValueError, match="duplicate"):
        runner.api(cfg, "unused", "/tasks/fixture")


@pytest.mark.parametrize(
    "earlier,later",
    [
        ("2026-12-29T11:00:00.000200", "2026-12-29 11:00:00.000201"),
        ("2026-12-29T11:00:00+00:00", "2026-12-29 11:00:01+00:00"),
        ("2026-12-29T20:00:00+09:00", "2026-12-29 03:00:01-08:00"),
        ("2026-12-29T23:00:00", "2026-12-30 00:00:01+01:00"),
    ],
)
def test_compare_rest_and_mcp_as_instants(rig, earlier, later):
    rig.put(1)
    rig.put(1001)
    rig.replies[ident(1)]["queued_at"] = earlier
    rig.page[0]["queued_at"] = later
    runner.tick(rig.cfg)
    assert rig.ran == [ident(1)]


@pytest.mark.parametrize("malformed", [None, {}, {"task_id": []}, {"task_id": ""}])
def test_bad_mcp_row_keeps_full_page_recovery(rig, malformed):
    rig.put(1)
    rig.page[0] = malformed
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1)] and rig.reads == [ident(1)]


@pytest.mark.parametrize("full", [True, False])
def test_conflicting_duplicate_does_not_authorize_or_hide_a_neighbor(rig, full):
    rig.put(1001)
    rig.put(1003)
    rig.page[1] = listed(1001, status="held")
    if not full:
        rig.page.pop()
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1003)] and not rig.reads


@pytest.mark.parametrize("invalid", [None, "", "2026-12-29", "2026-12-29?11:00:00"])
@pytest.mark.parametrize("listed_task", [True, False])
def test_invalid_queue_timestamp_isolated_on_either_transport(
    rig, invalid, listed_task
):
    rig.put(1002)
    if listed_task:
        rig.put(1001)
        rig.page[0]["queued_at"] = invalid
    else:
        rig.put(1)
        rig.replies[ident(1)]["queued_at"] = invalid
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1002)]


@pytest.mark.parametrize("offset", ["+00:60", "+03:75", "-00:99", "+24:00"])
@pytest.mark.parametrize("on_page", [True, False])
def test_offset_components_must_be_valid_before_python_normalizes(rig, offset, on_page):
    rig.put(1002)
    if on_page:
        rig.put(1001)
        row = rig.page[0]
    else:
        rig.put(1)
        row = rig.replies[ident(1)]
    row["queued_at"] = "2026-11-05T04:00:00" + offset
    with pytest.raises(SystemExit):
        runner.tick(rig.cfg)
    assert rig.ran == [ident(1002)]


def test_valid_offset_minute(rig):
    rig.put(1)
    rig.replies[ident(1)]["queued_at"] = "2026-11-05T04:00:00+00:59"
    runner.tick(rig.cfg)
    assert rig.ran == [ident(1)]
