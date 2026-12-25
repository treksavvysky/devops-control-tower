"""Agent mode of the pilot executor (DEVOPS-CON-12)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_pilot_sandbox import _available

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import run_task  # noqa: E402

LIMITS = {"allow_network": False, "allow_secrets": False}
TOKEN = "the-real-token"

# Stands in for the Claude CLI: replies with what it was given
FAKE = """#!/usr/bin/python3
import json, os, sys
print("a warning")
seen = {"prompt": sys.argv[2], "env": dict(os.environ), "files": os.listdir(".")}
print(json.dumps({"result": json.dumps(seen), "is_error": %s, "num_turns": 1}))
"""


def agent(tmp_path, is_error=False, script=None):
    binary = tmp_path / "claude"
    binary.write_text(script or FAKE % is_error)
    binary.chmod(0o755)
    return run_task.ClaudeCode(binary, TOKEN, "some-model")


@pytest.fixture
def source(tmp_path):
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "a.txt").write_text("x")
    return tmp_path / "source"


def test_a_prompt_needs_an_agent(tmp_path):
    task = {"inputs": {"prompt": "Look"}, "constraints": LIMITS}
    with pytest.raises(run_task.TaskRefused, match="no model token"):
        run_task.launch_of(task, None)
    assert run_task.launch_of(task, agent(tmp_path)) == {"prompt": "Look"}


def test_network_and_secrets_are_refused_for_agents_too(tmp_path):
    for name in LIMITS:
        task = {"inputs": {"prompt": "Look"}, "constraints": {**LIMITS, name: True}}
        with pytest.raises(run_task.TaskRefused):
            run_task.launch_of(task, agent(tmp_path))


needs_container = pytest.mark.skipif(
    not _available(), reason="needs bubblewrap and a user session"
)


@needs_container
def test_the_reply_becomes_the_report_and_the_token_stays_out(tmp_path, source):
    result = agent(tmp_path).run("Look; $(id)", source, 20)
    assert result.collect_error is None
    seen = json.loads(result.files["report.md"])
    assert seen["prompt"] == "Look; $(id)" and seen["files"] == ["a.txt"]
    assert TOKEN not in result.log
    assert result.enforced["agent"]["num_turns"] == 1
    assert result.enforced["broker"] == {"calls": 0, "refused": []}


@needs_container
@pytest.mark.parametrize("script", [None, "#!/bin/sh\necho no json\n"])
def test_a_failed_agent_is_not_a_report(tmp_path, source, script):
    result = agent(tmp_path, is_error=True, script=script).run("Look", source, 20)
    assert result.collect_error and "report.md" not in result.files


# Edits like an agent would, and leaves a cache behind
EDITOR = """#!/usr/bin/python3
import json, os, sys
if %s:
    open("a.txt", "w").write("changed\\n")
    open("new.txt", "w").write("new\\n")
    os.path.exists("old.txt") and os.remove("old.txt")
    os.mkdir("cache"); open("cache/x", "w").write("x")
tools = sys.argv[sys.argv.index("--tools") + 1]
print(json.dumps({"result": tools, "is_error": False}))
"""


@needs_container
def test_a_code_change_comes_back_as_a_patch(tmp_path, source):
    (source / "old.txt").write_text("old\n")
    (source / ".gitignore").write_text("cache/\n")
    result = agent(tmp_path, script=EDITOR % True).run("Fix", source, 20, edit=True)
    assert result.collect_error is None
    assert result.files["report.md"].decode().endswith(",Edit,Write")
    assert (source / "a.txt").read_text() == "x"  # the original is untouched
    patch = result.files["changes.patch"]
    subprocess.run(["git", "apply"], input=patch, cwd=source, check=True)
    names = sorted(p.name for p in source.iterdir())
    assert names == [".gitignore", "a.txt", "new.txt"]
    assert (source / "a.txt").read_text() == "changed\n"


@needs_container
def test_a_code_change_that_changes_nothing_fails(tmp_path, source):
    result = agent(tmp_path, script=EDITOR % False).run("Fix", source, 20, edit=True)
    assert result.collect_error == "the agent changed nothing"


@needs_container
def test_other_tasks_get_no_editing_tools_and_no_patch(tmp_path, source):
    result = agent(tmp_path, script=EDITOR % True).run("Look", source, 20)
    assert result.files["report.md"] == b"Read,Grep,Glob,Bash"
    assert "changes.patch" not in result.files
