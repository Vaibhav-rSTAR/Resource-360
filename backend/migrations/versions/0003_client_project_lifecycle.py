"""Client and Project master data + lifecycle (Create / Edit / Close).

Non-destructive and idempotent: only adds columns and unique indexes on the new code columns. Existing clients become
status 'Active', version 1; existing project statuses are untouched. Codes stay NULL for imported records (no invented
values). No DELETE capability is introduced.
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_client_project_lifecycle"
down_revision = "0002_assignment_lifecycle"
branch_labels = None
depends_on = None

CLIENT_COLUMNS = [
    sa.Column("code", sa.String(40)),
    sa.Column("description", sa.Text()),
    sa.Column("client_partner_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("account_manager_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("status", sa.String(20), nullable=False, server_default="Active"),
    sa.Column("start_date", sa.Date()),
    sa.Column("end_date", sa.Date()),
    sa.Column("comments", sa.Text()),
    sa.Column("closed_date", sa.Date()),
    sa.Column("close_reason", sa.String(120)),
    sa.Column("closed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("closed_at", sa.DateTime()),
    sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime()),
    sa.Column("updated_at", sa.DateTime()),
]
PROJECT_COLUMNS = [
    sa.Column("code", sa.String(40)),
    sa.Column("description", sa.Text()),
    sa.Column("project_manager_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("delivery_manager_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("project_type", sa.String(60)),
    sa.Column("billable_classification", sa.String(30)),
    sa.Column("sow_start_date", sa.Date()),
    sa.Column("sow_end_date", sa.Date()),
    sa.Column("comments", sa.Text()),
    sa.Column("closed_date", sa.Date()),
    sa.Column("close_reason", sa.String(120)),
    sa.Column("closed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
    sa.Column("closed_at", sa.DateTime()),
    sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime()),
    sa.Column("updated_at", sa.DateTime()),
]


def _add(table, columns):
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
    for col in columns:
        if col.name not in have:
            op.add_column(table, col)


def _index(table, name, cols, unique=False):
    if name not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}:
        op.create_index(name, table, cols, unique=unique)


def upgrade():
    _add("clients", CLIENT_COLUMNS)
    _add("projects", PROJECT_COLUMNS)
    _index("clients", "uq_clients_code", ["code"], unique=True)
    _index("projects", "uq_projects_code", ["code"], unique=True)
    _index("clients", "ix_clients_status", ["status"])
    for t in ("clients", "projects"):
        op.execute(sa.text(f"UPDATE {t} SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP), updated_at = COALESCE(updated_at, CURRENT_TIMESTAMP)"))


def downgrade():
    op.drop_index("ix_clients_status", table_name="clients")
    op.drop_index("uq_projects_code", table_name="projects")
    op.drop_index("uq_clients_code", table_name="clients")
    for col in reversed(PROJECT_COLUMNS):
        op.drop_column("projects", col.name)
    for col in reversed(CLIENT_COLUMNS):
        op.drop_column("clients", col.name)
