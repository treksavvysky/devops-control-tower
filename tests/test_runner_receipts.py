"""Publication and audit receipts across process boundaries. No remote writes."""
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import mcp
import mcp.client.streamable_http
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import publish  # noqa: E402
import runner  # noqa: E402

ID = "f8ab0290-4428-46c5-8e4b-eefa2c6bdb81"
BRANCH = "claude/dct-a-1-f8ab0290"
HEAD = "a" * 40
URL = "https://github.com/o/r/pull/123"
LOG = "Successfully registered Change Control audit log ID row42 for type: Decision."


class Cut(BaseException):
    """Exit between a remote effect and a local save."""


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = SimpleNamespace(
        repos={"o/r": {}}, state_dir=tmp_path, channel="", key=lambda _: "test"
    )
    item = dict(phase="running", issue="A-1", repo="o/r", title="Fix")
    state = runner.State(tmp_path)
    state.tasks[ID] = item
    state.save(ID)
    out = tmp_path / "runs" / ID
    out.mkdir(parents=True)
    (out / "changes.patch").touch()
    r = SimpleNamespace(
        calls=[],
        messages=[],
        started=[],
        queue=[],
        after="cut",
        config=config,
        tick=lambda: runner.tick(config),
        saved=lambda: runner.State(tmp_path).tasks[ID],
    )

    def store(**changes):
        s = runner.State(tmp_path)
        s.tasks[ID].update(changes)
        s.save(ID)

    r.store = store
    r.draft = dict(
        state="OPEN",
        isDraft=True,
        isCrossRepository=False,
        headRepository={"nameWithOwner": "o/r"},
        headRepositoryOwner={"login": "o"},
        headRefName=BRANCH,
        baseRefName="main",
        headRefOid=HEAD,
        url=URL,
        body=runner.pull_request_body(item, ID, "report"),
    )
    r.matches = [r.draft]

    async def queue(_):
        return r.queue

    def git(tree, *args):
        if args[0] == "rev-parse":
            return HEAD
        assert args[0] == "push"
        r.calls.append("push")
        r.before_push = r.saved()
        if r.after == "push-error":
            raise RuntimeError("connection lost")

    def execute(args, **kwargs):
        action = " ".join(args[:3])
        r.calls.append(action)
        if action == "gh pr create":
            if r.after == "cut":
                raise Cut()
            if r.after == "error":
                return subprocess.CompletedProcess(args, 1, "", "unknown")
            return subprocess.CompletedProcess(args, 0, r.after, "")
        if action == "gh pr list":
            assert args[args.index("--repo") + 1] == "o/r"
            assert args[args.index("--head") + 1] == BRANCH
            assert args[args.index("--state") + 1] == "all"
            assert int(args[args.index("--limit") + 1]) == 2
            assert 0 < kwargs["timeout"] <= 10
            if isinstance(r.matches, BaseException):
                raise r.matches
            data = r.matches if isinstance(r.matches, str) else json.dumps(r.matches)
            if getattr(r, "failed", False):
                return subprocess.CompletedProcess(args, 1, data, "failed")
        elif action == "gh run list":
            assert args[args.index("--commit") + 1] == HEAD
            data = '[{"name":"tests","status":"completed","conclusion":"success"}]'
        elif action == "gh pr view":
            data = json.dumps(
                dict(
                    state="CLOSED",
                    commits=[],
                    mergedAt=None,
                    mergedBy=None,
                    closedAt="2026-12-03T12:00:00Z",
                )
            )
        else:
            pytest.fail(action)
        return subprocess.CompletedProcess(args, 0, data, "")

    async def issue(name):
        return {"id": "fixture", "productId": "test"}

    monkeypatch.setattr(
        runner,
        "Slack",
        lambda _: SimpleNamespace(post=lambda _, text: r.messages.append(text)),
    )
    monkeypatch.setattr(runner, "queued", queue)
    monkeypatch.setattr(runner, "run_one", lambda *args: r.started.append(args[-1]))
    monkeypatch.setattr(
        runner, "api", lambda *_: dict(status="completed", target=dict(ref="b" * 40))
    )
    monkeypatch.setattr(runner, "clone_of", lambda *_: tmp_path)
    monkeypatch.setattr(runner, "default_branch", lambda _: "main")
    monkeypatch.setattr(runner, "fluxion_issue", issue)
    monkeypatch.setattr(publish, "commit_patch", lambda *_: None)
    monkeypatch.setattr(publish, "git", git)
    monkeypatch.setattr(subprocess, "run", execute)
    return r


def test_restart_after_creation_recovers_only_the_matching_draft(rig):
    with pytest.raises(Cut):
        rig.tick()
    assert rig.before_push["phase"] == "held"
    assert rig.saved() == rig.before_push
    rig.tick()
    entry = rig.saved()
    assert entry["phase"] == "ci" and "pending_draft" not in entry
    assert (entry["pr"], entry["head"], entry["ci_checks"]) == (URL, HEAD, 0)
    rig.tick()
    assert rig.saved()["phase"] == "ready"
    assert rig.calls == ["push", "gh pr create", "gh pr list", "gh run list"]


def test_positive_response_advances_normally(rig):
    rig.after = URL + "\n"
    rig.tick()
    assert rig.saved()["phase"] == "ci" and "pending_draft" not in rig.saved()
    assert rig.calls == ["push", "gh pr create"]


@pytest.mark.parametrize(
    "after", ["push-error", "error", "", URL + "?other", "success"]
)
def test_uncertain_write_never_enables_another_push(rig, after):
    rig.after = after
    rig.matches = []
    rig.tick()
    assert rig.saved()["phase"] == "held"
    rig.tick()
    assert rig.calls.count("push") == 1
    assert rig.calls.count("gh pr list") == 1


def test_refused_before_push_is_still_refused(rig, monkeypatch):
    def refuse(*_):
        raise publish.Refused("no changes")

    monkeypatch.setattr(publish, "commit_patch", refuse)
    rig.tick()
    assert rig.saved()["phase"] == "refused" and not rig.calls


def test_no_publication_when_local_save_fails(rig, monkeypatch):
    def broken(*args):
        raise OSError("full")

    monkeypatch.setattr(runner.State, "save", broken)
    with pytest.raises(OSError):
        rig.tick()
    assert not rig.calls


@pytest.mark.parametrize(
    "bad",
    [
        {"url": URL + "/files"},
        {"url": URL.replace("o/r", "r/o")},
        {"url": URL[:-3] + "0"},
        {"headRefOid": HEAD[:9]},
        {"headRefOid": "c" * 40},
        {"headRefName": BRANCH + "2"},
        {"baseRefName": "other"},
        {"state": "MERGED"},
        {"state": "CLOSED"},
        {"isDraft": False},
        {"isDraft": 1},
        {"isCrossRepository": True},
        {"headRepository": {"nameWithOwner": "p/r"}},
        {"headRepositoryOwner": None},
        {"body": "another task"},
        {"body": None},
    ],
)
def test_mismatches_stay_held(rig, bad):
    with pytest.raises(Cut):
        rig.tick()
    rig.draft.update(bad)
    rig.tick()
    assert rig.saved()["phase"] == "held" and "pr" not in rig.saved()
    assert rig.calls == ["push", "gh pr create", "gh pr list"]


@pytest.mark.parametrize(
    "matches",
    [
        [],
        {},
        [None],
        "partial",
        None,
        TimeoutError(),
        "two",
    ],
)
def test_bounded_probes_do_not_block_a_neighbor(rig, matches):
    with pytest.raises(Cut):
        rig.tick()
    rig.matches = [rig.draft, rig.draft] if matches == "two" else matches
    other = runner.State(rig.config.state_dir)
    other.tasks["next"] = dict(phase="queued", issue="A-2", title="Two", repo="o/r")
    other.save("next")
    rig.queue = [dict(task_id="next", target_repo="o/r", fluxion_issue="A-2")]
    rig.tick()
    assert rig.started == rig.queue
    rig.queue = []
    for _ in range(6):
        rig.tick()
    assert rig.saved()["phase"] == "held"
    assert rig.calls == ["push", "gh pr create"] + 3 * ["gh pr list"]
    assert len(rig.messages) == 1 and "reconcile" in rig.messages[0].lower()


@pytest.mark.parametrize(
    "change",
    [
        {"task": "other"},
        {"branch": "other"},
        {"repo": "p/r"},
        {"head": "a"},
        {"base": None},
        {"probes": -1},
        {"probes": True},
        {"probes": "1"},
    ],
)
def test_invalid_pending_receipt_authorizes_nothing(rig, change):
    with pytest.raises(Cut):
        rig.tick()
    rig.store(pending_draft={**rig.saved()["pending_draft"], **change})
    rig.tick()
    assert rig.saved()["phase"] == "held"
    assert rig.calls == ["push", "gh pr create"]


def test_removing_repository_stops_recovery(rig):
    with pytest.raises(Cut):
        rig.tick()
    rig.config.repos.clear()
    rig.tick()
    assert rig.calls == ["push", "gh pr create"]
    assert rig.saved()["phase"] == "held"


@pytest.fixture
def audit(rig, tmp_path, monkeypatch):
    """Exercise the actual runner.fluxion adapter against an in-process MCP double."""
    rig.store(phase="ready", pr=URL, head=HEAD, ci_checks=1)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"fluxion": {"url": "fixture", "headers": {}}}})
    )
    rig.properties = {"requestKey": {"type": "string"}}
    rig.reply = SimpleNamespace(
        isError=False, content=[SimpleNamespace(type="text", text=LOG)]
    )
    rig.sent = []
    rig.before = []

    @asynccontextmanager
    async def streams(*_):
        yield (None, None)

    @asynccontextmanager
    async def session(*_):
        yield interaction

    async def initialize():
        pass

    async def tools():
        if isinstance(rig.properties, Exception):
            raise rig.properties
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="create_change_log", inputSchema={"properties": rig.properties}
                )
            ]
        )

    async def call(name, args):
        assert name == "create_change_log"
        rig.before.append(rig.saved())
        rig.sent.append(args)
        if isinstance(rig.reply, BaseException):
            raise rig.reply
        return rig.reply

    interaction = SimpleNamespace(
        initialize=initialize, list_tools=tools, call_tool=call
    )
    monkeypatch.setattr(mcp, "ClientSession", session)
    monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", streams)
    return rig


@pytest.mark.parametrize("fault", [Cut(), TimeoutError("reply lost")])
def test_same_decision_same_request_after_interruption(audit, fault):
    original = audit.reply
    audit.reply = fault
    if isinstance(fault, Cut):
        with pytest.raises(Cut):
            audit.tick()
    else:
        audit.tick()
    assert "recorded" not in audit.saved()
    audit.reply = original
    audit.tick()
    audit.tick()
    assert audit.saved()["recorded"] is True
    assert audit.saved()["outcome_receipt"] == "row42"
    assert audit.calls == ["gh pr view"]
    assert len(audit.messages) == 1
    first, retry = audit.sent
    assert first == retry and ID in first["requestKey"]
    assert all(row["outcome_key"] == first["requestKey"] for row in audit.before)


@pytest.mark.parametrize(
    "properties", [{}, {"requestKey": {"type": "boolean"}}, OSError()]
)
def test_no_legacy_write_when_capability_missing(audit, properties):
    audit.properties = properties
    audit.tick()
    assert not audit.sent
    assert audit.saved().get("recorded") is None
    audit.properties = {"requestKey": {"type": "string"}}
    audit.tick()
    assert len(audit.sent) == 1 and audit.saved()["recorded"] is True


@pytest.mark.parametrize(
    "prior",
    [
        {"record_failures": 1},
        {"outcome_key": "another"},
        {"outcome_key": None},
        {"record_failures": 0},
    ],
)
def test_no_replay_of_historical_or_inconsistent_outcome(audit, prior):
    audit.store(
        outcome="closed", outcome_by=None, outcome_at="2026-12-03T12:00:00Z", **prior
    )
    audit.tick()
    audit.tick()
    assert not audit.sent and audit.saved()["recorded"] is False
    assert len(audit.messages) == 1 and "reconcile" in audit.messages[0].lower()


@pytest.mark.parametrize(
    "texts",
    [
        [],
        ["ok"],
        [LOG, LOG],
        [LOG.replace("Decision", "Deployment")],
        [LOG.replace("row42", "")],
        [LOG + " more"],
        [LOG.replace("row42", "a b")],
    ],
)
def test_ambiguous_or_failed_reply_is_not_a_receipt(audit, texts):
    audit.reply.content = [SimpleNamespace(type="text", text=v) for v in texts]
    audit.tick()
    assert len(audit.sent) == 1 and "recorded" not in audit.saved()
    assert audit.saved()["record_failures"] == 1
    audit.reply.isError = True
    audit.reply.content = [SimpleNamespace(type="text", text=LOG)]
    audit.tick()
    assert audit.saved()["record_failures"] == 2
    assert "recorded" not in audit.saved()


def test_failure_and_duplicate_fields_never_count_as_success(rig):
    with pytest.raises(Cut):
        rig.tick()
    rig.failed = True
    rig.tick()
    assert rig.saved()["phase"] == "held"
    rig.failed = False
    rig.matches = json.dumps([rig.draft]).replace(
        '"state": "OPEN"', '"state": "CLOSED", "state": "OPEN"'
    )
    rig.tick()
    assert rig.saved()["phase"] == "held"
    rig.matches = [rig.draft]
    rig.tick()
    assert rig.saved()["phase"] == "ci"
    assert rig.calls.count("push") == 1 and rig.calls.count("gh pr create") == 1


def test_interrupting_a_lookup_consumes_its_attempt(rig):
    with pytest.raises(Cut):
        rig.tick()
    rig.matches = Cut()
    for i in range(3):
        with pytest.raises(Cut):
            rig.tick()
        assert rig.saved()["pending_draft"]["probes"] == i + 1
    rig.tick()
    rig.tick()
    assert rig.calls.count("gh pr list") == 3
    assert len(rig.messages) == 1 and rig.saved()["phase"] == "held"


def test_unsupported_server_is_visible_and_eventually_stops(audit, capsys):
    audit.properties = {}
    audit.tick()
    assert "does not advertise keyed receipts" in capsys.readouterr().err
    audit.store(record_failures=59)
    audit.tick()
    audit.tick()
    assert audit.saved()["recorded"] is False
    assert not audit.sent and len(audit.messages) == 2
