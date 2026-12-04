"""god flag on users + per-session perspective

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("is_god", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("auth_sessions", sa.Column("view_as", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("auth_sessions", "view_as")
    op.drop_column("users", "is_god")
