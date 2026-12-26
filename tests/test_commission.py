"""Exercise the dedicated bridge and fixed-route constraints without live access."""

import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from pilot import authority, commission, dispatch
from pilot.objective import plan
from tests.test_authority import provision
from tests.test_dispatch import FakeAtlas
from tests.test_objective import scenario
from tests.test_runtime import running_pilot


def test_request_proposal_and_lost_response(tmp_path):
    obj, grant, history = scenario()
    obj = obj.model_copy(update={"seconds": 1800, "revision": 2})
    grant = grant.model_copy(update={"fingerprint": obj.fingerprint()})
    provision(tmp_path, obj, grant, history)
    task = plan(obj, grant, history)["task"]
    with running_pilot(tmp_path) as client:
        assert client.post("/tasks/enqueue", json=task).status_code == 201
    atlas = FakeAtlas()
    transport = atlas.transport(900)
    grant_entry = commission.proposal(tmp_path, task, transport)
    assert not atlas.calls
    atlas.lose_ack = True
    with pytest.raises(TimeoutError):
        dispatch.dispatch(tmp_path, task, transport)
    sent = atlas.calls[0][1]
    request_id = json.loads(sent)["request_id"]
    assert grant_entry[request_id]["sha256"] == sha256(sent).hexdigest()
    assert grant_entry[request_id]["expires"].endswith("Z")
    atlas.reply["commissioned_by"] = "ChatGPT@gateway"
    with pytest.raises(ValueError, match="conflicting"):
        dispatch.poll(tmp_path, task["idempotency_key"], transport)
    atlas.reply["commissioned_by"] = "DCT@codejourney"
    assert dispatch.dispatch(tmp_path, task, transport)["state"] == "running"
    assert [call[0][1] for call in atlas.calls] == ["submit", "status", "status"]
    (tmp_path / "paused").touch()
    with pytest.raises(RuntimeError, match="paused"):
        commission.proposal(tmp_path, task, transport)


def test_ssh_uses_only_service_identity(monkeypatch):
    calls = []

    def capture(command, **options):
        calls.append((command, options))
        return SimpleNamespace(returncode=2, stdout=b'{"ok":false}')

    monkeypatch.setattr(commission.subprocess, "run", capture)
    with pytest.raises(ValueError):
        commission._ssh(["codex-job", "status", "--request-id", "invalid"], b"")
    with pytest.raises(ValueError):
        dispatch.Atlas(commission._ssh, "chatgpt@atlas-xxl", 900)("submit", {})
    assert not calls
    assert commission._ssh(["codex-job", "submit"], b"{}") == {"ok": False}
    command, options = calls[0]
    assert command[-3:] == ["dct-review@atlas-xxl", "codex-job", "submit"]
    assert "IdentityAgent=none" in command
    assert "StrictHostKeyChecking=yes" in command
    assert "IdentitiesOnly=yes" in command
    assert options["input"] == b"{}"
    assert "SSH_AUTH_SOCK" not in options["env"]


def test_state_cannot_grant_service_access(tmp_path, monkeypatch):
    provision(tmp_path, *scenario())
    monkeypatch.setattr(authority, "SERVICE_STATE", tmp_path.resolve())
    monkeypatch.setattr(authority, "SERVICE_CONFIG", tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        authority.current(tmp_path)
