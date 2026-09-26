"""txn image attachments

Revision ID: c2d8f4a6e9b1
Revises: a7c4e9f1b2d3
Create Date: 2026-09-26

Adds ``txn_attachments`` (1-3 optional images per transaction). Image bytes
live on the local filesystem (``settings.ATTACHMENT_DIR``, outside the repo);
the table holds metadata only — clients see attachment ids, never paths.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c2d8f4a6e9b1"
down_revision = "a7c4e9f1b2d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "txn_attachments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("txn_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("storage_key", sa.String(length=64), nullable=False),
        sa.Column("orig_filename", sa.String(length=255), nullable=True),
        sa.Column("mime", sa.String(length=20), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["txn_id"], ["transactions.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("txn_id", "sort_order", name="uq_txn_attachment_slot"),
    )
    op.create_index("ix_txn_attachments_id", "txn_attachments", ["id"])
    op.create_index("ix_txn_attachments_txn_id", "txn_attachments", ["txn_id"])
    op.create_index("ix_txn_attachments_user_id", "txn_attachments", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_txn_attachments_user_id", table_name="txn_attachments")
    op.drop_index("ix_txn_attachments_txn_id", table_name="txn_attachments")
    op.drop_index("ix_txn_attachments_id", table_name="txn_attachments")
    op.drop_table("txn_attachments")
