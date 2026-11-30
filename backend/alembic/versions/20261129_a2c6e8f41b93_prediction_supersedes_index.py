"""prediction supersedes index

Revision ID: a2c6e8f41b93
Revises: f3a9c1d7b250
Create Date: 2026-11-29 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a2c6e8f41b93"
down_revision: str | None = "f3a9c1d7b250"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_predictions_supersedes", "predictions", ["supersedes_prediction_id"])


def downgrade() -> None:
    op.drop_index("ix_predictions_supersedes", table_name="predictions")
