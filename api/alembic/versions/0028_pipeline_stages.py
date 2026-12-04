"""Customisable pipeline stages stored on clinic_settings

Revision ID: 0028_pipeline_stages
Revises: 0027_doctor_scheduling
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0028_pipeline_stages"
down_revision = "0027_doctor_scheduling"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("clinic_settings", sa.Column("pipeline_stages", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("clinic_settings", "pipeline_stages")
