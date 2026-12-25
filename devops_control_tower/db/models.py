"""
SQLAlchemy models for DevOps Control Tower.
"""

import uuid as uuid_module
from typing import Any, Dict

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
)
from sqlalchemy.sql import func
from sqlalchemy.types import CHAR

from .base import Base


class GUID(TypeDecorator):
    """Platform-independent UUID type.

    Uses PostgreSQL's UUID type when available, otherwise uses CHAR(36)
    storing as stringified hex values.
    """

    impl = CHAR
    cache_ok = True

    def load_dialect_impl(self, dialect):
        # Always use CHAR(36) to match existing varchar columns in migrations
        return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return value
        if isinstance(value, uuid_module.UUID):
            return str(value)
        return str(uuid_module.UUID(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return value
        elif isinstance(value, uuid_module.UUID):
            return value
        else:
            return uuid_module.UUID(value)


class TaskModel(Base):
    """SQLAlchemy model for DCT V1 Task Spec.

    This model matches the schema defined in migration b2f6a732d137.
    """

    __tablename__ = "tasks"

    # Primary key - server-generated UUID (portable across DBs)
    id = Column(GUID(), primary_key=True, default=uuid_module.uuid4)
    version = Column(String(10), nullable=False, default="1.0")
    idempotency_key = Column(String(256), nullable=True, unique=True, index=True)

    # Audit information (requested_by)
    requested_by_kind = Column(
        Enum("human", "agent", "system", name="requester_kind"),
        nullable=False,
        index=True,
    )
    requested_by_id = Column(String(128), nullable=False, index=True)
    requested_by_label = Column(String(256), nullable=True)

    # Task definition
    objective = Column(Text, nullable=False)
    operation = Column(
        Enum("code_change", "docs", "analysis", "ops", name="operation_type"),
        nullable=False,
        index=True,
    )

    # Target information
    target_repo = Column(String(256), nullable=False, index=True)
    target_ref = Column(String(256), nullable=False, default="main")
    target_path = Column(String(512), nullable=False, default="")

    # Constraints
    time_budget_seconds = Column(Integer, nullable=False, default=900)
    allow_network = Column(Boolean, nullable=False, default=False)
    allow_secrets = Column(Boolean, nullable=False, default=False)

    # Task data
    inputs = Column(JSON, nullable=False, default=dict)
    task_metadata = Column("metadata", JSON, nullable=False, default=dict)

    # Status tracking
    status = Column(
        Enum(
            "pending",
            "queued",
            "running",
            "completed",
            "failed",
            "cancelled",
            "held",
            name="task_status",
        ),
        nullable=False,
        default="pending",
        index=True,
    )

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    queued_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Execution details
    assigned_to = Column(String(100), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Incremented by every claim; lifecycle writes compare on it so a stale
    # holder or a stale reaper can never act on a newer claim (DEVOPS-CON-11, N1)
    claim_generation = Column(Integer, nullable=False, default=0, server_default="0")
    # Expired lease whose holder's termination could not be confirmed (DEVOPS-CON-11)
    held_at = Column(DateTime(timezone=True), nullable=True)
    held_reason = Column(Text, nullable=True)
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    trace_path = Column(String(512), nullable=True)

    # CWOM Integration (Phase 4)
    cwom_issue_id = Column(String(128), nullable=True, index=True)
    # The Fluxion issue this task is for (DEVOPS-CON-6)
    fluxion_issue = Column(String(64), nullable=True, index=True)

    # Sprint-0: Trace ID for end-to-end causality tracking
    trace_id = Column(String(36), nullable=True, index=True)

    # Indexes for common queries
    __table_args__ = (
        Index("ix_tasks_status_operation", "status", "operation"),
        Index("ix_tasks_requester", "requested_by_kind", "requested_by_id"),
        Index("ix_tasks_status_lease_expires_at", "status", "lease_expires_at"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary matching DCT V1 Task Spec."""
        return {
            "task_id": str(self.id),
            "version": self.version,
            "idempotency_key": self.idempotency_key,
            "requested_by": {
                "kind": self.requested_by_kind,
                "id": self.requested_by_id,
                "label": self.requested_by_label,
            },
            "objective": self.objective,
            "operation": self.operation,
            "target": {
                "repo": self.target_repo,
                "ref": self.target_ref,
                "path": self.target_path,
            },
            "constraints": {
                "time_budget_seconds": self.time_budget_seconds,
                "allow_network": self.allow_network,
                "allow_secrets": self.allow_secrets,
            },
            "inputs": self.inputs,
            "metadata": self.task_metadata,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "queued_at": self.queued_at.isoformat() if self.queued_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat()
            if self.completed_at
            else None,
            "assigned_to": self.assigned_to,
            "lease_expires_at": self.lease_expires_at.isoformat()
            if self.lease_expires_at
            else None,
            "claim_generation": self.claim_generation,
            "held_at": self.held_at.isoformat() if self.held_at else None,
            "held_reason": self.held_reason,
            "result": self.result,
            "error": self.error,
            "trace_path": self.trace_path,
            "cwom_issue_id": self.cwom_issue_id,
            "fluxion_issue": self.fluxion_issue,
            "trace_id": self.trace_id,
        }


class EventModel(Base):
    """SQLAlchemy model for events."""

    __tablename__ = "events"

    # Primary fields
    id = Column(GUID(), primary_key=True, default=uuid_module.uuid4)
    type = Column(String(100), nullable=False, index=True)
    source = Column(String(100), nullable=False, index=True)
    data = Column(JSON, nullable=False, default=dict)
    priority = Column(
        Enum("low", "medium", "high", "critical", name="event_priority"),
        nullable=False,
        default="medium",
        index=True,
    )
    tags = Column(JSON, nullable=False, default=dict)

    # Status tracking
    status = Column(
        Enum("pending", "processing", "completed", "failed", name="event_status"),
        nullable=False,
        default="pending",
        index=True,
    )

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)

    # Processing details
    processed_by = Column(String(100), nullable=True)
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)

    # Indexes for common queries
    __table_args__ = (
        Index("ix_events_type_status", "type", "status"),
        Index("ix_events_created_at", "created_at"),
        Index("ix_events_priority_status", "priority", "status"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary."""
        return {
            "id": str(self.id),
            "type": self.type,
            "source": self.source,
            "data": self.data,
            "priority": self.priority,
            "tags": self.tags,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "processed_at": self.processed_at.isoformat()
            if self.processed_at
            else None,
            "processed_by": self.processed_by,
            "result": self.result,
            "error": self.error,
        }


class WorkflowModel(Base):
    """SQLAlchemy model for workflows."""

    __tablename__ = "workflows"

    # Primary fields
    id = Column(GUID(), primary_key=True, default=uuid_module.uuid4)
    name = Column(String(100), nullable=False, unique=True, index=True)
    description = Column(Text, nullable=True)

    # Configuration
    trigger_events = Column(JSON, nullable=False, default=list)  # List of event types
    trigger_conditions = Column(Text, nullable=True)  # Stored as serialized function
    steps = Column(JSON, nullable=False, default=list)  # List of workflow steps

    # Status and execution tracking
    status = Column(
        Enum(
            "idle",
            "running",
            "completed",
            "failed",
            "cancelled",
            name="workflow_status",
        ),
        nullable=False,
        default="idle",
        index=True,
    )

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    last_executed_at = Column(DateTime(timezone=True), nullable=True)

    # Execution details
    execution_count = Column(Integer, nullable=False, default=0)
    last_execution_context = Column(JSON, nullable=True)
    last_result = Column(JSON, nullable=True)
    last_error = Column(Text, nullable=True)

    # Configuration
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    timeout_seconds = Column(Integer, nullable=False, default=3600)  # 1 hour default

    # Indexes
    __table_args__ = (
        Index("ix_workflows_status_active", "status", "is_active"),
        Index("ix_workflows_last_executed", "last_executed_at"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary."""
        return {
            "id": str(self.id),
            "name": self.name,
            "description": self.description,
            "trigger_events": self.trigger_events,
            "steps": self.steps,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "last_executed_at": self.last_executed_at.isoformat()
            if self.last_executed_at
            else None,
            "execution_count": self.execution_count,
            "last_result": self.last_result,
            "last_error": self.last_error,
            "is_active": self.is_active,
            "timeout_seconds": self.timeout_seconds,
        }


class AgentModel(Base):
    """SQLAlchemy model for AI agents."""

    __tablename__ = "agents"

    # Primary fields
    id = Column(GUID(), primary_key=True, default=uuid_module.uuid4)
    name = Column(String(100), nullable=False, unique=True, index=True)
    type = Column(
        String(50), nullable=False, index=True
    )  # e.g., 'infrastructure', 'security'
    description = Column(Text, nullable=True)

    # Configuration
    config = Column(JSON, nullable=False, default=dict)
    capabilities = Column(JSON, nullable=False, default=list)  # List of capabilities

    # Status tracking
    status = Column(
        Enum(
            "inactive", "starting", "running", "stopping", "error", name="agent_status"
        ),
        nullable=False,
        default="inactive",
        index=True,
    )

    # Health and performance
    last_heartbeat = Column(DateTime(timezone=True), nullable=True)
    health_status = Column(String(20), nullable=False, default="unknown", index=True)
    health_details = Column(JSON, nullable=True)

    # Execution statistics
    tasks_completed = Column(Integer, nullable=False, default=0)
    tasks_failed = Column(Integer, nullable=False, default=0)
    average_response_time = Column(Integer, nullable=True)  # in milliseconds

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    last_activity_at = Column(DateTime(timezone=True), nullable=True)

    # Configuration
    is_enabled = Column(Boolean, nullable=False, default=True, index=True)
    auto_restart = Column(Boolean, nullable=False, default=True)
    max_concurrent_tasks = Column(Integer, nullable=False, default=5)

    # Error tracking
    last_error = Column(Text, nullable=True)
    error_count = Column(Integer, nullable=False, default=0)

    # Indexes
    __table_args__ = (
        Index("ix_agents_type_status", "type", "status"),
        Index("ix_agents_health_enabled", "health_status", "is_enabled"),
        Index("ix_agents_last_activity", "last_activity_at"),
    )

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary."""
        return {
            "id": str(self.id),
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "config": self.config,
            "capabilities": self.capabilities,
            "status": self.status,
            "last_heartbeat": self.last_heartbeat.isoformat()
            if self.last_heartbeat
            else None,
            "health_status": self.health_status,
            "health_details": self.health_details,
            "tasks_completed": self.tasks_completed,
            "tasks_failed": self.tasks_failed,
            "average_response_time": self.average_response_time,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_activity_at": self.last_activity_at.isoformat()
            if self.last_activity_at
            else None,
            "is_enabled": self.is_enabled,
            "auto_restart": self.auto_restart,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "last_error": self.last_error,
            "error_count": self.error_count,
        }


# Note: The canonical TaskModel for DCT V1 Task Spec is defined above as TaskModel
# with __tablename__ = "tasks_v1".
# The duplicate definition that was here has been removed.


class JobModel(Base):
    """SQLAlchemy model for Sprint-0 jobs.

    A job represents a single execution attempt of a task.
    Jobs track worker assignment and execution state with trace_id propagation.
    """

    __tablename__ = "jobs"

    # Primary key - UUID string for portability
    id = Column(String(36), primary_key=True)
    task_id = Column(String(36), nullable=False, index=True)
    trace_id = Column(String(36), nullable=False, index=True)

    # Status tracking
    status = Column(
        Enum("pending", "claimed", "running", "completed", "failed", name="job_status"),
        nullable=False,
        default="pending",
        index=True,
    )

    # Worker assignment
    worker_id = Column(String(100), nullable=True, index=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Results
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=True)

    # Indexes
    __table_args__ = (Index("ix_jobs_status_created", "status", "created_at"),)

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary."""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "trace_id": self.trace_id,
            "status": self.status,
            "worker_id": self.worker_id,
            "claimed_at": self.claimed_at.isoformat() if self.claimed_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat()
            if self.completed_at
            else None,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ArtifactModel(Base):
    """SQLAlchemy model for Sprint-0 artifacts.

    Artifacts are outputs produced during task/job execution.
    Each artifact carries trace_id for end-to-end causality tracking.

    Note: This is separate from CWOM artifacts (cwom_artifacts table).
    Sprint-0 artifacts are simpler and focused on trace-based debugging.
    """

    __tablename__ = "artifacts"

    # Primary key
    id = Column(String(36), primary_key=True)
    task_id = Column(String(36), nullable=False, index=True)
    job_id = Column(String(36), nullable=True, index=True)
    trace_id = Column(String(36), nullable=False, index=True)

    # Artifact type
    kind = Column(
        Enum("log", "diff", "report", "file", "metric", "error", name="artifact_kind"),
        nullable=False,
        default="log",
        index=True,
    )

    # Reference to actual content
    uri = Column(
        String(1024), nullable=True
    )  # External reference (S3, file path, etc.)
    ref = Column(String(512), nullable=True)  # Internal reference
    content = Column(Text, nullable=True)  # Inline content for small artifacts

    # Content metadata
    content_type = Column(String(100), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    checksum = Column(String(128), nullable=True)
    meta = Column(JSON, nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), nullable=False, default=func.now())

    # Indexes
    __table_args__ = (Index("ix_artifacts_created_at", "created_at"),)

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to dictionary."""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "job_id": self.job_id,
            "trace_id": self.trace_id,
            "kind": self.kind,
            "uri": self.uri,
            "ref": self.ref,
            "content": self.content,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "checksum": self.checksum,
            "meta": self.meta,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
