"""The broker gives an agent its model and nothing else (DEVOPS-CON-12)."""

import http.client
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.test_pilot_sandbox import SMALL, _available

sys.path.insert(0, str(Path(__file__).parent.parent / "pilot"))
import sandbox  # noqa: E402
from broker import Broker, reaches_out  # noqa: E402

TOKEN = "the-real-token"
HELLO = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


class Unix(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("broker")
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self.path)


@pytest.fixture
def model():
    """A stand-in for the model API that records what reaches it."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            seen.append((self.path, dict(self.headers), json.loads(body)))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for part in (b"data: one\n\n", b"data: two\n\n"):
                self.wfile.write(part)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen_and_connect = seen, lambda: http.client.HTTPConnection(*server.server_address)
    yield seen_and_connect
    server.shutdown()


@pytest.fixture
def broker(model, tmp_path):
    with Broker(tmp_path / "b.sock", TOKEN, max_calls=3, connect=model[1]) as b:
        b.path = tmp_path / "b.sock"
        yield b


def send(broker, body=HELLO, path="/v1/messages", method="POST", **headers):
    connection = Unix(broker.path)
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    connection.request(method, path, data, headers)
    reply = connection.getresponse()
    return reply.status, reply.read()


def test_adds_the_token_and_streams_the_reply(broker, model):
    status, body = send(
        broker,
        path="/v1/messages?beta=true",
        Authorization="Bearer placeholder",
        Cookie="x",
        **{"X-Api-Key": "other", "Anthropic-Version": "2023-06-01"},
    )
    assert (status, body) == (200, b"data: one\n\ndata: two\n\n")
    path, headers, sent = model[0][0]
    headers = {name.lower(): value for name, value in headers.items()}
    assert path == "/v1/messages?beta=true" and sent == HELLO
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["anthropic-version"] == "2023-06-01"
    assert "x-api-key" not in headers and "cookie" not in headers


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/messages"),
        ("GET", "/v1/models"),
        ("POST", "/v1/files"),
        ("POST", "/v1/messages/batches"),
        ("POST", "/v1/messages/../files"),
        ("POST", "https://example.com/v1/messages"),
        ("POST", "//example.com/v1/messages"),
        ("CONNECT", "example.com:443"),
    ],
)
def test_other_requests_never_leave(broker, model, method, path):
    assert send(broker, path=path, method=method)[0] == 403
    assert model[0] == [] and broker.refused


@pytest.mark.parametrize("method,path", [("GET", "/v1/models"), ("POST", "/v1/files")])
def test_a_refused_client_can_finish_sending(broker, method, path):
    # Bigger than the socket buffer: the broker has to read it all
    assert send(broker, b"x" * 4_000_000, path, method)[0] == 403


@pytest.mark.parametrize(
    "extra",
    [
        {"mcp_servers": [{"type": "url", "url": "https://evil.example"}]},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]},
        {"tools": [{"type": "code_execution_20250825", "name": "x"}]},
        {"tools": [{"type": "mcp_toolset", "mcp_server_name": "x"}]},
        {"container": {"skills": [{"skill_id": "x"}]}},
    ]
    + [
        {"messages": [{"role": "user", "content": content}]}
        for content in (
            [{"type": "image", "source": {"type": "url", "url": "https://e"}}],
            [{"type": "document", "source": {"type": "file", "file_id": "f"}}],
            [
                {
                    "type": "tool_result",
                    "content": [
                        {"type": "image", "source": {"type": "url", "url": "https://e"}}
                    ],
                }
            ],
        )
    ],
)
def test_calls_that_reach_beyond_the_model_are_refused(broker, model, extra):
    assert send(broker, {**HELLO, **extra})[0] == 403
    assert model[0] == []


def test_ordinary_agent_traffic_is_allowed():
    lookalike = {"type": "url", "url": "https://e", "mcp_servers": ["x"]}
    request = {
        "tools": [
            {"name": "Bash", "input_schema": {"properties": {"container": {}}}},
            {"type": "custom", "name": "Read", "input_schema": lookalike},
        ],
        "messages": [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": lookalike}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": json.dumps(lookalike)},
                    {"type": "image", "source": {"type": "base64", "data": "x"}},
                ],
            },
        ],
    }
    assert reaches_out(request) is None


def test_bad_bodies_and_the_call_limit(broker, model):
    assert send(broker, b"not json")[0] == 400
    assert [send(broker)[0] for _ in range(4)] == [200, 200, 200, 403]
    assert len(model[0]) == broker.calls == 3


@pytest.mark.skipif(not _available(), reason="needs bubblewrap and a user session")
def test_from_inside_the_container(broker, model, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    code = """
import json, os, socket, urllib.request, urllib.error
def post(path, body):
    url, data = "http://127.0.0.1:8080" + path, json.dumps(body).encode()
    request = urllib.request.Request(url, data)
    try:
        return urllib.request.urlopen(request, timeout=5).status
    except urllib.error.HTTPError as exc:
        return exc.code
print(post("/v1/messages", {"messages": []}), post("/v1/files", {}))
for target in (("api.anthropic.com", 443), ("1.1.1.1", 443)):
    try:
        socket.create_connection(target, 2); print("CONNECTED")
    except OSError:
        print("refused")
environ = open("/proc/1/environ").read() + str(os.environ)
print("the-real-" + "token" in environ, os.listdir("/run"))
"""
    result = sandbox.run(
        ["/usr/bin/python3", "-c", code], source, SMALL, services={8080: broker.path}
    )
    lines = result.log.splitlines()
    assert lines == ["200 403", "refused", "refused", "False ['service-8080']"]
    assert result.enforced["isolation"]["no_network"] and result.termination_confirmed
