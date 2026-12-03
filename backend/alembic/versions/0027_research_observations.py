"""Actual recommendation exposure and actions, separate from background generation."""
from alembic import op
revision = "0027"
down_revision = "0026"
branch_labels = depends_on = None

def upgrade():
    from app.models import ResearchObservation
    ResearchObservation.__table__.create(op.get_bind(), checkfirst=True)

def downgrade():
    op.drop_table("research_observations")
