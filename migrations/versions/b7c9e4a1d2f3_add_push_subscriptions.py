"""add push subscriptions

Revision ID: b7c9e4a1d2f3
Revises: a114e984a5f2
Create Date: 2026-12-04
"""

from alembic import op
import sqlalchemy as sa


revision = "b7c9e4a1d2f3"
down_revision = "a114e984a5f2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("p256dh", sa.Text(), nullable=False),
        sa.Column("auth", sa.Text(), nullable=False),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("endpoint"),
    )


def downgrade():
    op.drop_table("push_subscriptions")
