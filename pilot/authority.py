"""Verify operator and independent review records at the pilot boundary."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import AwareDatetime, Field

from pilot.objective import CHECKS, Grant, History, Objective, Record, plan


class Trust(Record):
    operator: str
    verifier: str
    planner: str = Field(min_length=1)


class Snapshot(Record):
    objective: Objective
    grant: Grant
    history: History
    sequence: int = Field(ge=1, le=2**63 - 1)
    issued: AwareDatetime
    approval_signature: str
    history_signature: str

    def approval_bytes(self):
        return canonical(["dct-review-v1", self.objective, self.grant])

    def history_bytes(self):
        return canonical(
            [
                "dct-history-v1",
                self.approval_signature,
                self.sequence,
                self.issued.isoformat(),
                self.history,
            ]
        )


def canonical(items):
    return json.dumps(
        items,
        default=lambda item: item.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


class Receipt(Record):
    task_key: str
    revision: str
    job_id: str = Field(min_length=1)
    outcome: Literal["verified"]
    findings: str = Field(min_length=1, max_length=4000)


def _read(directory, digest):
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("invalid receipt digest")
    data = (directory / "evidence" / f"{digest}.json").read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError("receipt mismatch")
    return Receipt.model_validate_json(data)


def findings(directory, digest):
    return _read(directory, digest).findings


SERVICE_STATE = Path("/var/lib/dct")
SERVICE_CONFIG = Path("/etc/dct")


def _record_bytes(directory, name):
    if directory.resolve() != SERVICE_STATE:
        return (directory / name).read_bytes()
    # A ledger restore cannot restore service authority. Only the independent
    # publisher can update this root-owned configuration.
    path = SERVICE_CONFIG / name
    for item in (SERVICE_CONFIG, path):
        info = item.lstat()
        if item.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted service authority")
    if not path.is_file():
        raise ValueError("missing service authority")
    return path.read_bytes()


def _verify(directory):
    trust = Trust.model_validate_json(_record_bytes(directory, "trust.json"))
    snap = Snapshot.model_validate_json(_record_bytes(directory, "snapshot.json"))
    operator = bytes.fromhex(trust.operator)
    verifier = bytes.fromhex(trust.verifier)
    if operator == verifier:
        raise ValueError("separate verifier required")
    try:
        Ed25519PublicKey.from_public_bytes(operator).verify(
            bytes.fromhex(snap.approval_signature), snap.approval_bytes()
        )
        Ed25519PublicKey.from_public_bytes(verifier).verify(
            bytes.fromhex(snap.history_signature), snap.history_bytes()
        )
    except InvalidSignature as err:
        raise ValueError("untrusted snapshot") from err
    obj = snap.objective
    fingerprint = obj.fingerprint()
    if fingerprint != snap.grant.fingerprint or obj.criteria != list(CHECKS):
        raise ValueError("incorrect approval scope")
    expected = {
        f"review:{fingerprint}:{name}": getattr(obj, definition[0])
        for name, definition in CHECKS.items()
    }
    verified = snap.history.verified
    if set(verified) != set(list(expected)[: len(verified)]):
        raise ValueError("unrelated or unordered evidence")
    for key, digest in verified.items():
        receipt = _read(directory, digest)
        if receipt.task_key != key or receipt.revision != expected[key]:
            raise ValueError("evidence is for another task or revision")
    return snap, trust


def authenticated(directory: Path):
    """Archive validation only. This permits expired records, never dispatch."""
    snap, _ = _verify(directory)
    return snap.objective, snap.grant, snap.history


def _advance(directory, snap):
    # One monotonic sequence per issue, including revocations and closed states.
    digest = sha256(snap.history_bytes()).hexdigest()
    with closing(sqlite3.connect(directory / "authority.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS seen "
            "(issue TEXT PRIMARY KEY, seq INTEGER, digest TEXT, revision INTEGER)"
        )
        issue = snap.objective.issue
        previous = db.execute(
            "SELECT seq,digest,revision FROM seen WHERE issue=?", (issue,)
        ).fetchone()
        if previous and (
            snap.sequence < previous[0]
            or (snap.sequence == previous[0] and digest != previous[1])
            or snap.objective.revision < previous[2]
        ):
            raise ValueError("stale or conflicting snapshot")
        db.execute(
            "INSERT OR REPLACE INTO seen VALUES (?,?,?,?)",
            (issue, snap.sequence, digest, snap.objective.revision),
        )


def current(directory: Path, *, caller=None):
    from pilot.recovery import check_evidence

    snap, trust = _verify(directory)
    if caller is not None and caller != trust.planner:
        raise ValueError("wrong planner")
    age = (datetime.now(timezone.utc) - snap.issued).total_seconds()
    if not 0 <= age <= 120:
        raise ValueError("history outside freshness window")
    _advance(directory, snap)
    records = snap.objective, snap.grant, snap.history
    if plan(*records)["state"] != "candidate":
        raise ValueError("no eligible task")
    for key, digest in snap.history.verified.items():
        check_evidence(directory, key, digest)
    return records
