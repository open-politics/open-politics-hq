"""A run's trail: the models it read with before the one it reads with now.

Hand-written. A long-lived run outlives the model it started on — the endpoint
serves another, a better one arrives — so the model a run reads with can be
changed (``annotation/plan.read_with``), and what it replaces is kept:

- ``annotationrun.trail``: every earlier reading, oldest first, as
  ``{provider, model, until, by}``. The reading in effect stays the pin in
  ``configuration``. Empty for every run that never changed, which is every
  run today.

Revision ID: e4_run_trail
Revises: e3_schema_drafts
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e4_run_trail"
down_revision = "e3_schema_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("annotationrun", sa.Column(
        "trail", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))


def downgrade() -> None:
    op.drop_column("annotationrun", "trail")
