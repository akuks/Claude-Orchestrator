"""Run hold: who paused a workflow run, and when.

Revision ID: 0028
Revises: 0027
"""
from alembic import op
import sqlalchemy as sa

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

_NEW = ("held_by_id", "held_by_name", "held_at")


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    have = _columns("workflow_runs")
    with op.batch_alter_table("workflow_runs") as b:
        if "held_by_id" not in have:
            b.add_column(sa.Column("held_by_id", sa.String(32), nullable=True))
        if "held_by_name" not in have:
            b.add_column(sa.Column("held_by_name", sa.String(200), nullable=True))
        if "held_at" not in have:
            b.add_column(sa.Column("held_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    have = _columns("workflow_runs")
    with op.batch_alter_table("workflow_runs") as b:
        for name in _NEW:
            if name in have:
                b.drop_column(name)
