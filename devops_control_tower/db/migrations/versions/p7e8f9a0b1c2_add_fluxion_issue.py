"""Add fluxion_issue to tasks and runs

The Fluxion issue an attempt is for (DEVOPS-CON-6). Existing rows stay NULL:
their CWOM issues remain as internal containers and are not matched to Fluxion
issues after the fact.

Revision ID: p7e8f9a0b1c2
Revises: o6d7e8f9a0b1
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = "p7e8f9a0b1c2"
down_revision = "o6d7e8f9a0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("tasks", "cwom_runs"):
        op.add_column(table, sa.Column("fluxion_issue", sa.String(64), nullable=True))
        op.create_index(f"ix_{table}_fluxion_issue", table, ["fluxion_issue"])


def downgrade() -> None:
    for table in ("cwom_runs", "tasks"):
        op.drop_index(f"ix_{table}_fluxion_issue", table_name=table)
        with op.batch_alter_table(table) as batch:
            batch.drop_column("fluxion_issue")
