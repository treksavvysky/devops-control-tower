"""Admission under a backlog of PR and CI observations (DEVOPS-CON-41)."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import runner  # noqa: E402


def ident(n):
    return str(UUID(int=n))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = SimpleNamespace(channel="offline", state_dir=tmp_path, repos={"O/R": {}})
    r = SimpleNamespace(
        config=config,
        reads=[],
        events=[],
        page=[],
        started=[],
        mode="pending",
        cursor=tmp_path / "follow.after",
        tick=lambda: runner.tick(config),
    )

    def populate(count, phase="ci"):
        s = runner.State(tmp_path)
        for i in range(1, count + 1):
            s.tasks[ident(i)] = dict(
                phase=phase,
                head=f"{i:040x}",
                pr=f"https://github.com/O/R/pull/{i}",
                ci_checks=0,
                issue=f"X-{i}",
                repo="O/R",
                title="Earlier",
            )
            s.save(ident(i))

    def put(n, phase="queued"):
        s = runner.State(tmp_path)
        s.tasks[ident(n)] = dict(
            phase=phase,
            issue=f"X-{n}",
            repo="O/R",
            title="Check",
            approved_ref="a" * 40,
        )
        s.save(ident(n))
        return dict(
            task_id=ident(n),
            target_repo="o/r",
            status="queued",
            operation="code_change",
            fluxion_issue=f"X-{n}",
            target_ref="a" * 40,
            queued_at="2026-11-01T00:00:00Z",
        )

    def lookup(args, **kw):
        assert kw["timeout"] == 15
        if args[:3] == ["gh", "run", "list"]:
            i = int(args[args.index("--commit") + 1], 16)
            result = [{"name": "ci", "status": "in_progress"}]
        else:
            assert args[:3] == ["gh", "pr", "view"]
            i = int(args[3].split("/")[-1])
            result = dict(state="OPEN", commits=[])
        r.reads.append(i)
        r.events.append("read")
        if r.mode == "stop":
            raise KeyboardInterrupt
        if r.mode == "timeout":
            raise subprocess.TimeoutExpired(args, 15)
        return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

    async def queued(_):
        r.events.append("queue")
        return r.page

    def start(*args):
        r.events.append("start")
        r.started.append(args[-1])

    def finish(*args):
        r.events.append("recover")

    r.put = put
    r.populate = populate
    r.saved = lambda: runner.State(tmp_path).tasks
    monkeypatch.setattr(runner, "Slack", lambda _: None)
    monkeypatch.setattr(runner, "queued", queued)
    monkeypatch.setattr(runner, "run_one", start)
    monkeypatch.setattr(runner, "finish", finish)
    monkeypatch.setattr(subprocess, "run", lookup)
    return r


@pytest.mark.parametrize("phase", ["ci", "ready", "ci_failed", "ci_unknown"])
@pytest.mark.parametrize("mode", ["pending", "timeout"])
def test_admission_and_rotation_with_stable_backlog(rig, phase, mode):
    rig.mode = mode
    rig.populate(101, phase)
    known = rig.put(202)
    rig.page = [rig.put(201, "held"), known, rig.put(203)]
    rig.tick()
    assert rig.reads == list(range(1, 25))
    assert rig.events[-2:] == ["queue", "start"] and rig.started == [known]
    saved = rig.saved()
    assert saved[ident(201)]["phase"] == "held"
    if phase == "ci":
        for i in range(1, 102):
            assert saved[ident(i)]["ci_checks"] == int(i <= 24)
    rig.page = []
    for _ in range(4):
        rig.tick()
    assert rig.reads[:101] == list(range(1, 102))
    assert len(rig.reads) == 120
    assert rig.started == [known]


@pytest.mark.parametrize("count", [0, 1, 8, 24, 25, 48, 97])
def test_ordinary_and_boundary_counts(rig, count):
    rig.populate(count)
    rig.tick()
    assert len(rig.reads) == min(count, 24)
    assert not rig.started and rig.events[-1] == "queue"


def test_recover_already_started_work_before_routine_history(rig):
    rig.populate(50)
    rig.put(200, "running")
    rig.page = [rig.put(201)]
    rig.tick()
    assert rig.events == ["recover"] + ["read"] * 24 + ["queue", "start"]


def test_interrupted_lookup_does_not_starve_the_next_record(rig):
    rig.populate(50)
    rig.mode = "stop"
    for _ in range(3):
        with pytest.raises(KeyboardInterrupt):
            rig.tick()
    assert rig.reads == [1, 2, 3]
    rig.mode = "pending"
    rig.page = [rig.put(99)]
    rig.tick()
    assert rig.reads[3:] == list(range(4, 28)) and len(rig.started) == 1
    assert rig.saved()[ident(1)]["ci_checks"] == 0


def test_short_history_still_rotates_on_interruption(rig):
    rig.populate(3)
    rig.mode = "stop"
    for _ in range(4):
        with pytest.raises(KeyboardInterrupt):
            rig.tick()
    assert rig.reads == [1, 2, 3, 1]


@pytest.mark.parametrize("malformed", [b"{}", b"123", b'"', b"\xff", b"x" * 4097])
def test_bad_cursor_surfaces_partial_and_preserves_authority(rig, malformed):
    rig.populate(30)
    rig.cursor.write_bytes(malformed)
    good = rig.put(90)
    rig.page = [rig.put(89, "held"), good, dict(good, task_id=ident(1300))]
    with pytest.raises(SystemExit):
        rig.tick()
    assert rig.started == [good] and rig.reads == list(range(1, 25))
    assert rig.cursor.read_bytes() == malformed


@pytest.mark.parametrize("kind", ["directory", "link", "write"])
def test_unusable_cursor_must_be_visible_and_local(rig, kind, monkeypatch, tmp_path):
    rig.populate(30)
    rig.page = [rig.put(75)]
    target = tmp_path / "other"
    target.write_text("preserve")
    if kind == "link":
        rig.cursor.symlink_to(target)
    elif kind == "directory":
        rig.cursor.mkdir()
    else:
        original = runner.os.replace

        def replace(a, b):
            if Path(b) == rig.cursor:
                raise OSError("full")
            original(a, b)

        monkeypatch.setattr(runner.os, "replace", replace)
    with pytest.raises(SystemExit):
        rig.tick()
    assert rig.started == rig.page
    assert len(rig.reads) == 24 and target.read_text() == "preserve"


def test_elapsed_budget_can_stop_before_count_limit(rig, monkeypatch):
    rig.populate(28)
    rig.page = [rig.put(40)]
    import followups

    monkeypatch.setattr(followups, "monotonic", lambda: len(rig.reads) * 15.0)
    rig.tick()
    assert rig.reads == [1, 2, 3, 4, 5, 6] and rig.started == rig.page
    rig.page = []
    rig.tick()
    assert rig.reads == list(range(1, 13))


def test_never_spend_budget_or_network_on_finished_history(rig):
    rig.populate(33)
    state = runner.State(rig.config.state_dir)
    for n in range(1, 33):
        state.tasks[ident(n)] = dict(repo="O/R", issue=f"X-{n}", phase="failed")
        state.save(ident(n))
    rig.tick()
    assert rig.reads == [33] and rig.events[-1] == "queue"


def test_stale_cursor_is_ordering_only(rig):
    rig.populate(35)
    rig.tick()
    assert len(rig.reads) == 24
    state = runner.State(rig.config.state_dir)
    state.tasks[ident(24)] = dict(repo="O/R", issue="X-24", phase="refused")
    state.save(ident(24))
    rig.reads.clear()
    rig.tick()
    assert rig.reads == list(range(25, 36)) + list(range(1, 14))
    assert not rig.started


def test_an_inconsistent_publication_marker_cannot_become_an_approval(rig):
    stale = rig.put(1)
    ok = rig.put(3)
    state = runner.State(rig.config.state_dir)
    state.tasks[ident(1)]["pending_draft"] = {"task": ident(1)}
    state.save(ident(1))
    rig.page = [stale, ok]
    with pytest.raises(SystemExit):
        rig.tick()
    assert rig.started == [ok]
    assert rig.saved()[ident(1)] == state.tasks[ident(1)]


def test_only_unresolved_draft_holds_need_a_turn(rig):
    rig.populate(24)
    state = runner.State(rig.config.state_dir)
    for n in (25, 26, 27):
        state.tasks[ident(n)] = dict(repo="O/R", issue=f"X-{n}", phase="held")
    state.tasks[ident(25)]["pending_draft"] = {}
    state.tasks[ident(26)].update(pending_draft={}, draft_alerted=True)
    first = list(runner.follow_up_ids(state))
    second = list(runner.follow_up_ids(state))
    assert first == [ident(n) for n in range(1, 25)]
    assert second == [ident(25)] + first[:-1]


def test_new_or_removed_names_do_not_rewind_an_existing_cursor(rig):
    rig.populate(47, "ready")
    rig.tick()
    rig.reads.clear()
    state = runner.State(rig.config.state_dir)
    state.tasks[ident(0)] = dict(
        state.tasks[ident(1)], issue="X-0", pr="https://github.com/O/R/pull/108"
    )
    state.save(ident(0))
    for n in (1, 25, 47):
        state.tasks[ident(n)] = dict(repo="O/R", issue=f"X-{n}", phase="refused")
        state.save(ident(n))
    rig.tick()
    assert rig.reads == list(range(26, 47)) + [108, 2, 3]


def test_next_tick_picks_up_after_an_overlong_call(rig, monkeypatch):
    import followups

    rig.populate(30)
    rig.page = [rig.put(80)]
    monkeypatch.setattr(followups, "monotonic", lambda: len(rig.reads) * 121.0)
    rig.tick()
    rig.tick()
    assert rig.reads == [1, 2] and rig.started == rig.page * 2


def test_slow_cursor_does_not_use_a_turn_or_start_a_late_read(rig, monkeypatch):
    import followups

    rig.populate(30)
    rig.page = [rig.put(80)]
    now = [0.0]
    original = followups.advance

    def slow(cursor, task_id):
        original(cursor, task_id)
        if task_id == ident(2):
            now[0] = 90.18

    monkeypatch.setattr(followups, "monotonic", lambda: now[0])
    monkeypatch.setattr(followups, "advance", slow)
    rig.tick()
    assert rig.reads == [1] and rig.started == rig.page
    assert rig.saved()[ident(2)]["ci_checks"] == 0
    monkeypatch.setattr(followups, "advance", original)
    rig.tick()
    assert rig.reads == list(range(1, 26))


def test_no_silent_loss_of_an_unknown_follow_up(rig, monkeypatch, capsys):
    # Emulate an unexpected task type, e.g. a draft hold on a runner with no
    # publication recovery. This tick still checks the independent queue.
    rig.put(1, "held")
    rig.page = [rig.put(2)]
    monkeypatch.setattr(runner, "follow_up_ids", lambda _: iter([ident(1)]))
    with pytest.raises(SystemExit):
        rig.tick()
    assert rig.started == rig.page
    assert "unsupported follow-up" in capsys.readouterr().err
    assert rig.saved()[ident(1)]["phase"] == "held"
