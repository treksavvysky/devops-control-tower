"""DEVOPS-CON-35/37. Inspect durable state outside each enqueue request."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from devops_control_tower import api, mcp
from devops_control_tower.api import app
from devops_control_tower.core import enhanced_orchestrator
from devops_control_tower.cwom import task_adapter
from devops_control_tower.db import base
from devops_control_tower.db.audit_models import AuditLogModel
from devops_control_tower.db.audit_service import AuditService
from devops_control_tower.db.cwom_models import CWOMContextPacketModel, CWOMRepoModel
from devops_control_tower.db.models import TaskModel
from tests.conftest import TEST_IDENTITY, auth_as
from tests.test_lease_fencing import backend  # noqa: F401

TASK = dict(
    objective="Check the target branch",
    operation="analysis",
    target={"repo": "testorg/sample"},
    idempotency_key="enqueue-1",
)


def _mcp(**args):
    # Exercise FastMCP's JSON preprocessing and parameter validation, not just
    # the Python function. The tool returns JSON text as MCP content.
    content, _ = asyncio.run(mcp.server.call_tool("dct_enqueue_task", {**TASK, **args}))
    return json.loads(content[0].text)


@pytest.fixture
def sessions(backend, monkeypatch):  # noqa: F811
    factory = backend["SM"]

    def request_db():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, base.get_db, request_db)
    return factory


@pytest.fixture(params=["mcp", "rest"])
def enqueue(request, sessions):
    if request.param == "mcp":
        return _mcp

    client = request.getfixturevalue("client")

    def rest(**args):
        payload = {**TASK, "requested_by": {"id": "ignored", "kind": "agent"}, **args}
        response = client.post("/tasks/enqueue", json=payload)
        return {
            "success": response.status_code == 201,
            "http_status": response.status_code,
            **response.json(),
        }

    return rest


def _counts(sessions):
    with sessions() as db:
        return {
            table.name: db.scalar(select(func.count()).select_from(table))
            for table in base.Base.metadata.tables.values()
        }


@pytest.mark.parametrize(
    "refs, expected",
    [
        ({"target_ref": "null"}, "null"),
        ({"target_ref": "null", "ref": "other"}, "null"),
        ({"ref": "null"}, "null"),
        ({"target": {"repo": "testorg/sample", "ref": "null"}}, "null"),
        ({"target_ref": None, "ref": None}, "main"),
        ({"target_ref": "  release  "}, "  release  "),
        ({"target": {"repo": "testorg/sample", "ref": None}}, "main"),
        ({}, "main"),
        ({"target_ref": "  ", "ref": "release"}, "release"),
        ({"ref": "\t", "target": {"repo": "testorg/sample", "ref": "v1"}}, "v1"),
        ({"target": {"repo": "testorg/sample", "ref": "\u2003 "}}, "main"),
        ({"target_ref": "main", "ref": "release"}, "main"),
    ],
)
def test_ref_over_fastmcp(sessions, refs, expected):
    result = _mcp(**refs)
    assert result["success"], result
    with sessions() as db:
        assert db.query(TaskModel).one().target_ref == expected
        assert db.query(CWOMContextPacketModel).one().meta["task_ref"] == expected


@pytest.mark.parametrize(
    "ref", ["dev", "x" * 200, "ø" * 256], ids=["dev", "long", "unicode-limit"]
)
def test_task_ref_does_not_set_repo_default(sessions, enqueue, ref):
    result = enqueue(target={"repo": "testorg/sample", "ref": ref})
    assert result["success"], result
    with sessions() as db:
        task = db.query(TaskModel).one()
        assert task.target_ref == ref
        assert task.status == "queued" and task.queued_at
        assert task.cwom_issue_id == result["cwom"]["issue_id"]
        assert db.query(CWOMRepoModel).one().default_branch == "main"
        assert db.query(CWOMContextPacketModel).one().meta["task_ref"] == ref


def test_blank_ref_does_not_replace_an_existing_repo_default(sessions, enqueue):
    assert enqueue(idempotency_key="first")["success"]
    with sessions() as db:
        db.query(CWOMRepoModel).one().default_branch = "stable"
        db.commit()
    result = enqueue(target={"repo": "testorg/sample", "ref": "   "})
    assert result["success"], result
    with sessions() as db:
        assert db.query(CWOMRepoModel).one().default_branch == "stable"
        assert db.get(TaskModel, result["task_id"]).target_ref == "main"
        packet = db.get(CWOMContextPacketModel, result["cwom"]["context_packet_id"])
        assert packet.meta["task_ref"] == "main"


def test_overlong_ref_rejected_before_writes(sessions, enqueue):
    assert not enqueue(target={"repo": "testorg/sample", "ref": "ø" * 257})["success"]
    assert not any(_counts(sessions).values())


def _assert_conflict(duplicate, task_id):
    assert not duplicate["success"]
    if "http_status" in duplicate:
        assert duplicate["http_status"] == 409
        assert duplicate["task_id"] == task_id
    else:
        assert duplicate["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert task_id in duplicate["error"]["suggestion"]


@pytest.mark.parametrize("stage", ["Task", "ConstraintSnapshot", "ContextPacket"])
def test_failed_write_leaves_no_orphans_and_retry_works(
    sessions, enqueue, monkeypatch, stage
):
    # Preserve a previous successful request. Retrying a lost success reply
    # with its original key must still report a conflict, not queue twice.
    assert enqueue(idempotency_key="previous")["success"]
    before = _counts(sessions)
    calls = []
    method = "log_create" if stage == "Task" else "log_link"
    original = getattr(AuditService, method)

    def fail(self, **kwargs):
        if kwargs.get("linked_kind", kwargs["entity_kind"]) == stage:
            calls.append(stage)
            raise RuntimeError("injected audit failure")
        return original(self, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AuditService, method, fail)
        result = enqueue(target={"repo": "testorg/second"})
    assert calls == [stage]
    assert not result["success"], result
    assert _counts(sessions) == before
    retry = enqueue(target={"repo": "testorg/second"})
    assert retry["success"], retry
    after = _counts(sessions)
    assert after["tasks"] == 2
    duplicate = enqueue(target={"repo": "testorg/second"})
    _assert_conflict(duplicate, retry["task_id"])
    assert _counts(sessions) == after


def test_failure_at_commit_rolls_back_even_the_final_link(
    sessions, enqueue, monkeypatch
):
    observed = []
    logs = []
    monkeypatch.setattr(api.logger, "info", lambda name, **kw: logs.append(name))

    def fail(db):
        with sessions() as other:
            linked = db.query(TaskModel).one().cwom_issue_id is not None
            observed.append((linked, other.query(TaskModel).count()))
        raise RuntimeError("injected before commit")

    event.listen(sessions, "before_commit", fail)
    try:
        assert not enqueue()["success"]
    finally:
        event.remove(sessions, "before_commit", fail)
    assert observed == [(True, 0)]
    assert "task_enqueue_complete" not in logs
    assert not any(_counts(sessions).values())
    assert enqueue()["success"]


def test_rest_announces_only_committed_work(sessions, client, monkeypatch):
    seen = []

    def observe(name, **fields):
        if name == "task_enqueue_complete":
            with sessions() as other:
                task = other.get(TaskModel, fields["task_id"])
                seen.append(task and task.cwom_issue_id)
            raise OSError("telemetry unavailable after commit")

    monkeypatch.setattr(api.logger, "info", observe)
    payload = {**TASK, "requested_by": {"id": "ignored", "kind": "agent"}}
    response = client.post("/tasks/enqueue", json=payload)
    assert response.status_code == 201
    assert seen == [response.json()["cwom"]["issue_id"]]


@pytest.mark.parametrize("cwom", [False, True])
def test_mcp_result_construction_is_inside_transaction(sessions, monkeypatch, cwom):
    def fail(**_):
        raise ValueError("injected result failure")

    with monkeypatch.context() as patch:
        patch.setattr(mcp, "_success", fail)
        result = _mcp(create_cwom=cwom)
    assert result["error"]["code"] == "ENQUEUE_TASK_ERROR"
    assert not any(_counts(sessions).values())
    assert _mcp(create_cwom=cwom)["success"]


def test_mcp_retry_preserves_literal_null_idempotency_key(sessions):
    first = _mcp(idempotency_key="null", create_cwom=False)
    duplicate = _mcp(idempotency_key="null", create_cwom=False)
    assert first["success"]
    assert duplicate["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert first["task_id"] in duplicate["error"]["suggestion"]
    with sessions() as db:
        assert db.query(TaskModel).one().idempotency_key == "null"
    assert _mcp(idempotency_key=None)["success"]
    assert _mcp(idempotency_key=None)["success"]


@contextmanager
def _configured_sqlite(url, monkeypatch):
    # Exercise DCT's configured pools, independently of our test fixtures.
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(base, "_engine", None)
    engine = base.get_engine()
    base.Base.metadata.create_all(engine)
    sessions = base.get_session_local()
    monkeypatch.setattr(mcp, "_get_db", sessions)
    try:
        yield sessions
    finally:
        engine.dispose()


def test_another_request_cannot_see_or_commit_an_inflight_task(tmp_path, monkeypatch):
    seen = []

    def fail(self, **kwargs):
        with sessions() as other:
            seen.append(other.query(TaskModel).count())
            other.commit()
        raise RuntimeError("injected creation failure")

    monkeypatch.setattr(AuditService, "log_create", fail)
    with _configured_sqlite(f"sqlite:///{tmp_path}/queue.db", monkeypatch) as sessions:
        assert _mcp()["error"]["code"] == "ENQUEUE_TASK_ERROR"
        assert seen == [0]
        assert not any(_counts(sessions).values())


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:"])
def test_shared_memory_refuses_overlapping_checkout_and_allows_retry(url, monkeypatch):
    other = dict(idempotency_key="other", create_cwom=False)
    responses = []

    def overlap(*args):
        # A second enqueue must not commit the first one's pending writes.
        responses.append(pool.submit(_mcp, **other).result(timeout=2))
        raise RuntimeError("injected CWOM failure")

    with _configured_sqlite(url, monkeypatch) as sessions:
        with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
            patch.setattr(task_adapter, "task_to_cwom", overlap)
            assert _mcp()["error"]["code"] == "ENQUEUE_TASK_ERROR"
        assert len(responses) == 1 and not responses[0]["success"]
        assert not any(_counts(sessions).values())
        assert _mcp()["success"]
        assert _mcp(**other)["success"]
        assert _counts(sessions)["tasks"] == 2


def test_memory_enqueue_after_startup_and_events(monkeypatch):
    # Bind every entry point to the same configured in-memory database.
    with _configured_sqlite("sqlite:///:memory:", monkeypatch) as sessions:
        monkeypatch.delitem(app.dependency_overrides, base.get_db)
        monkeypatch.setattr(enhanced_orchestrator, "SessionLocal", sessions)

        async def fail_load(self):
            raise RuntimeError("injected startup failure")

        with monkeypatch.context() as patch:
            patch.setattr(api.EnhancedOrchestrator, "_load_from_database", fail_load)
            with pytest.raises(RuntimeError, match="injected startup failure"):
                with TestClient(app):
                    pytest.fail("unexpected successful startup")

        with TestClient(app, headers=auth_as(TEST_IDENTITY)) as client:

            def check_queue(key):
                assert client.get("/healthz").json()["db"]
                payload = dict(
                    TASK,
                    idempotency_key=f"rest-{key}",
                    requested_by={"id": "ignored", "kind": "agent"},
                )
                assert client.post("/tasks/enqueue", json=payload).status_code == 201
                assert _mcp(idempotency_key=f"mcp-{key}")["success"]

            check_queue("startup")
            url = "/events?event_type=system.startup&source=test"
            assert client.post(url, json={"data": {}}).status_code == 200
            check_queue("event")

            def fail(db):
                db.connection()
                raise RuntimeError("injected event failure")

            event.listen(sessions, "before_commit", fail)
            try:
                response = client.post(url, json={"data": {}})
                assert response.status_code == 500
                assert "injected event failure" in response.text
            finally:
                event.remove(sessions, "before_commit", fail)
            check_queue("failed-event")


@pytest.mark.parametrize("first_fails", [False, True])
def test_simultaneous_retry_resolves_after_commit_or_rollback(
    sessions, enqueue, monkeypatch, first_fails
):
    # The winner has inserted a task but has not yet committed its CWOM
    # links. A duplicate cannot see that row in a pre-insert lookup.
    creating_cwom = Event()
    competing_insert = Event()
    engine = sessions.kw["bind"]
    original = task_adapter.task_to_cwom

    def pause(*args):
        if not creating_cwom.is_set():
            creating_cwom.set()
            assert competing_insert.wait(5)
            if first_fails:
                raise RuntimeError("injected CWOM failure")
        return original(*args)

    def observe(conn, cursor, statement, params, context, many):
        if creating_cwom.is_set() and statement.startswith("INSERT INTO tasks"):
            competing_insert.set()

    monkeypatch.setattr(task_adapter, "task_to_cwom", pause)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(_mcp)
            assert creating_cwom.wait(5)
            retry = enqueue()
            competing_insert.set()  # also release if the retry returned early
            original_result = first.result(timeout=5)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    if first_fails:
        assert original_result["error"]["code"] == "ENQUEUE_TASK_ERROR"
        winner = retry
    else:
        winner = original_result
        _assert_conflict(retry, winner["task_id"])
    assert winner["success"], winner
    with sessions() as db:
        assert db.query(TaskModel).one().cwom_issue_id == winner["cwom"]["issue_id"]


def test_competing_first_tasks_share_one_repo(sessions, enqueue, monkeypatch):
    first = enqueue(idempotency_key="first")
    assert first["success"]
    # Simulate a stale lookup. A different enqueue committed the same slug
    # between this request's SELECT and its INSERT.
    monkeypatch.setattr(task_adapter.RepoService, "get_by_slug", lambda *args: None)
    second = enqueue()
    assert second["success"], second
    assert first["cwom"]["repo_id"] == second["cwom"]["repo_id"]
    with sessions() as db:
        assert db.query(TaskModel).count() == 2
        assert db.query(CWOMRepoModel).count() == 1
        assert db.query(AuditLogModel).filter_by(entity_kind="Repo").count() == 1
