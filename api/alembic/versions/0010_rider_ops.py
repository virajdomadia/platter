"""v3 3.1: rider web app hardening (06 §A v3).

* `rider_ops`: one row per `Idempotency-Key` on `POST /rider/orders/{id}/transition`, written in
  the transition's own transaction with the response it gave. The rider app's offline queue
  replays taps with their key; a key seen before gets the stored response, never a second
  transition or event.
* `rider_positions.source` / `rider_track.source`: `sim` (written by the server) or `pwa` (the
  rider web app). Clients may only send `pwa`.

Revision ID: 0010_rider_ops
Revises: 0009_fleet
"""

from alembic import op

revision = "0010_rider_ops"
down_revision = "0009_fleet"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    create table rider_ops (
      idempotency_key text primary key,
      rider_id uuid not null references riders(id) on delete cascade,
      order_id uuid not null references orders(id) on delete cascade,
      to_status text not null,
      response jsonb,
      created_at timestamptz not null
    )
    """,
    "alter table rider_positions add column source text not null default 'sim'"
    " check (source in ('sim', 'pwa'))",
    "alter table rider_track add column source text not null default 'sim'"
    " check (source in ('sim', 'pwa'))",
    # Every real rider so far is the PWA (sims never had a phone).
    "update rider_positions p set source = 'pwa' from riders r where r.id = p.rider_id"
    " and not r.is_sim",
    "update rider_track t set source = 'pwa' from riders r where r.id = t.rider_id"
    " and not r.is_sim",
]

DOWNGRADE = [
    "alter table rider_track drop column if exists source",
    "alter table rider_positions drop column if exists source",
    "drop table if exists rider_ops",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
