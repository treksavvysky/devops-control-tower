"""
Authentication and caller identity (DEVOPS-CON-5).

Every HTTP request (REST and MCP) needs ``Authorization: Bearer <key>``, except
the few paths in ``PUBLIC_PATHS``. With no key configured, everything else is
refused.

``DCT_AGENT_KEYS`` maps identities to keys, as Fluxion does::

    DCT_AGENT_KEYS={"Claude@codejourney": "<key>", "human/george": "<key>"}

The key decides who the caller is. Writes and reviews record that identity,
whatever the request body says. An identity starting with ``human/`` is
recorded as a human, any other as an agent.

``DCT_API_KEY`` is the older shared key. It identifies nobody, so it can only
read.

Keys are never accepted in query strings, which end up in logs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse

from .config import get_settings

logger = logging.getLogger(__name__)

# No task data here: liveness, version and API schemas (ChatGPT imports its
# schema without credentials). Any other path, including future ones, needs a key.
PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/healthz",
        "/version",
        "/openapi.json",
        "/openapi-gpt.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)

MIN_KEY_LENGTH = 16
MAX_IDENTITY_LENGTH = 128  # the actor columns' width
HUMAN_PREFIX = "human/"


@dataclass(frozen=True)
class Caller:
    """An authenticated caller. ``identity`` is None for the shared key."""

    identity: Optional[str]

    @property
    def kind(self) -> str:
        human = (self.identity or "").startswith(HUMAN_PREFIX)
        return "human" if human else "agent"


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def _load_agent_keys(raw: str) -> Dict[bytes, str]:
    """Key digest -> identity. Anything malformed or ambiguous is left out."""
    if not raw.strip():
        return {}
    try:
        entries = json.loads(raw, object_pairs_hook=list)
    except ValueError:
        entries = None
    if not isinstance(entries, list) or not all(
        isinstance(e, tuple) and len(e) == 2 for e in entries
    ):
        logger.error("DCT_AGENT_KEYS is not a JSON object; no agent key works.")
        return {}

    keys: Dict[bytes, str] = {}
    shared = set()
    for identity, key in entries:
        identity = identity.strip()
        if not identity or len(identity) > MAX_IDENTITY_LENGTH:
            logger.error("DCT_AGENT_KEYS: ignored an entry with an invalid identity.")
            continue
        if not isinstance(key, str) or len(key) < MIN_KEY_LENGTH:
            logger.error(
                "DCT_AGENT_KEYS: ignored %s: its key is shorter than %d characters.",
                identity,
                MIN_KEY_LENGTH,
            )
            continue
        digest = _digest(key)
        if keys.get(digest, identity) != identity:
            shared.add(digest)
        keys[digest] = identity
    for digest in shared:
        # We can't tell which of them is calling
        logger.error("DCT_AGENT_KEYS: ignored a key used by several identities.")
        del keys[digest]
    return keys


def authenticate(authorization: Optional[str]) -> Optional[Caller]:
    """The caller behind an ``Authorization`` header, or None.

    Keys are looked up by SHA-256 digest, so timing reveals nothing useful
    about a configured key.
    """
    scheme, _, key = (authorization or "").partition(" ")
    key = key.strip()
    if scheme.lower() != "bearer" or not key:
        return None

    settings = get_settings()
    digest = _digest(key)
    identity = _load_agent_keys(settings.dct_agent_keys).get(digest)
    if identity:
        return Caller(identity)
    if settings.dct_api_key and digest == _digest(settings.dct_api_key):
        return Caller(None)
    return None


def warn_if_no_keys() -> None:
    settings = get_settings()
    if not _load_agent_keys(settings.dct_agent_keys) and not settings.dct_api_key:
        logger.warning("No API keys configured: all authenticated routes refuse.")


# The caller of the current HTTP request. MCP tools have no request object;
# they read this. None outside HTTP (stdio), where DCT_ACTOR_ID applies.
_current_caller: ContextVar[Optional[Caller]] = ContextVar(
    "dct_current_caller", default=None
)


def http_caller() -> Optional[Caller]:
    return _current_caller.get()


def require_actor(request: Request) -> Caller:
    """Route dependency for writes: a caller with an identity."""
    caller: Optional[Caller] = request.scope.get("dct_caller")
    if caller is None:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    if caller.identity is None:
        raise HTTPException(
            status_code=403,
            detail="The shared key can only read. Writing needs an agent key.",
        )
    return caller


_SESSION_ID = re.compile(rb"session_id=([0-9a-f]{32})")


class AuthMiddleware:
    """Authenticates every HTTP request, and ties MCP sessions to their owner.

    MCP over SSE uses two requests: a long GET that opens the session and runs
    its tools, and POSTs that deliver messages to it. The tools act as whoever
    opened the session, so only that caller may post to it.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self._session_owner: Dict[str, Caller] = {}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            # DCT has no websocket routes; none may appear unauthenticated
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        request = StarletteRequest(scope)
        caller = authenticate(request.headers.get("authorization"))
        if caller is None:
            response = JSONResponse(
                {"detail": "Invalid or missing API key"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        session_id = request.query_params.get("session_id")
        if scope["path"].startswith("/mcp") and session_id:
            session_id = session_id.replace("-", "").lower()
            if self._session_owner.get(session_id) != caller:
                response = JSONResponse(
                    {"detail": "No such MCP session for this caller"}, status_code=404
                )
                await response(scope, receive, send)
                return

        scope["dct_caller"] = caller
        token = _current_caller.set(caller)
        opened = []

        async def watch_for_session(message: Any) -> None:
            # The first SSE event tells the client its session id
            if message["type"] == "http.response.body" and not opened:
                match = _SESSION_ID.search(message.get("body", b""))
                if match:
                    opened.append(match.group(1).decode())
                    self._session_owner[opened[0]] = caller
            await send(message)

        opens_session = scope["path"].rstrip("/") == "/mcp/sse"
        try:
            await self.app(scope, receive, watch_for_session if opens_session else send)
        finally:
            _current_caller.reset(token)
            for sid in opened:
                self._session_owner.pop(sid, None)
