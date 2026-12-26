"""Real loopback API startup, stop and recovery against a private SQLite ledger."""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx
import pytest


@contextmanager
def running_pilot(state, *, gated=False):
    key = secrets.token_urlsafe()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pilot.runtime",
            "--state",
            str(state),
            "--port",
            str(port),
            *([] if gated else ["--intake-test-only"]),
        ],
        env={
            **os.environ,
            "DCT_AGENT_KEYS": json.dumps({"Tester@pytest": key}),
            "DCT_ALLOWED_REPO_PREFIXES": "treksavvysky/",
            # Neither the old shared key nor a parent database should be inherited.
            "DCT_API_KEY": "untrusted-parent-shared-key",
            "DATABASE_URL": "sqlite:///:memory:",
        },
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5
        ) as client:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                assert proc.poll() is None, "pilot exited before ready"
                try:
                    if client.get("/health").status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("pilot did not become healthy")
            client.headers["Authorization"] = f"Bearer {key}"
            yield client
    finally:
        proc.terminate()
        try:
            assert proc.wait(timeout=10) in (0, -signal.SIGTERM)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise


def test_denial_and_persistent_intake(tmp_path):
    task = {
        "idempotency_key": "pilot-recovery",
        "requested_by": {"kind": "agent", "id": "not-trusted"},
        "objective": "Review the job interruption rules",
        "operation": "analysis",
        "target": {"repo": "treksavvysky/infrastructure", "ref": "a" * 40},
        "constraints": {"time_budget_seconds": 60},
        "fluxion_issue": "DEVOPS-CON-15",
    }
    with running_pilot(tmp_path) as client:
        for token in ["unknown-identity-key", "untrusted-parent-shared-key"]:
            headers = {"Authorization": f"Bearer {token}"}
            assert client.get("/tasks", headers=headers).status_code == 401
            assert (
                client.post("/tasks/enqueue", json=task, headers=headers).status_code
                == 401
            )
        assert client.get("/tasks").json() == []
        first = client.post("/tasks/enqueue", json=task)
        assert first.status_code == 201, first.text
        receipt = first.json()
        stopped_url = client.base_url
    with httpx.Client(base_url=stopped_url, trust_env=False) as probe:
        with pytest.raises(httpx.ConnectError):
            probe.get("/health")
    with running_pilot(tmp_path) as client:
        replay = client.post("/tasks/enqueue", json=task)
        assert replay.status_code == 409
        for field in ("task_id", "trace_id"):
            assert replay.json()[field] == receipt[field]
        rows = client.get("/tasks").json()
        assert len(rows) == 1
        assert rows[0]["status"] == "queued"


def test_no_competing_owner(tmp_path):
    with running_pilot(tmp_path) as client:
        second = subprocess.run(
            [
                sys.executable,
                "-m",
                "pilot.runtime",
                "--state",
                str(tmp_path),
                "--port",
                "0",
            ],
            capture_output=True,
            timeout=15,
        )
        assert second.returncode == 2
        assert b"another pilot owns this ledger" in second.stderr
        assert client.get("/tasks").json() == []
