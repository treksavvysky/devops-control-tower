"""DEVOPS-CON-38: fault injection on disk and at the GitHub CLI boundary."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import runner  # noqa: E402


def record(phase="queued", **values):
    return dict(
        phase=phase, issue="OPS-1", title="Check", repo="Example/repo", **values
    )


def github(result):
    return subprocess.CompletedProcess([], 0, json.dumps(result), "")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = SimpleNamespace(
        state_dir=tmp_path, channel="unused", repos={"Example/repo": {}}
    )
    state = runner.State(tmp_path)
    started = []
    posted = []
    waiting = []
    slack = SimpleNamespace(post=lambda entry, text: posted.append(text))

    def put(task, entry):
        state.tasks[task] = entry
        state.save(task)

    def dispatch(config, state, slack, task):
        started.append(task["task_id"])
        state.tasks[task["task_id"]]["phase"] = "failed"

    async def queued(config):
        return [
            dict(
                task_id=name,
                target_repo="example/repo",
                status="queued",
                operation="code_change",
                queued_at="2026-01-01 00:00:00",
            )
            for name in waiting
        ]

    monkeypatch.setattr(runner, "queued", queued)
    monkeypatch.setattr(runner, "run_one", dispatch)
    monkeypatch.setattr(runner, "Slack", lambda channel: slack)
    monkeypatch.setattr(runner, "api", lambda *a: pytest.fail("unexpected DCT request"))
    monkeypatch.setattr(runner, "clone_of", lambda *a: pytest.fail("unexpected git"))
    return SimpleNamespace(
        config=config,
        put=put,
        started=started,
        posted=posted,
        waiting=waiting,
        tasks=tmp_path / "tasks",
        tick=lambda: runner.tick(config),
    )


@pytest.mark.parametrize(
    "damaged",
    [
        b'{"title":"private note",',
        b"\xff",
        b"null",
        b"[]",
        b'{"issue":"ABC-3","phase":"queued"}',
        b'{"issue":"ABC-3","phase":"queued","repo":[],"title":"t"}',
        b'{"issue":"ABC-3","phase":"ci","repo":"Example/repo","head":"h","pr":"p"}',
        json.dumps(record("ci", head="h", pr="p", ci_checks=True)).encode(),
        json.dumps(record("ci", head="h", pr="p", ci_checks=1, criteria=[2])).encode(),
    ],
)
def test_bad_file_is_preserved_and_reported_after_useful_work(rig, damaged, capsys):
    path = rig.tasks / "a.json"
    path.write_bytes(damaged)
    rig.put("held", record("held"))
    rig.put("elsewhere", dict(record(), repo="not/enrolled"))
    rig.put("b", record())
    rig.put("c", record())
    rig.waiting.extend(["a", "missing", "held", "elsewhere", "b", "c"])
    for expected in [["b"], ["b", "c"]]:
        with pytest.raises(SystemExit, match="unreadable"):
            rig.tick()
        assert rig.started == expected
        assert path.read_bytes() == damaged
    assert not rig.posted
    err = capsys.readouterr().err
    assert "a.json" in err and "private note" not in err
    path.write_text(json.dumps(record()))
    rig.tick()
    assert rig.started == ["b", "c", "a"]


def test_add_does_not_queue_around_a_corrupt_record(rig, monkeypatch):
    (rig.tasks / "damaged.json").write_text('{"issue":')

    async def issue(identifier):
        return {"title": "Check", "status": "Todo"}

    monkeypatch.setattr(runner, "fluxion_issue", issue)
    monkeypatch.setattr(runner, "enqueue", lambda *a: pytest.fail("unexpected enqueue"))
    with pytest.raises(SystemExit, match="unreadable"):
        runner.add(rig.config, "OPS-1", "Example/repo")


def ci(checks):
    return record("ci", head="a" * 40, pr="u", ci_checks=checks)


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess([], 1, "", "private note"),
        subprocess.TimeoutExpired("gh", 1),
        FileNotFoundError("gh"),
        subprocess.CompletedProcess([], 0, "{", ""),
        subprocess.CompletedProcess(
            [],
            0,
            '[{"name":"build","status":"completed","conclusion":"failure",'
            '"conclusion":"success"}]',
            "",
        ),
        github([{"name": "build", "status": "completed", "conclusion": None}]),
        github(
            [{"name": "build", "status": "completed", "conclusion": "success"}, None]
        ),
        github({"name": "build"}),
    ],
)
def test_ci_failures_are_bounded_across_restarts(rig, monkeypatch, result, capsys):
    calls = []

    def read(cmd, **kw):
        assert 0 < kw["timeout"] <= 30
        calls.append(cmd[1])
        if cmd[1] == "pr":
            return github({"state": "OPEN"})
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(subprocess, "run", read)
    rig.put("ci", ci(58))
    rig.put("b", record())
    rig.waiting.append("b")
    rig.tick()
    first = runner.State(rig.config.state_dir).tasks["ci"]
    assert first["ci_checks"] == 59 and first["phase"] == "ci"
    assert not rig.posted and rig.started == ["b"]
    rig.tick()
    rig.tick()
    last = runner.State(rig.config.state_dir).tasks["ci"]
    assert last["phase"] == "ci_unknown" and last["ci_checks"] == 60
    assert calls == ["run", "run", "pr"]
    assert len(rig.posted) == 1 and "no CI result" in rig.posted[0]
    assert "private note" not in capsys.readouterr().err


def test_ci_can_recover_on_the_final_poll(rig, monkeypatch):
    results = iter(
        [
            github(None),
            github([dict(name="build", status="completed", conclusion="success")]),
        ]
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: next(results))
    rig.put("ci", ci(58))
    rig.tick()
    rig.tick()
    entry = runner.State(rig.config.state_dir).tasks["ci"]
    assert entry["ci_checks"] == 60 and entry["phase"] == "ready"
    assert len(rig.posted) == 1 and "CI passed" in rig.posted[0]


def test_pr_timeout_preserves_entry_and_does_not_stall_queue(rig, monkeypatch):
    timeouts = []

    def unavailable(cmd, **kw):
        timeouts.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired("gh", 1)

    monkeypatch.setattr(subprocess, "run", unavailable)
    entry = dict(ci(5), phase="ready")
    rig.put("pr", entry)
    rig.put("b", record())
    rig.waiting.append("b")
    rig.tick()
    assert len(timeouts) == 1 and timeouts[0] and timeouts[0] <= 30
    assert runner.State(rig.config.state_dir).tasks["pr"] == entry
    assert rig.started == ["b"] and not rig.posted


@pytest.mark.parametrize(
    "change", [{"target_repo": "wrong/repo"}, {"fluxion_issue": "OPS-2"}]
)
def test_dct_and_local_authorization_must_agree(rig, monkeypatch, change):
    rig.put("a", record())
    rig.put("b", record())

    async def queue(config):
        task = dict(
            task_id="a",
            target_repo="example/repo",
            fluxion_issue="OPS-1",
            status="queued",
            operation="code_change",
            queued_at="2026-01-01 00:00:00",
        )
        return [dict(task, **change), dict(task, task_id="b")]

    monkeypatch.setattr(runner, "queued", queue)
    with pytest.raises(SystemExit, match="inconsistent"):
        rig.tick()
    assert rig.started == ["b"]
    assert runner.State(rig.config.state_dir).tasks["a"] == record()


def test_status_lists_usable_records_but_returns_failure_on_partial_state(
    rig, monkeypatch, capsys
):
    rig.put("good", record("held"))
    (rig.tasks / "bad.json").write_bytes(b"private note")
    monkeypatch.setattr(runner, "Config", lambda path: rig.config)
    monkeypatch.setattr(sys, "argv", ["runner.py", "status"])
    with pytest.raises(SystemExit, match="unreadable"):
        runner.main()
    out, err = capsys.readouterr()
    assert "bad.json" in err and "private note" not in err
    assert "good OPS-1 held" in out


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(record("queud")),
        json.dumps(record("held", outcome="closed")),
        json.dumps(record(outcome="closed")),
        json.dumps(record(outcome=["private note"])),
        json.dumps(record(pr=["private note"])),
        json.dumps(record(recorded=True)),
        json.dumps(record("ci", pr="u", head="h", ci_checks=0, outcome="closed")),
        json.dumps(record("ready", pr="u", head="h", outcome="closed")),
        '{"phase":"held",' + json.dumps(record())[1:],
        '{"repo":"wrong/repo",' + json.dumps(record())[1:],
        '{"title":NaN,' + json.dumps(record())[1:],
    ],
)
def test_ambiguous_history_authorizes_nothing(rig, monkeypatch, capsys, raw):
    bad = rig.tasks / "a.json"
    bad.write_text(raw)
    rig.put("b", record())
    rig.waiting.extend(["a", "b"])
    monkeypatch.setattr(runner, "Config", lambda path: rig.config)
    monkeypatch.setattr(sys, "argv", ["runner.py", "status"])

    async def issue(identifier):
        return {"title": "Check", "status": "Todo"}

    monkeypatch.setattr(runner, "fluxion_issue", issue)
    with pytest.raises(SystemExit, match="unreadable"):
        runner.main()
    with pytest.raises(SystemExit, match="unreadable"):
        runner.add(rig.config, "OPS-1", "Example/repo")
    with pytest.raises(SystemExit, match="unreadable"):
        rig.tick()
    assert rig.started == ["b"]
    assert bad.read_text() == raw
    out, err = capsys.readouterr()
    assert "private note" not in out + err
    assert "b OPS-1 queued" in out


def test_real_closed_pr_survives_reload_and_missing_actor(rig):
    closed = dict(
        ci(1),
        phase="ready",
        outcome="closed",
        outcome_by=None,
        outcome_at="2026-12-27T12:00:00Z",
        recorded=True,
        record_failures=1,
    )
    rig.put("old", closed)
    rig.put("b", record())
    rig.waiting.extend(["old", "b"])
    rig.tick()
    assert rig.started == ["b"]
    assert runner.State(rig.config.state_dir).tasks["old"] == closed


def test_a_link_cannot_authorize_a_task_or_hide_the_next_job(rig, tmp_path):
    target = tmp_path / "other"
    target.write_text(json.dumps(record()))
    path = rig.tasks / "a.json"
    path.symlink_to(target)
    rig.put("b", record())
    rig.waiting.extend(["a", "b"])
    with pytest.raises(SystemExit, match="unreadable"):
        rig.tick()
    assert rig.started == ["b"] and path.is_symlink()
    assert json.loads(target.read_text()) == record()


@pytest.mark.parametrize(
    "change",
    [
        dict(closedAt=None),
        dict(closedAt="yesterday"),
        dict(closedAt="2026-11-02"),
        dict(closedAt=["private note"]),
        dict(mergedBy={"login": "unexpected"}),
        dict(mergedAt="2026-11-02T12:00:00Z"),
        dict(state="MERGED", mergedAt=None),
        dict(state="MERGED", mergedAt="2026-11-02T12:00:00Z", commits=[]),
        dict(
            state="MERGED",
            mergedAt="2026-11-02T12:00:00Z",
            mergedBy={"login": ["private note"]},
            commits=[{"oid": "a" * 40, "messageHeadline": "check"}],
        ),
    ],
)
def test_bad_pr_reply_cannot_create_bad_history(rig, monkeypatch, change):
    closed = dict(
        state="CLOSED",
        closedAt="2026-11-02T12:00:00Z",
        mergedBy=None,
        mergedAt=None,
        commits=[],
    )
    results = iter([github({**closed, **change}), github(closed)])
    logs = []

    async def issue(identifier):
        return {"id": "i", "productId": "p"}

    async def fluxion(tool, args):
        logs.append((tool, args))

    monkeypatch.setattr(runner, "fluxion_issue", issue)
    monkeypatch.setattr(runner, "fluxion", fluxion)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: next(results))
    pr = dict(ci(1), phase="ready")
    rig.put("pr", pr)
    rig.put("b", record())
    rig.waiting.append("b")
    rig.tick()
    assert not logs and not rig.posted
    assert rig.started == ["b"]
    assert runner.State(rig.config.state_dir).tasks["pr"] == pr
    rig.tick()
    rig.tick()
    result = runner.State(rig.config.state_dir, validate=True)
    result.require_complete()
    assert result.tasks["pr"]["outcome"] == "closed"
    assert result.tasks["pr"]["recorded"] is True
    assert len(logs) == len(rig.posted) == 1
