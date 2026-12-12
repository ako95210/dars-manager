"""Add durable studio batches, execution steps and accepted quotes."""

from alembic import op
from backend.app.studio_models import StudioBatch, StudioRow, StudioStep, StudioQuote

revision = "20261130_0015"
down_revision = "20260930_0014"
branch_labels = None
depends_on = None


def upgrade():
    for model in (StudioBatch, StudioRow, StudioStep, StudioQuote):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in (StudioQuote, StudioStep, StudioRow, StudioBatch):
        model.__table__.drop(op.get_bind(), checkfirst=True)
