# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

DevOps Control Tower (DCT) is an orchestration backbone for AI-assisted development operations. It manages task execution and recording through a FastAPI-based system with database persistence.

**Current Focus (v0 Spine):** The minimal viable path through all 5 pipeline steps. Advanced features (LLM workflows, monitoring agents, event routing) are disabled until the spine is validated.

**v0 Pipeline Status:** Steps 1-5 complete. Core spine validated.

## Common Commands

```bash
# Setup (Poetry - preferred for development)
poetry install
cp .env.example .env

# Setup (pip alternative)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e .
cp .env.example .env

# Database
alembic upgrade head                      # Apply migrations

# Run (local)
python -m devops_control_tower.main       # Start FastAPI server
python -m devops_control_tower.worker     # Start worker (processes queued tasks)

# Run (Docker - includes API, worker, Postgres, Redis)
docker compose up -d postgres redis                                              # Start infra first
docker compose run --rm --entrypoint "" control-tower alembic upgrade head       # Migrate (first time only)
docker compose up -d                                                              # Start all services

# Testing
pytest                                    # All tests
pytest tests/test_file.py                 # Single file
pytest tests/test_file.py::test_name -v   # Single test
pytest -k "pattern"                       # By name pattern
pytest --cov=devops_control_tower         # With coverage (40% minimum)

# Verify migrations on fresh DB
bash scripts/verify_db_fresh.sh

# Linting (CI's lint job runs exactly this; tool versions are pinned in
# .pre-commit-config.yaml, so don't use separately installed black/isort/flake8)
pre-commit run --all-files                # Run all hooks (black, isort, flake8)
mypy devops_control_tower                 # Type checking (not in pre-commit due to SQLAlchemy issues)
```

**Python version:** 3.10+ supported, 3.12 recommended (used in CI and Docker).

## Architecture

```
devops_control_tower/
├── main.py              # Entry point
├── api.py               # FastAPI app with lifespan, routes, orchestrator init
├── config.py            # Pydantic Settings from environment/.env
├── schemas/task_v1.py   # V1 Task Spec contract (source of truth for POST /tasks/enqueue)
├── policy/task_gate.py  # Pure policy evaluation + normalization
├── cwom/                # Canonical Work Object Model - 8 object types with causality
├── db/
│   ├── base.py          # SQLAlchemy engine, SessionLocal
│   ├── models.py        # ORM: Event, Workflow, Agent, Task, Job, Artifact
│   ├── cwom_models.py   # CWOM SQLAlchemy models + join tables
│   ├── audit_models.py  # AuditLog for event sourcing
│   └── migrations/      # Alembic migrations (single directory)
├── core/
│   └── enhanced_orchestrator.py  # Global singleton, DB-integrated
├── mcp.py               # DCT MCP server (FastMCP, 12 tools for Claude Code integration)
├── agents/base.py       # BaseAgent (abstract), AIAgent (LLM-enabled)
└── worker/              # v0 Worker
    ├── loop.py          # Main worker loop (poll, claim, execute, prove, complete)
    ├── pipeline.py      # Shared prove + review functions (used by both worker and MCP)
    ├── executor.py      # Task executors (StubExecutor for v0)
    ├── prover.py        # Proof evaluation → EvidencePack creation
    └── storage.py       # Trace storage (file:// for v0, s3:// for v2)
```

### Key Patterns

- **Database**: SQLite by default. Set `DATABASE_URL` for Postgres.
- **Service Layer**: All DB operations go through service classes (`cwom/services.py`, `db/services.py`, `db/audit_service.py`). Services handle CRUD + business logic validation + audit logging. Never use ORM models directly for state changes.
- **Task Intake**: `POST /tasks/enqueue` → policy validation → DB persist with status `queued`. Idempotency key collisions return **409 Conflict**.
- **Worker**: Polls for `queued` tasks → creates CWOM Run → executes → proves → writes trace folder
- **Prove**: Evaluates Run outputs → creates EvidencePack with verdict (pass/fail/partial)
- **Trace Storage**: URI-based (`file://` v0, `s3://` v2). Run stores `artifact_root_uri`.
- **CWOM Causality**: `Issue + ContextPacket + ConstraintSnapshot + DoctrineRef → Run → Artifact → EvidencePack → ReviewDecision`
- **AuditLog**: All CWOM operations auto-logged with before/after snapshots

## Contract Governance

**Source of Truth:** Pydantic models are the contract. Code is truth, not markdown.

- `TaskCreateLegacyV1` in `schemas/task_v1.py` - Task intake contract
- CWOM schemas in `cwom/` - Work object contracts
- `tests/test_contract_snapshot.py` - Prevents breaking schema changes
- `tests/test_cwom_contract.py` - CWOM schema stability

**Read-Only:** Do NOT modify `docs/specs/task-spec-v1.md` unless explicitly asked.

## Policy Gate Rules

The policy gate (`policy/task_gate.py`) validates tasks before persistence:

- `operation`: must be `code_change`, `docs`, `analysis`, or `ops`
- `target.repo`: must match `DCT_ALLOWED_REPO_PREFIXES` (empty = deny all)
- `constraints.time_budget_seconds`: 30-86400
- `allow_network=true`: DENIED in V1
- `allow_secrets=true`: DENIED in V1

Error codes: `INVALID_OPERATION`, `REPO_NOT_ALLOWED`, `TIME_BUDGET_TOO_LOW`, `TIME_BUDGET_TOO_HIGH`, `NETWORK_ACCESS_DENIED`, `SECRETS_ACCESS_DENIED`

## Quick API Reference

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/tasks/enqueue` | POST | Submit task (policy validated) |
| `/tasks/{id}` | GET | Retrieve task by ID |
| `/cwom/repos` | POST, GET | Create/list repos |
| `/cwom/issues` | POST, GET | Create/list issues |
| `/cwom/issues/{id}` | GET, PATCH | Get/update issue |
| `/cwom/runs` | POST, GET | Create/list runs |
| `/cwom/runs/{id}` | GET, PATCH | Get/update run |
| `/cwom/artifacts` | POST | Create artifact |
| `/cwom/context-packets` | POST | Create (immutable) |
| `/cwom/constraint-snapshots` | POST | Create (immutable) |
| `/cwom/doctrine-refs` | POST, GET | Create/list |
| `/cwom/evidence-packs/{id}` | GET | Get evidence pack |
| `/cwom/evidence-packs` | GET | List evidence packs |
| `/cwom/runs/{id}/evidence-pack` | GET | Get evidence pack for run |
| `/cwom/runs/{id}/attestation` | GET | What a Fluxion attestor cites for a reviewed run |
| `/cwom/issues/{id}/evidence-packs` | GET | List evidence packs for issue |
| `/cwom/reviews` | POST | Submit review decision (approved/rejected/needs_changes) |
| `/cwom/reviews/{id}` | GET | Get review by ID |
| `/cwom/reviews` | GET | List reviews (filter by evidence_pack, issue, decision) |
| `/cwom/evidence-packs/{id}/review` | GET | Get review for evidence pack |
| `/cwom/issues/{id}/reviews` | GET | List reviews for issue |

Use `?create_cwom=true` on `/tasks/enqueue` to auto-create CWOM objects.

## Fluxion

Fluxion governs the work; DCT governs attempts at it. DCT never writes to Fluxion, and nothing in DCT means an issue is done.

- Send `fluxion_issue` (e.g. `DEVOPS-CON-6`) when enqueuing. It is stored on the Task and each Run. Only the format is checked.
- A CWOM Issue is DCT's internal container for attempts. Its `status` says how they are going (`status_scope: dct_execution`); `done` means a run passed review, not that the work is accepted.
- `GET /cwom/runs/{id}/attestation` (and `attestation` in `dct_get_run`) gives a Fluxion attestor the run, evidence pack and review IDs, verdict and digests. It answers 409 until the run is reviewed.

## Authentication

Every route except health, version and API schemas (`PUBLIC_PATHS` in `auth.py`) needs `Authorization: Bearer <key>`, including MCP over HTTP. With no key configured they refuse everyone. Keys in query strings are never accepted.

- `DCT_AGENT_KEYS` maps identities to keys: `{"Claude@codejourney": "<key>", "human/george": "<key>"}`.
- The key decides the identity recorded on tasks, runs, audit rows and reviews; what the request body claims is ignored. The executor of a run can't review it.
- `DCT_API_KEY` (older, shared) has no identity, so it can only read.
- **New write routes must depend on `require_actor`** and pass the caller to the service; `tests/test_auth.py` checks every route.
- The stdio MCP server uses `DCT_ACTOR_ID`. That identity is configured, not proven: the process has direct database access.

## Key Environment Variables

```bash
DATABASE_URL=sqlite:///./devops_control_tower.db  # Or postgresql://...
DCT_ALLOWED_REPO_PREFIXES=myorg/,partnerorg/      # Empty = deny all repos
DCT_AGENT_KEYS={"Claude@codejourney": "<key>"}    # Who may call the API; empty = nobody
DCT_TRACE_ROOT=file:///var/lib/dct/runs           # Trace storage (file:// or s3://)
WORKER_POLL_INTERVAL=5                             # Seconds between polls
DCT_REVIEW_AUTO_APPROVE=false                      # Auto-approve passing evidence packs
DCT_REVIEW_AUTO_APPROVE_VERDICTS=pass              # Verdicts that qualify for auto-approve
DEBUG=false
API_PORT=8000
OPENAI_API_KEY=...     # For AI agents
ANTHROPIC_API_KEY=...  # For AI agents
```

## Testing Notes

- pytest markers: `@pytest.mark.unit`, `@pytest.mark.integration`, `@pytest.mark.slow`, `@pytest.mark.e2e`
- Coverage minimum: 40%
- CI uses Postgres; local dev uses SQLite by default
- CI also runs pre-commit hooks and Bandit/Safety security scans

### Test DB Setup (critical pattern in `tests/conftest.py`)

Tests use in-memory SQLite with `StaticPool`. The conftest patches `db_base.SessionLocal` **before** importing the app, so the orchestrator (which creates its own sessions) also uses the test DB. Import order matters:

1. `os.environ.setdefault("DCT_ALLOWED_REPO_PREFIXES", "testorg/")` — set env before app import
2. Patch `db_base.SessionLocal = TestSessionLocal` — before app import
3. `from devops_control_tower.api import app` — import app after patching
4. `app.dependency_overrides[get_db] = override_get_db` — for route-injected sessions

Use `db_session` fixture for direct DB tests, `client` fixture for API tests.

Key test files:
- `tests/test_api_tasks.py` - Task enqueue endpoint
- `tests/test_policy.py` - Policy validation
- `tests/test_contract_snapshot.py` - Schema contract (prevents breaking changes)
- `tests/test_cwom_*.py` - CWOM schemas, DB, API, integration
- `tests/test_cwom_crud_integration.py` - Phase 3: DB round-trips, relationships, join table queries, causality chain (55 tests)
- `tests/test_auth.py`, `tests/test_mcp_http_auth.py` - Authentication and caller identity (REST; MCP against a real server)
- `tests/test_audit_log.py` - AuditLog model and service
- `tests/test_mcp_server.py` - DCT MCP server tools (35 tests, 9 classes)

### Integration test scripts (require running server + `jq`, and `DCT_KEY` set to an agent key)

```bash
./scripts/test_intake.sh [BASE_URL]   # 9 tests - end-to-end intake flow
./scripts/test_worker.sh [BASE_URL]   # 7 tests - end-to-end worker flow
./scripts/test_prove.sh [BASE_URL]    # 8 tests - end-to-end prove flow
./scripts/test_review.sh [BASE_URL]   # 9 tests - end-to-end review flow
bash scripts/verify_db_fresh.sh       # Fresh DB migration verification (no server needed)
```

## v0 Pipeline Steps

The core operating model: **Turn fuzzy intent into audited, deterministic work.**

| Step | Name | Status | Description |
|------|------|--------|-------------|
| 1 | **Intake** | ✅ Complete | Task submission → Context Packet → Policy validation → DB persist |
| 2 | **Gate** | ✅ Complete | Policy + feasibility checks (repo allowlist, time budgets, no secrets/network) |
| 3 | **Work** | ✅ Complete | Worker claims task → creates Run → executes → writes trace folder |
| 4 | **Prove** | ✅ Complete | Prover evaluates Run → creates EvidencePack with verdict |
| 5 | **Review** | ✅ Complete | Merge gate - auto-approve or manual review before done |

### Step Details

**Step 1: Intake → Context Packet**
- `POST /tasks/enqueue` with task spec
- Creates CWOM Issue + ContextPacket (with `?create_cwom=true`)
- Idempotent via `idempotency_key`
- AuditLog records creation

**Step 2: Gate → Policy + Feasibility**
- Policy gate validates: operation type, repo allowlist, time budget, no network/secrets
- Returns structured error codes on rejection
- Runs synchronously during intake

**Step 3: Work → Trace Folder**
- Worker polls for `queued` tasks
- Claims task atomically (optimistic locking)
- Creates CWOM Run with `artifact_root_uri`
- Executes via executor (StubExecutor in v0)
- Writes trace folder: manifest.json, events.jsonl, trace.log, artifacts/

**Step 4: Prove → Evidence Pack**
- Prover evaluates Run outputs against acceptance criteria
- v0 automated checks: run status, no failure, evidence artifacts exist
- Acceptance criteria marked "unverified" (v1 will use LLM evaluation)
- Creates EvidencePack with verdict: `pass`, `fail`, `partial`, or `pending`
- Writes evidence folder `evidence/<evidence_pack_id>/`: verdict.json, collected.json, criteria/ (one folder per proof attempt; the pack's `evidence_uri` names it)

**Step 5: Review → Merge Gate**
- After Prove, worker checks review policy (`DCT_REVIEW_AUTO_APPROVE`)
- Auto-approve: If enabled AND verdict qualifies, creates ReviewDecision(approved, system), Issue/Run stay `done`
- Manual review: Otherwise, Issue/Run transition to `under_review`, await `POST /cwom/reviews`
- On approved: Issue/Run → `done`. On rejected/needs_changes: Issue/Run → `failed`
- Task status stays `completed` (work IS done, review gates the Issue lifecycle)
- v0: Internal review only. v1: GitHub PR integration with merge gates

## Stage Progress

- **CWOM v0.1** (Complete): 8 object types with causality chain
- **AuditLog** (Complete): Event sourcing for all CWOM operations
- **v0 Pipeline** (Steps 1-5 Complete): Intake → Gate → Work → Prove → Review
- **Phase 3 CRUD Integration Tests** (Complete): 55 tests covering DB round-trips, relationships, join table queries, full causality chain, immutability, status transitions, audit trails
- **Phase 4 CI Verification** (Complete): Fresh DB migration verification (SQLite + PostgreSQL) in CI
- **DCT MCP Server** (Complete): 12 tools for Claude Code integration, shared pipeline extraction, 35 tests

Progress docs:
- `STAGE-01-SUMMARY.md`
- `docs/cwom/CWOM-IMPLEMENTATION-PLAN.md`
- `docs/cwom/CWOM-COMPLETION-ROADMAP.md` (Phases 1-4 Complete)

## CWOM Reference

CWOM is the "wiring standard" for composable work objects. Full spec: `docs/cwom/cwom-spec-v0.1.md`

| Object | Purpose |
|--------|---------|
| **Repo** | Work container (codebase, project boundary) |
| **Issue** | Unit of intent (what we want) |
| **ContextPacket** | Versioned briefing (immutable once created) |
| **ConstraintSnapshot** | Operating envelope (immutable once created) |
| **DoctrineRef** | Governing rules |
| **Run** | Execution attempt |
| **Artifact** | Output of a Run |
| **EvidencePack** | Proof that Run outputs meet acceptance criteria |
| **ReviewDecision** | Approval decision for an EvidencePack |

**Causality Chain:**
```
Issue + ContextPacket + ConstraintSnapshot + DoctrineRef → Run → Artifact → EvidencePack → ReviewDecision
```

```python
from devops_control_tower.cwom import (
    Repo, Issue, Run, Artifact, EvidencePack,
    Actor, Source, Ref, Verdict, CriterionStatus,
    ObjectKind, IssueType, RunMode, ArtifactType, Executor
)
```

### Task-CWOM Adapter

```python
from devops_control_tower.cwom.task_adapter import task_to_cwom, issue_to_task

# Task → CWOM objects
cwom_objects = task_to_cwom(task_spec, db_session)

# CWOM → Task format
task_dict = issue_to_task(issue, context_packet, constraint_snapshot, repo)
```

### AuditService

```python
from devops_control_tower.db.audit_service import AuditService

audit = AuditService(db_session)
audit.log_create(entity_kind="Issue", entity_id=id, after=data, actor_kind="agent", actor_id="worker-1")
audit.log_status_change(entity_kind="Run", entity_id=id, old_status="planned", new_status="running", ...)
history = audit.query_by_entity("Issue", issue_id)
```

## Migration Chain

```
a1b2c3d4e5f6 (core: events, workflows, agents)
    ↓
b2f6a732d137 (tasks table)
    ↓
c3e8f9a21b4d (CWOM tables)
    ↓
d4a9b8c2e5f6 (cwom_issue_id to tasks)
    ↓
e5f6a7b8c9d0 (trace_id, jobs, artifacts)
    ↓
f7a8b9c0d1e2 (audit_log table)
    ↓
g8b9c0d1e2f3 (FK tasks.cwom_issue_id)
    ↓
h9c0d1e2f3a4 (artifact_root_uri on runs)
    ↓
i0d1e2f3a4b5 (evidence_packs table)
    ↓
j1e2f3a4b5c6 (review_decisions table, under_review status)
    ↓
... (leases, claims and proof stage; see the versions directory)
    ↓
p7e8f9a0b1c2 (fluxion_issue on tasks and runs)
```

## Worker Reference

```bash
# Start worker
python -m devops_control_tower.worker

# With options
python -m devops_control_tower.worker --poll-interval 10 --executor stub
```

### Trace Folder Structure

```
/var/lib/dct/runs/{run_id}/
├── manifest.json       # Run metadata, timestamps, status, result
├── events.jsonl        # Structured events (machine-parseable)
├── trace.log           # Human-readable execution log
├── context.json        # ContextPacket snapshot (if available)
├── constraints.json    # ConstraintSnapshot (if available)
├── artifacts/          # Output files from executor
│   └── output.md       # Stub executor placeholder
└── evidence/           # Proof artifacts (from Prover)
    └── <evidence_pack_id>/  # One folder per proof attempt; the committed
        ├── verdict.json     # pack's evidence_uri names its folder
        ├── collected.json   # Evidence items found/missing
        └── criteria/        # Per-criterion evaluation results
            └── criterion_N.json
```

### Worker Flow

```
1. Poll: Find tasks with status='queued'
2. Claim: Atomically update to 'running' (optimistic locking)
3. Create Run: CWOM Run with artifact_root_uri
4. Execute: StubExecutor (v0) or real executor (v1+)
5. Write trace: Folder with manifest, events, artifacts
6. Prove: Evaluate outputs → create EvidencePack with verdict
7. Review: Auto-approve (if policy allows) or set Issue/Run to under_review
8. Complete: Task → completed; Issue/Run → done (auto) or under_review (manual)
```

### EvidencePack Verdicts

| Verdict | Meaning |
|---------|---------|
| `pass` | All automated checks passed, evidence requirements met, no criteria unverified |
| `fail` | Run failed or errored |
| `partial` | Some evidence missing or acceptance criteria unverified |
| `pending` | Awaiting evaluation (not used in v0) |

v0 marks acceptance criteria as "unverified" - LLM evaluation comes in v1.

## ChatGPT Actions Integration

Three task endpoints are exposed for ChatGPT custom GPTs:

| Endpoint | operationId | Description |
|----------|-------------|-------------|
| `POST /tasks/enqueue` | `enqueueTask` | Submit a task |
| `GET /tasks/{id}` | `getTask` | Get task by ID |
| `GET /tasks` | `listTasks` | List tasks with filters |

**Auth:** Give the GPT its own key in `DCT_AGENT_KEYS` (see Authentication). The shared `DCT_API_KEY` can only read.

**OpenAPI Spec:** `GET /openapi-gpt.json` returns a filtered spec for ChatGPT Actions.

**GPT Instructions:** See `docs/gpt-actions-instructions.md` for the custom GPT system prompt.

**Setup in ChatGPT:**
1. Deploy the API to a public HTTPS endpoint
2. Set `DCT_AGENT_KEYS` (with an entry for the GPT) and `DCT_API_BASE_URL`
3. In the GPT builder, import the schema from `https://your-domain/openapi-gpt.json`
4. Set authentication to "API Key" with "Bearer" type, paste the key
5. Copy contents of `docs/gpt-actions-instructions.md` into the GPT's instructions

## DCT MCP Server

The MCP server lets Claude Code act as a real executor — claiming tasks, doing work with native tools, and reporting results back through MCP tool calls. This eliminates subprocess management, prompt synthesis, and output parsing.

```bash
# Start MCP server (stdio transport)
dct-mcp
python -m devops_control_tower.mcp
```

### Claude Code Configuration

Add to `.claude/settings.local.json` (or workspace `.mcp.json`):
```json
{
  "mcpServers": {
    "dct": {
      "command": "python3",
      "args": ["-m", "devops_control_tower.mcp"],
      "cwd": "/root/projects/devops-control-tower",
      "env": {
        "DATABASE_URL": "postgresql+psycopg2://devops:devops@localhost:5432/devops_control_tower",
        "DCT_ACTOR_ID": "Claude@codejourney",
        "DCT_ALLOWED_REPO_PREFIXES": "testorg/,myorg/",
        "DCT_TRACE_ROOT": "file:///tmp/dct-traces",
        "DCT_REVIEW_AUTO_APPROVE": "true",
        "DCT_REVIEW_AUTO_APPROVE_VERDICTS": "pass"
      }
    }
  }
}
```

**Important:** The MCP server runs as a local stdio process, so use `localhost:5432` (not `postgres:5432` which is Docker-internal). The Docker stack must be running for Postgres access.

### MCP Tool Inventory

| Tool | Category | Description |
|------|----------|-------------|
| `dct_list_tasks` | Lifecycle | List tasks by status (default: queued) |
| `dct_claim_task` | Lifecycle | Atomically claim a queued task, creates Run with mode=agent |
| `dct_get_context` | Lifecycle | Get ContextPacket + ConstraintSnapshot for a claimed task |
| `dct_report_artifact` | Lifecycle | Upload an artifact (diff, log, file) to the trace store |
| `dct_complete_task` | Lifecycle | Mark task done/failed, triggers prove + review pipeline |
| `dct_get_task` | Observation | Get task details by ID |
| `dct_get_run` | Observation | Get run details by ID |
| `dct_get_evidence` | Observation | Get evidence pack by ID |
| `dct_get_audit_trail` | Observation | Get audit log for any CWOM entity |
| `dct_submit_review` | Review | Approve/reject an evidence pack |
| `dct_list_pending_reviews` | Review | List evidence packs awaiting review |
| `dct_enqueue_task` | Creation | Submit a new task (policy validated) |

### Agent Workflow

```
1. dct_list_tasks()                          # Find queued work
2. dct_claim_task(task_id)                   # Claim it (creates Run)
3. dct_get_context(task_id)                  # Read briefing + constraints
4. ... do the work using Claude Code tools ...
5. dct_report_artifact(task_id, name, content)  # Upload results
6. dct_complete_task(task_id, success=true)   # Triggers prove + review
```

### Implementation Notes

- **Shared pipeline**: `worker/pipeline.py` contains `run_prove()` and `apply_review_policy()` used by both the worker loop and MCP server
- **Run mode**: Worker creates runs with `mode="system"`, MCP creates with `mode="agent"` for audit differentiation
- **In-memory claims**: `_active_claims` dict tracks task_id → run_id/trace_uri/store mappings, with DB fallback
- **Design doc**: `docs/DCT-MCP-SERVER-DESIGN.md` has full tool specs, response shapes, and architecture details
- **Tests**: `tests/test_mcp_server.py` — 35 tests across 9 classes
- **Live test plan**: `docs/DCT-MCP-EXECUTOR-TEST-PLAN.md` — 8 scenarios for testing with Claude Code as executor
