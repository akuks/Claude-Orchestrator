"""Project builds from a saved workflow: the picked workflow's id, and a copy of its name, stages and budget.

Revision ID: 0029
Revises: 0028
"""
from alembic import op
import sqlalchemy as sa

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

_NEW = ("source_workflow_id", "source_name", "source_stages", "source_budget_usd")


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    have = _columns("project_builds")
    with op.batch_alter_table("project_builds") as b:
        # Display only, no foreign key: deleting the saved workflow stays allowed (the build keeps its copy).
        if "source_workflow_id" not in have:
            b.add_column(sa.Column("source_workflow_id", sa.String(32), nullable=True))
        if "source_name" not in have:
            b.add_column(sa.Column("source_name", sa.String(200), nullable=True))
        if "source_stages" not in have:
            b.add_column(sa.Column("source_stages", sa.JSON(), nullable=True))
        if "source_budget_usd" not in have:
            b.add_column(sa.Column("source_budget_usd", sa.Float(), nullable=True))


def downgrade() -> None:
    have = _columns("project_builds")
    with op.batch_alter_table("project_builds") as b:
        for name in _NEW:
            if name in have:
                b.drop_column(name)
