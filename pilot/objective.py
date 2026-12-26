"""Offline review planner. Approval and history come from a trusted reader."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from devops_control_tower.fluxion import FluxionIssueId

# Changing an instruction changes the approval fingerprint.
CHECKS = {
    "implementation": (
        "infrastructure",
        "Determine how codex-jobd distinguishes interruption from success.",
        "Cite source lines and describe the terminal state after interruption.",
    ),
    "guidance": (
        "ecosystem",
        "Compare operator guidance with the verified interruption findings.",
        "Cite the guidance or document missing coverage and the discrepancy.",
    ),
}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Objective(Record):
    issue: FluxionIssueId
    revision: int = Field(ge=1)
    purpose: Literal["review-interrupted-jobs"]
    seconds: Annotated[int, Field(ge=600, le=900)] | Literal[1800]
    infrastructure: str = Field(pattern=r"^[0-9a-f]{40}$")
    ecosystem: str = Field(pattern=r"^[0-9a-f]{40}$")
    criteria: list[Literal["implementation", "guidance"]]

    def fingerprint(self):
        content = [self.model_dump(mode="json"), CHECKS]
        return sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


class Grant(Record):
    actor: Literal["human/george"]
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires: AwareDatetime
    revoked: bool


class History(Record):
    status: Literal["open", "done", "cancelled"]
    # A trusted verifier supplies the receipt digest for each verified task key.
    verified: dict[str, str]
    # Unresolved tasks include failed and interrupted attempts.
    unresolved: list[str]


def plan(objective: Objective, grant: Grant, history: History):
    """Emit at most one intake candidate. Never submit, close or reopen work."""
    # Revalidate even if an upstream caller used model_copy or mutated a list.
    objective = Objective(**objective.model_dump())
    grant = Grant(**grant.model_dump())
    history = History(**history.model_dump())
    if history.status != "open":
        return {"state": "closed"}
    if grant.revoked or grant.expires <= datetime.now(timezone.utc):
        raise ValueError("inactive approval")
    digest = objective.fingerprint()
    if grant.fingerprint != digest:
        raise ValueError("approval mismatch")
    if objective.criteria != list(CHECKS):
        raise ValueError("expected both checks in dependency order")
    keys = [f"review:{digest}:{name}" for name in CHECKS]
    if set(history.verified) != set(keys[: len(history.verified)]):
        raise ValueError("unrelated receipt or missing prerequisite")
    for receipt in history.verified.values():
        if len(receipt) != 64 or any(c not in "0123456789abcdef" for c in receipt):
            raise ValueError("invalid receipt")
    if history.unresolved:
        return {"state": "reconcile"}
    index = len(history.verified)
    if index == len(keys):
        return {"state": "ready_for_parent_review"}
    name = objective.criteria[index]
    repo, instruction, criterion = CHECKS[name]
    return {
        "state": "candidate",
        "task": {
            "version": "1.0",
            "fluxion_issue": objective.issue,
            "idempotency_key": keys[index],
            "requested_by": {"kind": "agent", "id": "review-planner"},
            "objective": instruction,
            "operation": "analysis",
            "target": {"repo": f"treksavvysky/{repo}", "ref": getattr(objective, repo)},
            "constraints": {
                "time_budget_seconds": 900 if objective.seconds == 1800 else 300,
                "allow_network": False,
                "allow_secrets": False,
            },
            "inputs": {
                "prior_receipts": dict(history.verified),
                "criterion": criterion,
                "evidence": ["report.md", "source revision"],
            },
            "acceptance_criteria": [criterion],
            "evidence_requirements": ["report.md", "source revision"],
            "metadata": {"approval": digest, "criterion": name},
        },
    }


def main():
    """Preview only. Files do not authenticate their authors."""
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("objective", "grant", "history"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        result = plan(
            Objective.model_validate_json(args.objective.read_bytes()),
            Grant.model_validate_json(args.grant.read_bytes()),
            History.model_validate_json(args.history.read_bytes()),
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()


def install_intake_gate(app, directory):
    """Constrain every mutation exposed by the isolated API."""
    from starlette.responses import JSONResponse

    from devops_control_tower.auth import authenticate
    from pilot.authority import current
    from pilot.recovery import check_controls

    @app.middleware("http")
    async def guard(request, call_next):
        path = request.url.path
        if request.method == "GET" and (
            path in {"/health", "/tasks"} or path.startswith("/tasks/")
        ):
            return await call_next(request)
        if request.method == "POST" and path == "/tasks/enqueue":
            caller = authenticate(request.headers.get("authorization"))
            if not caller or not caller.identity:
                return JSONResponse({"detail": "planner required"}, status_code=401)
            try:
                body = await request.json()
                expected = plan(*current(directory, caller=caller.identity))["task"]
                check_controls(directory, expected["idempotency_key"])
                permitted = json.dumps(body, sort_keys=True) == json.dumps(
                    expected, sort_keys=True
                )
            except (ValueError, TypeError, KeyError, OSError, RuntimeError):
                permitted = False
            if permitted:
                return await call_next(request)
        return JSONResponse({"detail": "outside pilot approval"}, status_code=403)
