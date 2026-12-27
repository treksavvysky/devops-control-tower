"""The unattended runner and its publisher."""

import json
import subprocess
import sys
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
    "conclusion,phase", [("success", "ready"), ("failure", "ci_failed")]
)
def test_ci_result_is_reported(monkeypatch, conclusion, phase):
    runs = [{"name": "CI", "status": "completed", "conclusion": conclusion}]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(runs), ""),
    )
    entry = {"repo": "o/r", "head": "f", "ci_checks": 0, "issue": "A-1", "pr": "u"}
    runner.check_ci(Quiet(), entry)
    assert entry["phase"] == phase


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
