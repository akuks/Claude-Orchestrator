"""Project builds (phase 9a): project_builds (an idea carried through milestones, one workflow run each) and
workflows.build_id (a build's own hidden workflow row).

Revision ID: 0027
Revises: 0026
"""
from alembic import op
import sqlalchemy as sa

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "build_id" not in _columns("workflows"):
        with op.batch_alter_table("workflows") as b:
            b.add_column(sa.Column("build_id", sa.String(32), nullable=True))
    if "project_builds" in _tables():
        return
    op.create_table(
        "project_builds",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(32), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", sa.String(32), nullable=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="planning"),
        sa.Column("stop_mode", sa.String(16), nullable=False, server_default="milestone"),
        sa.Column("template", sa.String(16), nullable=False, server_default="planned"),
        sa.Column("test_command", sa.String(500), nullable=False, server_default=""),
        sa.Column("started_empty", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("budget_usd", sa.Float(), nullable=True),
        sa.Column("spent_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("plan_task_id", sa.String(32), nullable=True),
        sa.Column("plan_raw", sa.Text(), nullable=True),
        sa.Column("milestones", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("current", sa.Integer(), nullable=False, server_default="-1"),
        sa.Column("final_task_id", sa.String(32), nullable=True),
        # Every planning and final review task the build ever started (spec ruling 10: spend is never lost).
        sa.Column("past_task_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("waiting_reason", sa.Text(), nullable=True),
        sa.Column("waiting_kind", sa.String(32), nullable=True),
        sa.Column("resume_status", sa.String(16), nullable=True),
        sa.Column("log", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_project_builds_project_id", "project_builds", ["project_id"])
    op.create_index("ix_project_builds_status", "project_builds", ["status"])


def downgrade() -> None:
    if "project_builds" in _tables():
        op.drop_index("ix_project_builds_status", table_name="project_builds")
        op.drop_index("ix_project_builds_project_id", table_name="project_builds")
        op.drop_table("project_builds")
    if "build_id" in _columns("workflows"):
        with op.batch_alter_table("workflows") as b:
            b.drop_column("build_id")
