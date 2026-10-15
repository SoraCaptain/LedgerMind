"""users.avatar

Revision ID: c5e9a2f7d4b1
Revises: 62dc40a7ddac
Create Date: 2026-10-15

Adds ``users.avatar`` (URL path of the uploaded image, served by
/api/v1/upload/<name>) so the profile dialog can set a real avatar;
NULL falls back to the letter avatar.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "c5e9a2f7d4b1"
down_revision = "62dc40a7ddac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("avatar", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "avatar")
