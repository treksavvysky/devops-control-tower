"""Authentication and caller identity on every route (DEVOPS-CON-5)."""

import json
import re
import uuid

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from devops_control_tower import auth, config
from devops_control_tower.api import app
from tests.conftest import TEST_KEYS, auth_as

SHARED_KEY = "test-shared-key-0001"
READ = {"GET", "HEAD"}

ROUTES = sorted(
    (method, re.sub(r"\{[^}]+\}", "x", route.path))
    for route in app.routes
    if isinstance(route, APIRoute)
    for method in route.methods
)
PROTECTED = [(m, p) for m, p in ROUTES if p not in auth.PUBLIC_PATHS]
# These two are refused for everyone: the objects are immutable
IMMUTABLE = ("/cwom/context-packets/x", "/cwom/constraint-snapshots/x")
WRITES = [
    (m, p)
    for m, p in PROTECTED
    if m not in READ and not (m in ("PUT", "PATCH") and p in IMMUTABLE)
]


@pytest.fixture
def anonymous(setup_test_database):
    """A client that sends no credentials."""
    return TestClient(app)


@pytest.fixture
def shared_key(monkeypatch):
    monkeypatch.setattr(config.settings, "dct_api_key", SHARED_KEY)
    return {"Authorization": f"Bearer {SHARED_KEY}"}


def set_keys(monkeypatch, value):
    raw = value if isinstance(value, str) else json.dumps(value)
    monkeypatch.setattr(config.settings, "dct_agent_keys", raw)


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


class TestEveryRoute:
    def test_the_route_list_is_real(self):
        assert len(PROTECTED) > 40 and len(WRITES) > 12

    @pytest.mark.parametrize("method,path", PROTECTED)
    def test_refused_without_a_key(self, anonymous, method, path):
        assert anonymous.request(method, path).status_code == 401

    @pytest.mark.parametrize("method,path", PROTECTED)
    def test_refused_when_no_key_is_configured(
        self, anonymous, monkeypatch, method, path
    ):
        set_keys(monkeypatch, "")
        monkeypatch.setattr(config.settings, "dct_api_key", None)
        for headers in ({}, bearer(""), bearer("None"), auth_as("Tester@pytest")):
            response = anonymous.request(method, path, headers=headers)
            assert response.status_code == 401

    @pytest.mark.parametrize("method,path", WRITES)
    def test_shared_key_cannot_write(self, anonymous, shared_key, method, path):
        response = anonymous.request(method, path, headers=shared_key)
        assert response.status_code in (403, 422)
        if response.status_code == 422:
            # Body validation may answer first; the dependency must still be there
            route = next(
                r
                for r in app.routes
                if isinstance(r, APIRoute)
                and method in r.methods
                and re.sub(r"\{[^}]+\}", "x", r.path) == path
            )
            calls = [d.call for d in route.dependant.dependencies]
            assert auth.require_actor in calls

    @pytest.mark.parametrize("path", ["/mcp/sse", "/mcp/messages/", "/mcp/", "/nope"])
    def test_non_api_paths_are_refused_too(self, anonymous, path):
        assert anonymous.get(path).status_code == 401
        assert anonymous.post(path).status_code == 401

    def test_public_paths_are_open(self, anonymous):
        for path in ("/health", "/healthz", "/version", "/openapi-gpt.json"):
            assert anonymous.get(path).status_code == 200


class TestCredentials:
    def test_shared_key_can_read(self, anonymous, shared_key):
        assert anonymous.get("/tasks", headers=shared_key).status_code == 200

    def test_shared_key_write_is_403(
        self, anonymous, shared_key, valid_task_payload, monkeypatch
    ):
        response = anonymous.post(
            "/tasks/enqueue", json=valid_task_payload, headers=shared_key
        )
        assert response.status_code == 403

    @pytest.mark.parametrize("param", ["api_key", "token", "key"])
    def test_query_string_keys_are_refused(self, anonymous, param):
        key = TEST_KEYS["Tester@pytest"]
        for path in ("/tasks", "/mcp/sse", "/mcp/messages/"):
            assert anonymous.get(f"{path}?{param}={key}").status_code == 401

    @pytest.mark.parametrize(
        "header", ["", "Bearer", "Bearer ", "Basic abc", "test-key-for-tester"]
    )
    def test_malformed_headers_are_refused(self, anonymous, header):
        response = anonymous.get("/tasks", headers={"Authorization": header})
        assert response.status_code == 401

    def test_non_ascii_key_is_refused_not_an_error(self, anonymous):
        response = anonymous.get(
            "/tasks", headers={b"Authorization": "Bearer clé".encode()}
        )
        assert response.status_code == 401

    @pytest.mark.parametrize("raw", ["{not json", "[]", '"text"', "7", "null", "[[1]]"])
    def test_malformed_registry_admits_nobody(self, anonymous, monkeypatch, raw):
        set_keys(monkeypatch, raw)
        response = anonymous.get("/tasks", headers=auth_as("Tester@pytest"))
        assert response.status_code == 401

    def test_bad_entries_are_ignored_and_good_ones_kept(self, monkeypatch):
        good, dup = "k" * 20, "d" * 20
        set_keys(
            monkeypatch,
            {"A@x": good, "B@x": "short", "C@x": 5, " ": "e" * 20, "D@x": dup}
            | {"E@x": dup},
        )
        assert auth.authenticate(f"Bearer {good}") == auth.Caller("A@x")
        for key in ("short", "5", "e" * 20, dup):
            assert auth.authenticate(f"Bearer {key}") is None

    def test_browser_preflight_needs_no_key(self, anonymous):
        response = anonymous.options(
            "/tasks",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert response.status_code == 200


class TestIdentityBinding:
    """The key decides who acts, whatever the body claims."""

    def enqueue(self, client, payload, identity):
        payload = {**payload, "idempotency_key": str(uuid.uuid4())}
        response = client.post(
            "/tasks/enqueue", json=payload, headers=auth_as(identity)
        )
        assert response.status_code == 201, response.text
        return response.json()

    def test_enqueue_records_the_caller(self, client, valid_task_payload):
        valid_task_payload["requested_by"] = {"kind": "human", "id": "human/george"}
        body = self.enqueue(client, valid_task_payload, "Tester@pytest")
        assert body["task"]["requested_by"]["id"] == "Tester@pytest"
        assert body["task"]["requested_by"]["kind"] == "agent"

    def test_objects_created_by_enqueue_are_audited_as_the_caller(
        self, client, valid_task_payload
    ):
        from devops_control_tower.db.audit_models import AuditLogModel
        from tests.conftest import TestSessionLocal

        cwom = self.enqueue(client, valid_task_payload, "Tester@pytest")["cwom"]
        ids = [cwom[k] for k in ("issue_id", "context_packet_id")]
        ids.append(cwom["constraint_snapshot_id"])
        with TestSessionLocal() as db:
            rows = db.query(AuditLogModel).filter(AuditLogModel.entity_id.in_(ids))
            created = [r for r in rows if r.action == "created"]
            assert len(created) == 3
            assert {r.actor_id for r in rows} == {"Tester@pytest"}  # links too

    def test_human_identity_is_recorded_as_human(self, client, valid_task_payload):
        body = self.enqueue(client, valid_task_payload, "human/george")
        assert body["task"]["requested_by"]["kind"] == "human"

    def make_run(self, client, payload, identity, claimed_executor):
        cwom = self.enqueue(client, payload, "human/george")["cwom"]
        response = client.post(
            "/cwom/runs",
            headers=auth_as(identity),
            json={
                "for_issue": {"kind": "Issue", "id": cwom["issue_id"]},
                "repo": {"kind": "Repo", "id": cwom["repo_id"]},
                "mode": "agent",
                "executor": {
                    "actor": {"actor_kind": "agent", "actor_id": claimed_executor},
                    "runtime": "local",
                },
            },
        )
        assert response.status_code == 201, response.text
        return cwom["issue_id"], response.json()["run"]

    def test_run_executor_and_audit_are_the_caller(self, client, valid_task_payload):
        from devops_control_tower.db.audit_models import AuditLogModel
        from tests.conftest import TestSessionLocal

        _, run = self.make_run(
            client, valid_task_payload, "Tester@pytest", "Reviewer@pytest"
        )
        assert run["executor"]["actor"]["actor_id"] == "Tester@pytest"
        with TestSessionLocal() as db:
            rows = db.query(AuditLogModel).filter_by(entity_id=run["id"]).all()
            assert {r.actor_id for r in rows} == {"Tester@pytest"}

    def under_review(self, issue_id, run_id):
        from devops_control_tower.cwom.primitives import generate_ulid
        from devops_control_tower.db.cwom_models import (
            CWOMEvidencePackModel,
            CWOMIssueModel,
            CWOMRunModel,
        )
        from tests.conftest import TestSessionLocal

        with TestSessionLocal() as db:
            run = db.get(CWOMRunModel, run_id)
            issue = db.get(CWOMIssueModel, issue_id)
            pack = CWOMEvidencePackModel(
                id=generate_ulid(),
                kind="EvidencePack",
                for_run_id=run_id,
                for_run_kind="Run",
                for_issue_id=issue_id,
                for_issue_kind="Issue",
                verdict="pass",
                verdict_reason="All checks passed",
                evaluated_by_kind="system",
                evaluated_by_id="prover-test",
                criteria_results=[],
                evidence_collected=[],
                evidence_missing=[],
                checks_passed=3,
                checks_failed=0,
                checks_skipped=0,
            )
            db.add(pack)
            issue.status = run.status = "under_review"
            db.commit()
            return pack.id

    def review(self, client, identity, claimed, issue_id, run_id, pack_id):
        return client.post(
            "/cwom/reviews",
            headers=auth_as(identity),
            json={
                "for_evidence_pack": {"kind": "EvidencePack", "id": pack_id},
                "for_run": {"kind": "Run", "id": run_id},
                "for_issue": {"kind": "Issue", "id": issue_id},
                "reviewer": {"actor_kind": "human", "actor_id": claimed},
                "decision": "approved",
                "decision_reason": "looks right",
            },
        )

    def test_reviewer_cannot_impersonate_anyone(self, client, valid_task_payload):
        issue_id, run = self.make_run(
            client, valid_task_payload, "Tester@pytest", "Reviewer@pytest"
        )
        pack_id = self.under_review(issue_id, run["id"])
        ids = (issue_id, run["id"], pack_id)

        # The executor, claiming to be George, is still the executor
        assert (
            self.review(client, "Tester@pytest", "human/george", *ids).status_code
            == 403
        )
        # Someone else may review, and is recorded as themselves
        response = self.review(client, "Reviewer@pytest", "human/george", *ids)
        assert response.status_code == 201, response.text
        reviewer = response.json()["review"]["reviewer"]
        assert reviewer["actor_id"] == "Reviewer@pytest"
        assert reviewer["actor_kind"] == "agent"
