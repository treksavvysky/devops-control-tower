"""The unattended runner and its publisher."""

import io
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import publish  # noqa: E402
import runner  # noqa: E402


def run(tree, *args):
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "t")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "t@example.invalid")
    tree = tmp_path / "repo"
    tree.mkdir()
    run(tree, "init", "-q", "-b", "main")
    (tree / "a.txt").write_text("one\n")
    run(tree, "add", ".")
    run(tree, "commit", "-q", "-m", "first")
    return tree


def patch_for(repo, tmp_path, change):
    """A patch like the sandbox's, leaving ``repo`` as it was."""
    change(repo)
    run(repo, "add", "-A")
    patch = tmp_path / "changes.patch"
    patch.write_text(run(repo, "diff", "--cached", "--binary"))
    run(repo, "reset", "-q", "--hard")
    return patch


def commit(repo, tmp_path, patch):
    head = run(repo, "rev-parse", "HEAD").strip()
    into = tmp_path / "tree"
    return publish.commit_patch(repo, head, patch, "claude/x", "msg", into), into


def test_a_patch_becomes_one_commit_on_a_branch(repo, tmp_path):
    patch = patch_for(repo, tmp_path, lambda t: (t / "a.txt").write_text("two\n"))
    paths, tree = commit(repo, tmp_path, patch)
    assert paths == ["a.txt"]
    assert run(tree, "rev-parse", "--abbrev-ref", "HEAD").strip() == "claude/x"
    assert (tree / "a.txt").read_text() == "two\n"


def workflow(tree):
    (tree / ".github" / "workflows").mkdir(parents=True)
    (tree / ".github" / "workflows" / "x.yml").write_text("on: push\n")


@pytest.mark.parametrize(
    "change",
    [
        workflow,
        lambda t: (t / "link").symlink_to("/etc/passwd"),
        lambda t: (t / ".gitattributes").write_text("* filter=x\n"),
    ],
    ids=["workflow", "symlink", "gitattributes"],
)
def test_patches_that_could_widen_access_are_refused(repo, tmp_path, change):
    patch = patch_for(repo, tmp_path, change)
    with pytest.raises(publish.Refused):
        commit(repo, tmp_path, patch)


def test_agent_text_notifies_nobody():
    assert "@someone" not in publish.quiet("ping @someone")


@pytest.fixture
def config(tmp_path):
    keys = tmp_path / "keys.env"
    keys.write_text("RUNNER_KEY=r\nSUBMITTER_KEY=s\n")
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "server": "http://127.0.0.1:1",
                "keys_file": str(keys),
                "model_token_file": str(tmp_path / "token"),
                "state_dir": str(tmp_path / "state"),
                "slack_channel": "#x",
                "repos": {"o/r": {"test": "make test"}},
            }
        )
    )
    return runner.Config(path)


class Quiet:
    def __init__(self):
        self.said = []

    def post(self, entry, text):
        self.said.append(text)


def test_the_task_pins_the_commit_and_names_the_issue(config):
    issue = {"title": "Cap it", "acceptanceCriteria": "- capped"}
    task = runner.build_task(config, "o/r", "ABC-1", issue, "f" * 40)
    assert task["operation"] == "code_change"
    assert task["target"] == {"repo": "o/r", "ref": "f" * 40}
    assert task["fluxion_issue"] == "ABC-1"
    assert "- capped" in task["inputs"]["prompt"]
    assert "make test" in task["inputs"]["prompt"]


@pytest.mark.parametrize(
    "status,phase", [("held", "held"), ("failed", "failed"), ("queued", "queued")]
)
def test_a_task_that_did_not_complete_is_not_published(
    config, monkeypatch, status, phase
):
    monkeypatch.setattr(runner, "api", lambda *a, **k: {"status": status})
    monkeypatch.setattr(publish, "publish", lambda **k: pytest.fail("published"))
    state = runner.State(config.state_dir)
    state.tasks["t1"] = {"issue": "ABC-1", "repo": "o/r", "phase": "running"}
    runner.finish(config, state, Quiet(), "t1")
    assert state.tasks["t1"]["phase"] == phase


@pytest.fixture
def add_issue(config, repo, monkeypatch):
    """Add an issue with the given status; returns what was sent to DCT."""
    run(repo, "update-ref", "refs/remotes/origin/HEAD", "HEAD")
    sent = []

    def api(config, key, path, body):
        sent.append(body)
        return {"task_id": "t1"}

    def add(status):
        async def fluxion_issue(identifier):
            return {"title": "Cap it", "status": status}

        monkeypatch.setattr(runner, "fluxion_issue", fluxion_issue)
        runner.add(config, "ABC-1", "o/r")

    monkeypatch.setattr(runner, "api", api)
    monkeypatch.setattr(runner, "clone_of", lambda *a: repo)
    monkeypatch.setattr(runner, "Slack", lambda channel: Quiet())
    return add, sent


@pytest.mark.parametrize("status", ["Done", "Cancelled", "DONE", "cancelled"])
def test_a_closed_issue_is_not_queued(config, add_issue, status):
    add, sent = add_issue
    with pytest.raises(SystemExit, match=f"ABC-1 is {status}"):
        add(status)
    assert not sent
    assert not runner.State(config.state_dir).tasks


@pytest.mark.parametrize("status", ["Backlog", "Todo", "In Progress", "In Review"])
def test_an_open_issue_is_queued(config, add_issue, status):
    add, sent = add_issue
    add(status)
    assert [task["fluxion_issue"] for task in sent] == ["ABC-1"]
    assert runner.State(config.state_dir).tasks["t1"]["phase"] == "queued"
    assert (
        runner.State(config.state_dir).tasks["t1"]["approved_ref"]
        == sent[0]["target"]["ref"]
    )


def test_adding_during_a_tick_is_not_lost(config):
    running = runner.State(config.state_dir)
    running.tasks["a"] = {"phase": "running"}
    running.save("a")
    adding = runner.State(config.state_dir)
    adding.tasks["b"] = {"phase": "queued"}
    adding.save("b")
    running.save("a")
    assert set(runner.State(config.state_dir).tasks) == {"a", "b"}


@pytest.mark.parametrize(
    "conclusions,phase,result",
    [
        (["success"], "ready", "CI passed"),
        (["success", "skipped"], "ready", "CI passed"),
        (["neutral", "success"], "ready", "CI passed"),
        (["failure"], "ci_failed", "CI failed (CI0)"),
        (["success", "cancelled"], "ci_failed", "CI failed (CI1)"),
        (["timed_out"], "ci_failed", "CI failed (CI0)"),
        (["something_new"], "ci_failed", "CI failed (CI0)"),
        (["skipped", "failure", "neutral"], "ci_failed", "CI failed (CI1)"),
        (["skipped"], "ci_unknown", "no check ran"),
        (["neutral"], "ci_unknown", "no check ran"),
        (["skipped", "neutral"], "ci_unknown", "no check ran"),
    ],
)
def test_ci_result_is_reported(monkeypatch, conclusions, phase, result):
    runs = [
        {"name": f"CI{i}", "status": "completed", "conclusion": conclusion}
        for i, conclusion in enumerate(conclusions)
    ]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(runs), ""),
    )
    entry = {"repo": "o/r", "head": "f", "ci_checks": 0, "issue": "A-1", "pr": "u"}
    slack = Quiet()
    runner.check_ci(slack, entry)
    assert entry["phase"] == phase
    assert len(slack.said) == 1 and slack.said[0].startswith(f"A-1 {result}")


def test_a_commit_the_source_has_only_fetched_can_be_published(repo, tmp_path):
    """The runner's clone fetches; its local branch stays where it was cloned."""
    clone = tmp_path / "runner-clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    (repo / "later.txt").write_text("merged since\n")
    publish.git(repo, "add", "-A")
    publish.git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-q",
        "-m",
        "later",
    )
    head = publish.git(repo, "rev-parse", "HEAD").strip()
    publish.git(clone, "fetch", "-q", "origin")
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/new.txt b/new.txt\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+x\n"
    )
    into = tmp_path / "published"
    assert publish.commit_patch(clone, head, patch, "claude/x", "msg", into) == [
        "new.txt"
    ]
    assert publish.git(into, "rev-parse", "HEAD~1").strip() == head


def test_the_task_carries_the_issues_criteria(config):
    text = "- [ ] caps at ten\n  even after a restart\n2. logs it"
    issue = {"title": "Cap it", "acceptanceCriteria": text}
    task = runner.build_task(config, "o/r", "ABC-1", issue, "f" * 40)
    assert task["acceptance_criteria"] == [
        "caps at ten even after a restart",
        "logs it",
    ]
    assert runner.criteria_of("One.\n\nTwo.") == ["One.", "Two."]
    assert runner.criteria_of(None) == []


def test_the_message_lists_what_nobody_checked(tmp_path):
    (tmp_path / "report.md").write_text(
        "Done.\n\n## Not verified\n- the live <!channel> host\n\n## Notes\n- other\n"
    )
    usage = {
        "duration_ms": 90000,
        "num_turns": 7,
        "total_cost_usd": 0.5,
        "models": ["m"],
    }
    entry = {"issue": "A-1", "pr": "u", "criteria": ["capped"], "usage": usage}
    text = runner.card(entry, tmp_path, "CI passed")
    assert "A-1 CI passed: u" in text
    assert "none checked against the change:\n• capped" in text
    assert "&lt;!channel&gt;" in text and "other" not in text
    assert "m, 7 turns, 1.5 min, $0.50 at list price" in text
    del entry["usage"]
    assert "Run: not recorded" in runner.card(entry, None, "CI passed")


def http_error(code, body):
    return urllib.error.HTTPError("u", code, "", {}, io.BytesIO(body.encode()))


@pytest.mark.parametrize(
    "entry,again",
    [
        ({"phase": "failed"}, True),
        ({"phase": "ready", "outcome": "closed"}, True),
        ({"phase": "ready"}, False),
        ({"phase": "held"}, False),
        ({"phase": "held", "outcome": "closed"}, False),
        ({}, False),
    ],
)
def test_only_an_attempt_that_came_to_nothing_is_queued_again(
    config, monkeypatch, entry, again
):
    keys = []

    def api(config, key, path, task):
        keys.append(task["idempotency_key"])
        if len(keys) == 1:
            raise http_error(409, json.dumps({"task_id": "old"}))
        return {"task_id": "new"}

    monkeypatch.setattr(runner, "api", api)
    state = runner.State(config.state_dir)
    state.tasks["old"] = entry
    task = {"idempotency_key": "k"}
    if again:
        assert runner.enqueue(config, state, task) == {"task_id": "new"}
        assert keys == ["k", "k-r2"]
    else:
        with pytest.raises(SystemExit, match="Already queued"):
            runner.enqueue(config, state, task)


@pytest.mark.parametrize(
    "state,later,outcome",
    [
        ("OPEN", [], None),
        ("CLOSED", [], "closed"),
        ("MERGED", [], "merged as is"),
        ("MERGED", ["Merge branch 'main' into x"], "merged as is"),
        ("MERGED", ["Fix the cap"], "merged after changes"),
    ],
)
def test_what_happened_to_the_pull_request(state, later, outcome):
    commits = [{"oid": "h", "messageHeadline": "agent"}]
    commits += [{"oid": str(i), "messageHeadline": t} for i, t in enumerate(later)]
    pull = {"state": state, "commits": commits}
    assert runner.outcome_of({"head": "h"}, pull) == outcome
    if state == "MERGED":  # the branch was rewritten
        assert runner.outcome_of({"head": "gone"}, pull) == "merged after changes"


def test_an_outcome_is_recorded_once_fluxion_answers(config, monkeypatch):
    pull = {
        "state": "MERGED",
        "commits": [{"oid": "h", "messageHeadline": "agent"}],
        "mergedBy": {"login": "george"},
        "mergedAt": "2026-12-27T17:00:00Z",
        "closedAt": "2026-12-27T17:00:00Z",
    }
    views, logs, down = [], [], [True]

    def view(*args, **kwargs):
        views.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(pull), "")

    async def fluxion_issue(identifier):
        return {"id": "i", "productId": "p"}

    async def fluxion(tool, arguments):
        if down:
            down.pop()
            raise RuntimeError("down")
        logs.append((tool, arguments))

    monkeypatch.setattr(subprocess, "run", view)
    monkeypatch.setattr(runner, "fluxion_issue", fluxion_issue)
    monkeypatch.setattr(runner, "fluxion", fluxion)
    slack = Quiet()
    entry = {"issue": "A-1", "pr": "u", "head": "h", "phase": "ready"}
    runner.record_outcome(config, slack, "t1", entry)
    assert "recorded" not in entry
    runner.record_outcome(config, slack, "t1", entry)
    assert entry["recorded"] is True
    assert slack.said == ["A-1 merged as is: u"]
    assert len(views) == 1
    assert logs[0][0] == "create_change_log"
    assert logs[0][1]["approvedBy"] == "george"


def test_the_alert_is_sent_once(tmp_path):
    sent = tmp_path / "sent"
    fake = tmp_path / "bin" / "slack-bot"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$3" >> {sent}\n')
    fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{fake.parent}:/usr/bin:/bin"}
    script = Path(__file__).parent.parent / "pilot" / "alert.sh"
    for _ in range(2):
        subprocess.run(["/bin/sh", str(script)], env=env, check=True)
    assert len(sent.read_text().splitlines()) == 1


@pytest.mark.parametrize("figures", [True, False])
def test_a_failed_runs_figures_are_kept(config, monkeypatch, figures):
    monkeypatch.setattr(runner, "api", lambda *a, **k: {"status": "failed"})
    run_dir = config.state_dir / "runs" / "t1"
    run_dir.mkdir(parents=True)
    usage = {"duration_ms": 1, "num_turns": 2, "total_cost_usd": 3, "models": ["m"]}
    if figures:
        (run_dir / "usage.json").write_text(json.dumps(usage))
    state = runner.State(config.state_dir)
    state.tasks["t1"] = {"issue": "A-1", "repo": "o/r", "phase": "running"}
    slack = Quiet()
    runner.finish(config, state, slack, "t1")
    assert state.tasks["t1"].get("usage") == (usage if figures else None)
    assert ("2 turns" in slack.said[0]) is figures


def test_a_failed_github_lookup_changes_nothing(config, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "HTTP 502"),
    )
    entry = {"issue": "A-1", "pr": "u", "head": "h", "phase": "ready"}
    before = dict(entry)
    slack = Quiet()
    runner.record_outcome(config, slack, "t1", entry)
    assert entry == before and not slack.said
