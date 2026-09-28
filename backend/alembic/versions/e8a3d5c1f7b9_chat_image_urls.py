"""chat image urls

Revision ID: e8a3d5c1f7b9
Revises: d4b7c2e8f1a5
Create Date: 2026-09-28

Adds ``chat_messages.image_url`` so user messages that carried an image keep
a browser-servable reference (/api/v1/upload/<uuid>.<ext>) across reloads —
chat history can render thumbnails again instead of losing the image.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "e8a3d5c1f7b9"
down_revision = "d4b7c2e8f1a5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_messages", sa.Column("image_url", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_messages", "image_url")
