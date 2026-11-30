"""v4: Order together (06 §A v4).

* `groups`: one shared cart behind an unguessable link (`code`, 128 bits of `token_urlsafe(16)`).
  `open` until the host checks out (`checked_out`, `order_id` set); `revoked_at` = Stop sharing.
  Expiry is never stored: it is read from `last_change_at` / `created_at` (open) or the order's
  closing time (checked out).
* `group_members`: everyone who joined with a name. A browser is known by its `pl_grp` cookie
  (a random token; only its SHA-256 is kept, like `sessions`).
* `group_items`: one row per (group, member, dish); adds are one `insert … on conflict do update`.
* `group_events`: the change log (item added / qty / removed, menu changes, checkout, revoke).
* `orders.group_id`, `order_items.member_name`: the order a group became, and who added each line.

Only additive: v3 code ignores the new tables and nullable columns.

Revision ID: 0012_groups
Revises: 0011_seed_history
"""

from alembic import op

revision = "0012_groups"
down_revision = "0011_seed_history"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    create table groups (
      id uuid primary key,
      code text not null unique,
      host_user_id uuid not null references users(id) on delete cascade,
      restaurant_id uuid not null references restaurants(id) on delete cascade,
      address_line text not null,
      drop_loc geography(Point, 4326) not null,
      status text not null default 'open' check (status in ('open', 'checked_out')),
      order_id uuid references orders(id) on delete set null,
      created_at timestamptz not null,
      last_change_at timestamptz not null,
      revoked_at timestamptz
    )
    """,
    "create index groups_restaurant_open on groups (restaurant_id) where status = 'open'",
    """
    create table group_members (
      id uuid primary key,
      group_id uuid not null references groups(id) on delete cascade,
      name text not null,
      token_hash text not null,
      created_at timestamptz not null,
      unique (group_id, token_hash)
    )
    """,
    "create unique index group_members_name on group_members (group_id, lower(name))",
    """
    create table group_items (
      id uuid primary key,
      group_id uuid not null references groups(id) on delete cascade,
      member_id uuid not null references group_members(id) on delete cascade,
      menu_item_id uuid not null references menu_items(id) on delete cascade,
      qty integer not null,
      created_at timestamptz not null,
      unique (group_id, member_id, menu_item_id)
    )
    """,
    """
    create table group_events (
      seq bigserial primary key,
      group_id uuid not null references groups(id) on delete cascade,
      kind text not null,
      payload jsonb not null default '{}',
      at timestamptz not null
    )
    """,
    "create index group_events_group on group_events (group_id, seq)",
    "alter table orders add column group_id uuid references groups(id) on delete set null",
    "alter table order_items add column member_name text",
]

DOWNGRADE = [
    "alter table order_items drop column if exists member_name",
    "alter table orders drop column if exists group_id",
    "drop table if exists group_events",
    "drop table if exists group_items",
    "drop table if exists group_members",
    "drop table if exists groups",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
