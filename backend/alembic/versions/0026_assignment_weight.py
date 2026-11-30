"""课程作业综合分的校准与时间外检验记录。"""
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade():
    from app.models import AssignmentFit
    AssignmentFit.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    op.drop_table("assignment_fits")
