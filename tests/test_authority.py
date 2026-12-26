"""Ephemeral test signers. No private key is written to pilot state."""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pilot.authority import Snapshot, Trust, authenticated, current
from pilot.objective import plan
from tests.test_objective import scenario


def receipt(directory, task, job_id="test-review"):
    body = json.dumps(
        {
            "task_key": task["idempotency_key"],
            "revision": task["target"]["ref"],
            "outcome": "verified",
            "job_id": job_id,
            "findings": "Interrupted jobs cannot count as success.",
        }
    ).encode()
    digest = sha256(body).hexdigest()
    evidence = directory / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / f"{digest}.json").write_bytes(body)
    return digest


def provision(directory, obj, grant, history, *, issued=None, sequence=None):
    directory.mkdir(parents=True, exist_ok=True)
    operator, verifier = (Ed25519PrivateKey.generate() for _ in range(2))
    trust = Trust(
        operator=operator.public_key().public_bytes_raw().hex(),
        verifier=verifier.public_key().public_bytes_raw().hex(),
        planner="Tester@pytest",
    )
    (directory / "trust.json").write_text(trust.model_dump_json())
    path = directory / "snapshot.json"
    if sequence is None:
        sequence = 1
        if path.exists():
            sequence += json.loads(path.read_bytes())["sequence"]
    snap = Snapshot(
        objective=obj,
        grant=grant,
        history=history,
        issued=issued or datetime.now(timezone.utc),
        sequence=sequence,
        approval_signature="",
        history_signature="",
    )
    snap = snap.model_copy(
        update={"approval_signature": operator.sign(snap.approval_bytes()).hex()}
    )
    snap = snap.model_copy(
        update={"history_signature": verifier.sign(snap.history_bytes()).hex()}
    )
    path.write_text(snap.model_dump_json())


def test_two_signers_and_replay(tmp_path):
    obj, grant, history = scenario()
    provision(tmp_path, obj, grant, history)
    assert current(tmp_path) == (obj, grant, history)
    with pytest.raises(ValueError, match="planner"):
        current(tmp_path, caller="unrelated")
    path = tmp_path / "snapshot.json"
    original = path.read_bytes()
    data = json.loads(original)
    for field in ("approval_signature", "history_signature"):
        path.write_text(json.dumps({**data, field: "00" * 64}))
        with pytest.raises(ValueError, match="untrusted"):
            current(tmp_path)
    path.write_bytes(original)
    old_trust = (tmp_path / "trust.json").read_bytes()
    provision(tmp_path, obj, grant.model_copy(update={"revoked": True}), history)
    with pytest.raises(ValueError, match="inactive"):
        current(tmp_path)
    path.write_bytes(original)
    (tmp_path / "trust.json").write_bytes(old_trust)
    with pytest.raises(ValueError, match="stale"):
        current(tmp_path)


def test_expired_history_archive_only(tmp_path):
    args = scenario()
    provision(tmp_path, *args, issued=datetime.now(timezone.utc) - timedelta(minutes=3))
    assert authenticated(tmp_path) == args
    with pytest.raises(ValueError, match="freshness"):
        current(tmp_path)


def test_evidence(tmp_path):
    obj, grant, history = scenario()
    task = plan(obj, grant, history)["task"]
    digest = receipt(tmp_path, task)
    history.verified[task["idempotency_key"]] = digest
    provision(tmp_path, obj, grant, history)
    from pilot.dispatch import _ledger

    with _ledger(tmp_path) as db, db:
        request = json.dumps({"expected_commit": obj.infrastructure}).encode()
        db.execute(
            "INSERT INTO attempts VALUES (?, ?, 'succeeded', 'different-job')",
            (task["idempotency_key"], request),
        )
    with pytest.raises(ValueError, match="unbound"):
        current(tmp_path)
    with _ledger(tmp_path) as db, db:
        db.execute("UPDATE attempts SET job_id='test-review'")
    assert plan(*current(tmp_path))["task"]["target"]["ref"] == obj.ecosystem
    path = tmp_path / "evidence" / f"{digest}.json"
    path.write_bytes(b"altered")
    with pytest.raises(ValueError, match="receipt mismatch"):
        current(tmp_path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        current(tmp_path)
