"""Resource Master Management: employee profile fields, Designation Master + history, skill attributes.

Non-destructive and idempotent: adds columns/tables/indexes only. Existing resources get employment_status derived from
the existing `active` flag (True -> Active, False -> Inactive); no other values are invented.
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_resource_master"
down_revision = "0003_client_project_lifecycle"
branch_labels = None
depends_on = None

RESOURCE_COLUMNS = [
    sa.Column("first_name", sa.String(100)), sa.Column("last_name", sa.String(100)), sa.Column("email", sa.String(255)),
    sa.Column("contact_number", sa.String(40)), sa.Column("date_of_joining", sa.Date()), sa.Column("date_of_exit", sa.Date()),
    sa.Column("location", sa.String(120)), sa.Column("department", sa.String(120)), sa.Column("business_unit", sa.String(120)),
    sa.Column("employment_type", sa.String(40)),
    sa.Column("employment_status", sa.String(20), nullable=False, server_default="Active"),
    sa.Column("status_reason", sa.String(200)), sa.Column("status_effective_date", sa.Date()),
    sa.Column("designation_id", sa.Integer(), sa.ForeignKey("designations.id"), nullable=True),
    sa.Column("job_family", sa.String(60)), sa.Column("employee_category", sa.String(60)),
    sa.Column("total_experience_years", sa.Float()), sa.Column("relevant_experience_years", sa.Float()),
    sa.Column("certifications", sa.Text()), sa.Column("education", sa.Text()),
    sa.Column("reporting_manager_id", sa.Integer(), sa.ForeignKey("resources.id"), nullable=True),
    sa.Column("delivery_manager_id", sa.Integer(), sa.ForeignKey("resources.id"), nullable=True),
    sa.Column("resource_manager_id", sa.Integer(), sa.ForeignKey("resources.id"), nullable=True),
    sa.Column("comments", sa.Text()),
    sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime()), sa.Column("updated_at", sa.DateTime()),
]
SKILL_COLUMNS = [sa.Column("category", sa.String(30)), sa.Column("description", sa.Text()),
                 sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true())]
RESOURCE_SKILL_COLUMNS = [sa.Column("years_experience", sa.Float()), sa.Column("last_used", sa.Date()),
                          sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
                          sa.Column("certification", sa.String(200))]


def _insp():
    return sa.inspect(op.get_bind())


def _add(table, columns):
    have = {c["name"] for c in _insp().get_columns(table)}
    for col in columns:
        if col.name not in have:
            op.add_column(table, col)


def _index(table, name, cols, unique=False):
    if name not in {i["name"] for i in _insp().get_indexes(table)}:
        op.create_index(name, table, cols, unique=unique)


def upgrade():
    tables = set(_insp().get_table_names())
    if "designations" not in tables:
        op.create_table("designations",
                        sa.Column("id", sa.Integer(), primary_key=True),
                        sa.Column("name", sa.String(120), nullable=False, unique=True),
                        sa.Column("description", sa.Text()), sa.Column("job_family", sa.String(60)), sa.Column("level", sa.String(40)),
                        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
                        sa.Column("created_at", sa.DateTime()))
    _add("resources", RESOURCE_COLUMNS)
    if "resource_designation_history" not in tables:
        op.create_table("resource_designation_history",
                        sa.Column("id", sa.Integer(), primary_key=True),
                        sa.Column("resource_id", sa.Integer(), sa.ForeignKey("resources.id"), nullable=False),
                        sa.Column("designation_id", sa.Integer(), sa.ForeignKey("designations.id"), nullable=False),
                        sa.Column("effective_from", sa.Date(), nullable=False), sa.Column("effective_to", sa.Date()),
                        sa.Column("changed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True))
        op.create_index("ix_resource_designation_history_resource_id", "resource_designation_history", ["resource_id"])
    _add("skills", SKILL_COLUMNS)
    _add("resource_skills", RESOURCE_SKILL_COLUMNS)
    _index("resources", "uq_resources_email", ["email"], unique=True)
    _index("resources", "ix_resources_employment_status", ["employment_status"])
    _index("resources", "ix_resources_location", ["location"])
    _index("resources", "ix_resources_department", ["department"])
    _index("resources", "ix_resources_designation_id", ["designation_id"])
    op.execute(sa.text("UPDATE resources SET employment_status = CASE WHEN active THEN 'Active' ELSE 'Inactive' END "
                       "WHERE employment_status = 'Active' AND active IS NOT NULL AND NOT active"))
    op.execute(sa.text("UPDATE resources SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP), updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP)"))


def downgrade():
    for name in ("ix_resources_designation_id", "ix_resources_department", "ix_resources_location",
                 "ix_resources_employment_status", "uq_resources_email"):
        op.drop_index(name, table_name="resources")
    for col in reversed(RESOURCE_SKILL_COLUMNS):
        op.drop_column("resource_skills", col.name)
    for col in reversed(SKILL_COLUMNS):
        op.drop_column("skills", col.name)
    op.drop_table("resource_designation_history")
    for col in reversed(RESOURCE_COLUMNS):
        op.drop_column("resources", col.name)
    op.drop_table("designations")
