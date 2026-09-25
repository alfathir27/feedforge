"""Let the app role read the migration version, for /readyz.

Revision ID: 0005
Revises: 0004

alembic_version is created by the very first migration run, before 0002 set
the default privileges, so feedforge_app has no access to it. /readyz needs
SELECT only. It must never be able to change the recorded version.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("REVOKE ALL ON alembic_version FROM feedforge_app")
    op.execute("GRANT SELECT ON alembic_version TO feedforge_app")


def downgrade() -> None:
    op.execute("REVOKE ALL ON alembic_version FROM feedforge_app")
