"""A successful code change in the pilot must come from the delegated edit path."""
import asyncio
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import run_task  # noqa: E402
import sandbox  # noqa: E402

LIMITS = {"allow_network": False, "allow_secrets": False}
PATCH = run_task.ClaudeCode.PATCH
DELTA = b"diff --git a/example b/example\n"


def task(operation, **inputs):
    return dict(operation=operation, inputs=inputs, constraints=LIMITS)


@pytest.mark.parametrize("prompt", [None, "", "  ", []])
@pytest.mark.parametrize("agent", [None, object()])
def test_argv_cannot_substitute_for_an_edit_prompt(prompt, agent):
    launch = {"argv": ["true"], "prompt": "nested"}
    with pytest.raises(run_task.TaskRefused, match="code_change"):
        run_task.launch_of(task("code_change", prompt=prompt, launch=launch), agent)


@pytest.mark.parametrize("operation", ["analysis", "docs", "ops"])
def test_ordinary_commands_and_prompts_are_preserved(operation):
    launch = {"argv": ["true"], "collect": ["out.json"]}
    assert run_task.launch_of(task(operation, launch=launch), None) == launch
    editor = task("code_change", prompt="Fix it", launch=launch)
    assert run_task.launch_of(editor, object()) == {"prompt": "Fix it"}


@pytest.mark.parametrize(
    "name", ["changes.patch", "./changes.patch", "output/changes.patch"]
)
def test_command_cannot_supply_the_reserved_patch_name(name):
    launch = {"argv": ["true"], "collect": [name]}
    with pytest.raises(run_task.TaskRefused, match="changes.patch"):
        run_task.launch_of(task("analysis", launch=launch), None)


@pytest.fixture
def edit(tmp_path, monkeypatch):
    seen = []

    async def call(session, name, **kw):
        if name == "dct_report_artifact":
            assert kw["content"]  # no blank artifact or URI
        seen.append((name, kw))
        return kw

    monkeypatch.setattr(run_task, "call", call)
    agent = run_task.ClaudeCode(tmp_path / "fixture", "fixture", "fixture")
    monkeypatch.setattr(
        run_task,
        "Broker",
        lambda *args: nullcontext(SimpleNamespace(calls=0, refused=[])),
    )

    def perform(content, reply="Report", error=None):
        def work(*args, **kw):
            assert kw["patch"] == PATCH
            files = {} if content is None else {PATCH: content}
            return sandbox.Result(
                0,
                False,
                True,
                0.25,
                json.dumps({"result": reply, "is_error": False}),
                False,
                files,
                error,
            )

        monkeypatch.setattr(sandbox, "run", work)
        result = agent.run("fixture", tmp_path, 60, edit=True)
        run_task.save(tmp_path / "out", result)
        answer = asyncio.run(
            run_task.report(
                None,
                {"task_id": "fixture", "claim_generation": 1},
                result,
                {"commit": "a" * 40},
            )
        )
        assert seen[-1][0] == "dct_complete_task"
        assert sum(name == "dct_complete_task" for name, _ in seen) == 1
        return answer, [kw for name, kw in seen if name == "dct_report_artifact"]

    return perform


@pytest.mark.parametrize("content", [b"", b" \n", None])
@pytest.mark.parametrize("reply", ["Report", ""])
def test_no_delta_reports_failure_without_publishing_a_patch(
    edit, tmp_path, content, reply
):
    answer, artifacts = edit(content, reply)
    assert not answer["success"]
    assert "nothing" in answer["error_message"] or "no patch" in answer["error_message"]
    assert not any(item["artifact_type"] == "code_patch" for item in artifacts)
    assert not (tmp_path / "out" / PATCH).exists()
    assert any(item["title"] == "container-report.json" for item in artifacts)


def test_no_delta_preserves_the_original_collection_failure(edit):
    answer, _ = edit(b"", error="output limit")
    assert not answer["success"] and "output limit" in answer["error_message"]


def test_failed_empty_report_is_not_mistaken_for_success(edit):
    answer, _ = edit(DELTA, reply="")
    assert not answer["success"]
    assert "report.md" in answer["error_message"]


def test_nonempty_patch_reaches_storage_and_mcp_once(edit, tmp_path):
    answer, artifacts = edit(DELTA)
    assert answer["success"]
    assert (tmp_path / "out" / PATCH).read_bytes() == DELTA
    assert [
        row["content"] for row in artifacts if row["artifact_type"] == "code_patch"
    ] == [DELTA.decode()]
    assert any(
        row["title"] == "report.md" and row["content"] == "Report" for row in artifacts
    )


@pytest.mark.parametrize("collect", [None, "changes.patch", {}, [None]])
def test_malformed_command_collection_is_refused_before_claim(collect):
    launch = {"argv": ["true"], "collect": collect}
    with pytest.raises(run_task.TaskRefused, match="collect"):
        run_task.launch_of(task("analysis", launch=launch), None)


@pytest.mark.parametrize("prompt", ["nested", "", None, 42])
@pytest.mark.parametrize("agent", [None, object()])
def test_command_launch_never_selects_the_model(prompt, agent):
    launch = {"argv": ["true"], "prompt": prompt}
    with pytest.raises(run_task.TaskRefused, match="inputs.prompt"):
        run_task.launch_of(task("analysis", launch=launch), agent)


@pytest.mark.parametrize(
    "raw, reason",
    [
        ("no structured reply", "no readable reply"),
        (json.dumps({"is_error": True, "result": "agent stopped"}), "agent stopped"),
        (json.dumps({"is_error": False, "result": None}), "no readable reply"),
        (json.dumps({"is_error": 0, "result": "bad flag"}), "no readable reply"),
    ],
)
@pytest.mark.parametrize("collector", [None, "output limit"])
def test_bad_replies_retain_the_original_collection_error(raw, reason, collector):
    result = sandbox.Result(0, False, True, 0.25, raw, False, {}, collector)
    run_task.ClaudeCode._read_reply(result)
    assert "report.md" not in result.files
    assert reason in result.collect_error
    if collector:
        assert collector in result.collect_error


@pytest.mark.parametrize(
    "models, expected", [(42, []), ({"b": {}, "a": {}}, ["a", "b"])]
)
def test_optional_usage_cannot_hide_an_agent_failure(models, expected):
    raw = json.dumps({"is_error": True, "result": "failed", "modelUsage": models})
    result = sandbox.Result(1, False, True, 0.25, raw, False, {}, "output limit")
    run_task.ClaudeCode._read_reply(result)
    assert result.collect_error == "output limit; the agent failed: failed"
    assert result.enforced["agent"]["models"] == expected


@pytest.mark.parametrize(
    "raw",
    [
        '{"is_error":true,"result":"failed","is_error":false}',
        '{"is_error":false,"result":"ok","is_error":true}',
        '{"is_error":false,"result":"a","result":"b"}',
        '{"is_error":false,"result":"ok","modelUsage":{"a":{},"a":{}}}',
        json.dumps({"is_error": False, "result": chr(0xD800)}),
        json.dumps({"is_error": True, "result": chr(0xDFFF)}),
        '{"result":"ok","is_error":false,"total_cost_usd":NaN}',
        '{"result":"ok","is_error":false,"total_cost_usd":1e9999}',
        '{"result":"failed","is_error":true}\n{"result":"ok","is_error":false}',
        '{"result":"ok","is_error":false}\n  {"result":"lost","is_error":true}',
    ],
)
def test_incoherent_cli_results_cannot_certify_a_patch(raw):
    result = sandbox.Result(0, False, True, 0.25, raw, False, {PATCH: DELTA}, "limit")
    run_task.ClaudeCode._read_reply(result)
    assert result.collect_error == "limit; the agent gave no readable reply"
    assert "report.md" not in result.files
    assert result.files[PATCH] == DELTA  # still available for diagnosis


def test_truncated_log_cannot_certify_a_patch_even_if_a_reply_is_visible():
    raw = json.dumps({"is_error": False, "result": "done"})
    result = sandbox.Result(0, False, True, 0.25, raw, True, {PATCH: DELTA}, None)
    run_task.ClaudeCode._read_reply(result)
    assert result.collect_error and "report.md" not in result.files


def test_cli_text_preserves_unicode_and_allows_preceding_diagnostics():
    text = "One" + chr(0x2028) + "two " + chr(0x1F331)
    report = json.dumps({"is_error": False, "result": text}, ensure_ascii=False)
    raw = 'warning\n{"diagnostic":"ok"}\n' + report + "\n"
    result = sandbox.Result(0, False, True, 0.25, raw, False, {PATCH: DELTA}, None)
    run_task.ClaudeCode._read_reply(result)
    assert not result.collect_error
    assert result.files["report.md"] == text.encode("utf-8")
