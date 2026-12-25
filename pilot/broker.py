"""Lets an agent in the container call its model, and nothing else (DEVOPS-CON-12).

The container has no network. It reaches this broker through a unix socket, and
the broker talks to one host. The model token is added here, so it never
enters the container.

A model call can itself reach the outside world, through server-side tools,
remote MCP servers or content fetched by URL. Those are refused, or an agent
misled by what it reads could use them to send data out.
"""
from __future__ import annotations

import http.client
import json
import os
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, List, Optional

UPSTREAM = "api.anthropic.com"
PATHS = ("/v1/messages", "/v1/messages/count_tokens")
MAX_BODY = 32 * 1024 * 1024
FORWARDED = ("accept", "accept-encoding", "content-type", "user-agent", "x-app")
SERVER_TOOLS = ("web_search", "web_fetch", "code_execution", "mcp", "advisor")


def reaches_out(node: Any) -> Optional[str]:
    """Why this request could reach beyond the model, or None."""
    if isinstance(node, list):
        return next((why for item in node if (why := reaches_out(item))), None)
    if not isinstance(node, dict):
        return None
    for key in ("mcp_servers", "container"):
        if node.get(key):
            return key
    kind = node.get("type")
    if isinstance(kind, str):
        if kind.startswith(SERVER_TOOLS):
            return kind
        if kind in ("url", "file") and ("url" in node or "file_id" in node):
            return f"{kind} source"
    for key, value in node.items():
        # Free-form data: a client tool's arguments and its schema
        if (kind == "tool_use" and key == "input") or key == "input_schema":
            continue
        if why := reaches_out(value):
            return why
    return None


class Broker:
    """Serves one container. Use as a context manager."""

    def __init__(
        self,
        socket_path: Path,
        token: str,
        max_calls: int = 100,
        connect: Callable[[], http.client.HTTPConnection] = lambda: (
            http.client.HTTPSConnection(UPSTREAM, timeout=600)
        ),
    ) -> None:
        self.calls = 0
        self.refused: List[str] = []
        self._max_calls, self._lock = max_calls, threading.Lock()
        broker = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                broker._handle(self, token, connect)

            def _refuse(self) -> None:
                broker._drain(self)
                broker._deny(self, 403, f"{self.command} {self.path[:100]}")

            do_GET = do_HEAD = do_PUT = do_DELETE = do_CONNECT = _refuse

            def address_string(self) -> str:
                return "container"  # a unix socket has no client address

            def log_message(self, *args: Any) -> None:
                pass

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self._server = Server(str(socket_path), Handler)
        os.chmod(socket_path, 0o600)

    def __enter__(self) -> "Broker":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    @staticmethod
    def _drain(handler: BaseHTTPRequestHandler) -> None:
        """Read and drop the body, or a client still sending it gets a broken
        pipe instead of the refusal."""
        length = handler.headers.get("content-length", "")
        left = int(length) if length.isdigit() else 0
        while 0 < left <= MAX_BODY and (chunk := handler.rfile.read(min(left, 65536))):
            left -= len(chunk)

    def _deny(self, handler: BaseHTTPRequestHandler, status: int, why: str) -> None:
        self.refused.append(why)
        body = json.dumps(
            {"type": "error", "error": {"type": "broker", "message": f"refused: {why}"}}
        ).encode()
        handler.send_response(status)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def _handle(
        self, handler: BaseHTTPRequestHandler, token: str, connect: Any
    ) -> None:
        if handler.path.partition("?")[0] not in PATHS:
            self._drain(handler)
            return self._deny(handler, 403, f"POST {handler.path[:100]}")
        length = handler.headers.get("content-length", "")
        if not length.isdigit() or int(length) > MAX_BODY:
            return self._deny(handler, 413, "body missing or too large")
        try:
            request = json.loads(handler.rfile.read(int(length)))
        except ValueError:
            return self._deny(handler, 400, "body is not JSON")
        if why := reaches_out(request):
            return self._deny(handler, 403, why)
        with self._lock:
            if self.calls >= self._max_calls:
                return self._deny(handler, 403, f"limit of {self._max_calls} calls")
            self.calls += 1

        headers = {
            name: value
            for name, value in handler.headers.items()
            if name.lower() in FORWARDED or name.lower().startswith("anthropic-")
        }
        headers["Authorization"] = f"Bearer {token}"
        # Re-serialised, so what was checked is exactly what is sent
        body = json.dumps(request).encode()
        upstream = connect()
        try:
            upstream.request("POST", handler.path, body, headers)
            reply = upstream.getresponse()
            handler.send_response(reply.status)
            for name, value in reply.getheaders():
                if name.lower() not in ("connection", "transfer-encoding"):
                    handler.send_header(name, value)
            handler.send_header("connection", "close")
            handler.end_headers()
            while chunk := reply.read1(65536):
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except BrokenPipeError:
            pass  # the container hung up
        finally:
            upstream.close()
