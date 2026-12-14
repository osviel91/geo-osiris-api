"""Add batch-level approval and execution for multiple imports.

Revision ID: 20261214_01
Revises: 20261212_01
Create Date: 2026-12-14 00:00:00
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261214_01"
down_revision: str | None = "20261212_01"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_approval_batches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("requested_status", sa.String(length=20), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("requester", sa.String(length=100), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "state", sa.String(length=20), server_default="pending", nullable=False
        ),
        sa.Column("approver", sa.String(length=100)),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("rejection_reason", sa.Text()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("executor", sa.String(length=100)),
        sa.Column("executed_at", sa.DateTime(timezone=True)),
        sa.Column("failure_reason", sa.Text()),
        sa.CheckConstraint(
            "requested_status IN ('draft', 'published')",
            name="import_approval_batches_requested_status_check",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'expired', "
            "'stale', 'executed', 'failed')",
            name="import_approval_batches_state_check",
        ),
    )
    op.create_table(
        "import_approval_batch_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "batch_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("import_approval_batches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "import_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("imports.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("manifest_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("summary", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint(
            "batch_id", "import_id", name="import_approval_batch_item_one_import"
        ),
    )
    op.add_column(
        "imports",
        sa.Column("manifest_fingerprint", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "import_approval_batch_items_batch_id",
        "import_approval_batch_items",
        ["batch_id"],
    )
    op.create_index(
        "import_approval_batch_items_import_id",
        "import_approval_batch_items",
        ["import_id"],
    )


def downgrade() -> None:
    op.drop_table("import_approval_batch_items")
    op.drop_table("import_approval_batches")
    op.drop_column("imports", "manifest_fingerprint")
