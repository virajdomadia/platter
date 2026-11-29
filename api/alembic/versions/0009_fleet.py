"""v3 3.0: batching, measured ETA, LISTEN / NOTIFY (06 §A v3).

* `orders.stack_seq`: 1 or 2 while two orders from one kitchen ride with one rider (drop order),
  null otherwise. The partner is the rider's other active order with a `stack_seq`.
* `rider_legs.stops`: where earlier doors sit along a leg ([{at_m}]); stop 2's customer is shown
  only the route after stop 1's door.
* `restaurants.prep_avg_s / prep_sd_s`: the average ± SD of the kitchen's last 20 accepted → ready,
  refreshed on every `ready` (null until it has 3: the declared `prep_min` stands in).
* `riders.median_speed_mps`: the median speed of the rider's own last 10 drops (null until one).
* `eta_log`: the promise made at `accepted` and at `picked_up`, and `actual_s` once delivered.
* `notify_platter()`: every new event and every rider fix sends `pg_notify('platter', …)`. It only
  wakes the stream loops, which still read `order_events` by seq (the durable log).

Revision ID: 0009_fleet
Revises: 0008_money
"""

from alembic import op

revision = "0009_fleet"
down_revision = "0008_money"
branch_labels = None
depends_on = None

UPGRADE = [
    "alter table orders add column stack_seq smallint check (stack_seq in (1, 2))",
    "alter table rider_legs add column stops jsonb not null default '[]'",
    "alter table restaurants add column prep_avg_s integer, add column prep_sd_s integer",
    "alter table riders add column median_speed_mps numeric(5, 2)",
    """
    create table eta_log (
      id bigserial primary key,
      order_id uuid not null references orders(id) on delete cascade,
      phase text not null check (phase in ('accepted', 'picked_up')),
      predicted_s integer not null check (predicted_s >= 0),
      low_s integer not null,
      high_s integer not null,
      at timestamptz not null,
      actual_s integer,
      unique (order_id, phase),
      check (low_s <= predicted_s and predicted_s <= high_s)
    )
    """,
    "create index orders_ready_idx on orders (restaurant_id, ready_at desc)"
    " where ready_at is not null",
    """
    create function notify_platter() returns trigger language plpgsql as $$
    begin
      if tg_table_name = 'order_events' then
        perform pg_notify('platter', 'e:' || new.order_id);
      else
        perform pg_notify('platter', 'p:' || new.rider_id);
      end if;
      return null;
    end
    $$
    """,
    "create trigger order_events_notify after insert on order_events"
    " for each row execute function notify_platter()",
    "create trigger rider_positions_notify after insert or update on rider_positions"
    " for each row execute function notify_platter()",
]

DOWNGRADE = [
    "drop trigger if exists rider_positions_notify on rider_positions",
    "drop trigger if exists order_events_notify on order_events",
    "drop function if exists notify_platter()",
    "drop index if exists orders_ready_idx",
    "drop table if exists eta_log",
    "alter table riders drop column if exists median_speed_mps",
    "alter table restaurants drop column if exists prep_avg_s, drop column if exists prep_sd_s",
    "alter table rider_legs drop column if exists stops",
    "alter table orders drop column if exists stack_seq",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
