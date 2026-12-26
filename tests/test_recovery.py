"""DEVOPS-CON-18. No live Atlas calls or external notifications."""

import fcntl
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from pilot import recovery
from tests.test_objective import scenario


def test_controls(tmp_path):
    recovery.check_controls(tmp_path, "first")
    recovery.mark_cancelled(tmp_path, "first")
    with pytest.raises(RuntimeError, match="cancelled"):
        recovery.check_controls(tmp_path, "first")
    recovery.check_controls(tmp_path, "other")
    (tmp_path / "paused").touch()
    with pytest.raises(RuntimeError, match="paused"):
        recovery.check_controls(tmp_path, "other")


def test_independent_monitor(tmp_path):
    observer = tmp_path / "observer"
    observer.mkdir()
    heartbeat = tmp_path / "heartbeat"
    sink = tmp_path / "received"
    notifier = tmp_path / "notify"
    notifier.write_text('#!/bin/sh\ncat >> "$(dirname "$0")/received"\n')
    notifier.chmod(0o700)

    def watch():
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pilot.recovery",
                "--state",
                observer,
                "monitor",
                heartbeat,
                notifier,
            ]
        ).returncode

    recovery.heartbeat(tmp_path)
    assert watch() == 0
    assert not sink.exists()
    heartbeat.write_text(str(time.time_ns() - 121 * 10**9))
    assert watch() == 2
    assert "stale" in sink.read_text()
    heartbeat.unlink()
    assert watch() == 2
    assert sink.read_text().count("stale") == 1
    recovery.heartbeat(tmp_path)
    assert watch() == 0
    assert "recovered" in sink.read_text()


def test_retry_delivery(tmp_path):
    def fail(message):
        raise OSError("unavailable")

    path = tmp_path / "heartbeat"
    path.write_text("malformed")
    with pytest.raises(OSError):
        recovery.monitor(path, tmp_path, fail)
    path.write_text(str(time.time_ns() + 3600 * 10**9))
    notifications = []
    assert not recovery.monitor(path, tmp_path, notifications.append)
    assert len(notifications) == 1


def test_refuse_active_backup(tmp_path):
    for name in ("runtime.lock", "dispatch.lock"):
        with (tmp_path / name).open("a") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with pytest.raises(BlockingIOError):
                recovery.backup(tmp_path, tmp_path / "copy")


def test_backup_restore(tmp_path):
    from pilot.objective import plan
    from tests.test_authority import provision, receipt
    from tests.test_runtime import running_pilot

    state, copy, restored = [tmp_path / x for x in ("source", "copy", "restored")]
    state.mkdir(mode=0o700)
    obj, grant, history = scenario()
    task = plan(obj, grant, history)["task"]
    key = task["idempotency_key"]
    provision(state, obj, grant, history)
    with running_pilot(state) as client:
        response = client.post("/tasks/enqueue", json=task)
        assert response.status_code == 201, response.text
        task_id = response.json()["task_id"]
    from pilot.dispatch import dispatch, result
    from tests.test_dispatch import FakeAtlas

    atlas = FakeAtlas()
    transport = atlas.transport()
    dispatch(state, task, transport)
    digest = receipt(state, task, atlas.reply["job_id"])
    history.verified[key] = digest
    provision(state, obj, grant, history)
    with pytest.raises(ValueError, match="unbound"):
        recovery.backup(state, copy)
    atlas.reply["state"] = "succeeded"
    result(state, key, transport)
    recovery.mark_cancelled(state, key)
    pinned = recovery.backup(state, copy)
    recovery.restore(copy, restored, pinned)
    with pytest.raises(RuntimeError, match="paused"):
        recovery.check_controls(restored, key)
    with closing(sqlite3.connect(restored / "dispatch.sqlite3")) as db:
        assert db.execute("SELECT task_key FROM attempts").fetchone() == (key,)
    assert not (restored / "trust.json").exists()
    assert not (restored / "snapshot.json").exists()
    with closing(sqlite3.connect(restored / "authority.sqlite3")) as db:
        assert db.execute("SELECT seq FROM seen").fetchone() == (1,)
    provision(restored, obj, grant, history, sequence=3)
    with running_pilot(restored) as client:
        assert client.get(f"/tasks/{task_id}").json()["idempotency_key"] == key
    (restored / "paused").unlink()
    with pytest.raises(RuntimeError, match="cancelled"):
        recovery.check_controls(restored, key)
    with pytest.raises(FileExistsError):
        recovery.restore(copy, restored, pinned)
    target = tmp_path / "damaged"
    with pytest.raises(ValueError, match="manifest"):
        recovery.restore(copy, target, "0" * 64)
    evidence = copy / "evidence" / f"{digest}.json"
    evidence.write_bytes(b"incorrect")
    with pytest.raises(ValueError, match="checksum"):
        recovery.restore(copy, target, pinned)
    evidence.unlink()
    with pytest.raises(ValueError, match="missing"):
        recovery.restore(copy, target, pinned)
    assert not target.exists()


def test_recover_ambiguous_attempt(tmp_path):
    from pilot.dispatch import dispatch
    from tests.test_dispatch import FakeAtlas, setup_review

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    task = setup_review(state)
    atlas = FakeAtlas()
    atlas.lose_ack = True
    transport = atlas.transport()
    with pytest.raises(TimeoutError):
        dispatch(state, task, transport)
    copy, restored = tmp_path / "copy", tmp_path / "restored"
    recovery.restore(copy, restored, recovery.backup(state, copy))
    key = task["idempotency_key"]
    statuses = recovery.observe(restored, [key], transport)
    assert statuses[key]["job_id"] == atlas.reply["job_id"]
    assert [argv[1] for argv, _ in atlas.calls] == ["submit", "status"]
    beat = (restored / "heartbeat").read_bytes()
    with pytest.raises(LookupError):
        recovery.observe(restored, [key, "unknown"], transport)
    assert (restored / "heartbeat").read_bytes() == beat
