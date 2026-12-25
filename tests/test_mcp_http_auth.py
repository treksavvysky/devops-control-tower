"""MCP over HTTP: a real server and real MCP clients (DEVOPS-CON-5)."""

import asyncio
import json
import threading
import time
import uuid

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client

from devops_control_tower import config
from devops_control_tower import mcp as dct_mcp
from devops_control_tower.api import app
from tests.conftest import TestSessionLocal, auth_as

SHARED_KEY = "test-shared-key-0001"


@pytest.fixture
def base_url(setup_test_database, monkeypatch):
    monkeypatch.setattr(dct_mcp, "_session_factory", TestSessionLocal)
    # The server's own identity: no HTTP caller may ever act as it
    monkeypatch.setattr(config.settings, "dct_actor_id", "Server@host")
    monkeypatch.setattr(config.settings, "dct_api_key", SHARED_KEY)
    server = uvicorn.Server(
        uvicorn.Config(app, port=0, lifespan="off", log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = server.force_exit = True
    thread.join(10)


async def call(session, tool, **arguments):
    result = await session.call_tool(tool, arguments)
    return json.loads(result.content[0].text)


async def enqueue(session):
    return await call(
        session,
        "dct_enqueue_task",
        objective="Check who asked",
        operation="analysis",
        target_repo="testorg/repo",
        idempotency_key=str(uuid.uuid4()),
        metadata={"note": "kept"},
    )


async def requester(session):
    created = await enqueue(session)
    assert created["success"], created
    task = await call(session, "dct_get_task", task_id=created["task_id"])
    assert task["task"]["metadata"]["note"] == "kept"
    return task["task"]["requested_by"]


def test_tools_act_as_the_key_holder_even_side_by_side(base_url):
    async def scenario():
        async def as_caller(identity, both_open):
            async with sse_client(f"{base_url}/mcp/sse", auth_as(identity)) as io:
                async with ClientSession(*io) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    assert len(tools) == 12
                    assert all(t.name.startswith("dct_") for t in tools)
                    both_open.append(identity)
                    while len(both_open) < 2:
                        await asyncio.sleep(0.01)
                    return [await requester(session) for _ in range(3)]

        opened = []
        return await asyncio.gather(
            as_caller("Tester@pytest", opened), as_caller("human/george", opened)
        )

    tester, george = asyncio.run(asyncio.wait_for(scenario(), 30))
    assert {(r["kind"], r["id"]) for r in tester} == {("agent", "Tester@pytest")}
    assert {(r["kind"], r["id"]) for r in george} == {("human", "human/george")}


def test_shared_key_reads_but_cannot_write(base_url):
    async def scenario():
        headers = {"Authorization": f"Bearer {SHARED_KEY}"}
        async with sse_client(f"{base_url}/mcp/sse", headers) as io:
            async with ClientSession(*io) as session:
                await session.initialize()
                return (
                    await call(session, "dct_list_tasks"),
                    await enqueue(session),
                    await call(session, "dct_claim_task", task_id="x"),
                    await call(
                        session,
                        "dct_submit_review",
                        evidence_pack_id="x",
                        decision="approved",
                        reason="x",
                    ),
                )

    read, *writes = asyncio.run(asyncio.wait_for(scenario(), 30))
    assert read["success"] is True
    for result in writes:
        assert result["error"]["code"] == "ACTOR_NOT_CONFIGURED"


def test_only_the_owner_can_post_to_a_session(base_url):
    message = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    async def scenario():
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as http:
            owner = auth_as("Tester@pytest")
            async with http.stream("GET", "/mcp/sse", headers=owner) as stream:
                lines = stream.aiter_lines()  # kept: dropping it closes the stream
                async for line in lines:
                    if line.startswith("data:"):
                        path = line[5:].strip()
                        break
                assert "session_id=" in path

                async def post(headers, url=path):
                    return (
                        await http.post(url, json=message, headers=headers)
                    ).status_code

                results = {
                    "nobody": await post({}),
                    "other": await post(auth_as("Reviewer@pytest")),
                    "shared": await post({"Authorization": f"Bearer {SHARED_KEY}"}),
                    "unknown session": await post(
                        owner, f"/mcp/messages/?session_id={uuid.uuid4().hex}"
                    ),
                    "owner": await post(owner),
                }
            return results

    assert asyncio.run(asyncio.wait_for(scenario(), 30)) == {
        "nobody": 401,
        "other": 404,
        "shared": 404,
        "unknown session": 404,
        "owner": 202,
    }


def test_stdio_server_refuses_to_start_without_an_identity(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DCT_ACTOR_ID", raising=False)
    monkeypatch.delenv("JCT_ACTOR_ID", raising=False)
    monkeypatch.setattr(config, "settings", config.settings)  # restore afterwards
    monkeypatch.setattr(dct_mcp.server, "run", lambda **_: pytest.fail("started"))
    with pytest.raises(SystemExit, match="DCT_ACTOR_ID"):
        dct_mcp.main()


@pytest.mark.parametrize("text", ['{"a": 1}', "[1, 2]", "plain", '"quoted"', None])
def test_text_that_looks_like_json_reaches_the_tool_unchanged(base_url, text):
    """FastMCP parses JSON sent to Optional[str] parameters, then refuses it."""

    async def scenario():
        headers = auth_as("Tester@pytest")
        async with sse_client(f"{base_url}/mcp/sse", headers) as io:
            async with ClientSession(*io) as session:
                await session.initialize()
                held = {"task_id": str(uuid.uuid4()), "claim_generation": 1}
                return (
                    await call(
                        session,
                        "dct_report_artifact",
                        title="t",
                        artifact_type="doc",
                        content=text,
                        **held,
                    ),
                    await call(
                        session,
                        "dct_complete_task",
                        success=True,
                        summary="s",
                        outputs=text,
                        error_message=text,
                        **held,
                    ),
                )

    for result in asyncio.run(asyncio.wait_for(scenario(), 30)):
        # It got past parameter validation
        assert result["error"]["code"] == "TASK_NOT_FOUND"
