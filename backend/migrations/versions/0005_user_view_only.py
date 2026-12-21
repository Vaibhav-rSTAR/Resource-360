"""View-only user accounts: users.view_only (default false).

A view-only user sees the whole organization and can change nothing, whatever the role (app.core.security.is_view_only).
Non-destructive and idempotent: adds one column; existing users stay editors (false).
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_user_view_only"
down_revision = "0004_resource_master"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}
    if "view_only" not in columns:
        op.add_column("users", sa.Column("view_only", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("users", "view_only")
