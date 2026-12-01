"""Proof-stage identity: at most one stage evidence pack and policy decision per run

Adds a nullable cwom_evidence_packs.proof_stage_run_id and
cwom_review_decisions.proof_stage_run_id, each with a unique index
(DEVOPS-CON-11, PR #12 re-review R1). The proof stage sets them to the run ID
on the evidence pack it produces and on the decision its review policy makes,
so the database refuses a second commit of the same run's proof stage even if
the stage's lock were bypassed. NULL (every existing row, every human review,
any future re-evaluation) is not constrained; existing rows are not
backfilled, so the upgrade cannot fail on historical duplicates.

Operational note: quiesce executors and proof recovery before migrating or
rolling back. Downgrading removes the backstop; the stage's row lock remains.

Revision ID: o6d7e8f9a0b1
Revises: n5c6d7e8f9a0
Create Date: 2026-12-01
"""
import sqlalchemy as sa
from alembic import op

revision = "o6d7e8f9a0b1"
down_revision = "n5c6d7e8f9a0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cwom_evidence_packs",
        sa.Column("proof_stage_run_id", sa.String(128), nullable=True),
    )
    op.create_index(
        "uq_cwom_evidence_packs_proof_stage",
        "cwom_evidence_packs",
        ["proof_stage_run_id"],
        unique=True,
    )
    op.add_column(
        "cwom_review_decisions",
        sa.Column("proof_stage_run_id", sa.String(128), nullable=True),
    )
    op.create_index(
        "uq_cwom_review_decisions_proof_stage",
        "cwom_review_decisions",
        ["proof_stage_run_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "uq_cwom_review_decisions_proof_stage", table_name="cwom_review_decisions"
    )
    with op.batch_alter_table("cwom_review_decisions") as batch:
        batch.drop_column("proof_stage_run_id")
    op.drop_index(
        "uq_cwom_evidence_packs_proof_stage", table_name="cwom_evidence_packs"
    )
    with op.batch_alter_table("cwom_evidence_packs") as batch:
        batch.drop_column("proof_stage_run_id")
