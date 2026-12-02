"""Assignment lifecycle, assignment dates, concurrency version, audit effective date/reason.

Non-destructive: only adds columns/indexes and swaps the (resource, project, role) unique constraint for a
partial unique index that applies to ACTIVE assignments only. Existing rows become lifecycle_status='Active',
version=1. Idempotent so it also works on databases created from the current models by 0001.
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_assignment_lifecycle"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None

RPA = "resource_project_assignments"
NEW_RPA_COLUMNS = [
    sa.Column("lifecycle_status", sa.String(20), nullable=False, server_default="Active"),
    sa.Column("start_date", sa.Date()),
    sa.Column("end_date", sa.Date()),
    sa.Column("comments", sa.Text()),
    sa.Column("release_date", sa.Date()),
    sa.Column("release_reason", sa.String(120)),
    sa.Column("released_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("released_at", sa.DateTime()),
    sa.Column("created_at", sa.DateTime()),
    sa.Column("updated_at", sa.DateTime()),
    sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
]
NEW_AUDIT_COLUMNS = [sa.Column("effective_date", sa.Date()), sa.Column("reason", sa.Text())]


def _columns(insp, table):
    return {c["name"] for c in insp.get_columns(table)}


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    have = _columns(insp, RPA)
    for col in NEW_RPA_COLUMNS:
        if col.name not in have:
            op.add_column(RPA, col)
    have = _columns(insp, "audit_logs")
    for col in NEW_AUDIT_COLUMNS:
        if col.name not in have:
            op.add_column("audit_logs", col)

    if "uq_assignment_resource_project_role" in {u["name"] for u in insp.get_unique_constraints(RPA)}:
        op.drop_constraint("uq_assignment_resource_project_role", RPA, type_="unique")
    indexes = {i["name"] for i in sa.inspect(bind).get_indexes(RPA)}
    if "ix_resource_project_assignments_lifecycle_status" not in indexes:
        op.create_index("ix_resource_project_assignments_lifecycle_status", RPA, ["lifecycle_status"])
    if "uq_active_assignment_resource_project_role" not in indexes:
        op.create_index("uq_active_assignment_resource_project_role", RPA, ["resource_id", "project_id", "role_name"], unique=True,
                        postgresql_where=sa.text("lifecycle_status = 'Active'"), sqlite_where=sa.text("lifecycle_status = 'Active'"))
    if "ix_audit_entity" not in {i["name"] for i in insp.get_indexes("audit_logs")}:
        op.create_index("ix_audit_entity", "audit_logs", ["entity_type", "entity_id"])
    op.execute(sa.text(f"UPDATE {RPA} SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP), updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP)"))


def downgrade():
    op.drop_index("ix_audit_entity", table_name="audit_logs")
    op.drop_index("uq_active_assignment_resource_project_role", table_name=RPA)
    op.drop_index("ix_resource_project_assignments_lifecycle_status", table_name=RPA)
    op.create_unique_constraint("uq_assignment_resource_project_role", RPA, ["resource_id", "project_id", "role_name"])
    for col in NEW_AUDIT_COLUMNS:
        op.drop_column("audit_logs", col.name)
    for col in reversed(NEW_RPA_COLUMNS):
        op.drop_column(RPA, col.name)
