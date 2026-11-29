"""Review 2026-11-29 (v3): `orders.is_seed` marks the seeded history. Measured prep counts real
orders and the seeded history only: a demo board tapped through in seconds, or a staged demo
order, never moves the prep time quoted to real customers.

Revision ID: 0011_seed_history
Revises: 0010_rider_ops
"""

from alembic import op

revision = "0011_seed_history"
down_revision = "0010_rider_ops"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("alter table orders add column is_seed boolean not null default false")


def downgrade() -> None:
    op.execute("alter table orders drop column if exists is_seed")
