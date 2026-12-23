"""Run·dere — a booking's identity is per owner (D-270).

`item_keys.key` was unique across the server, so when two people captured the
same booking only the first one's item held its keys. It is now unique per item,
and the resolver matches within one owner's items.

Items left without their own key get their primary one back, on the owner's
earliest item with it (the one later captures chain onto). The weaker alternate
keys come back when an item is resolved again.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0064
Revises: 0063
"""
import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

TABLE = "item_keys"
_OLD = "uq_item_keys_key"
_NEW = "uq_item_keys_item_key"


def _uniques() -> set:
    return {u["name"] for u in sa.inspect(op.get_bind()).get_unique_constraints(TABLE)}


def _indexes() -> set:
    return {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    if _OLD in _uniques():
        with op.batch_alter_table(TABLE) as batch:      # SQLite rebuilds the table
            batch.drop_constraint(_OLD, type_="unique")
    if _NEW not in _indexes():
        op.create_index(_NEW, TABLE, ["item_id", "key"], unique=True)
    op.execute("""
        INSERT INTO item_keys (item_id, key, kind)
        SELECT i.id, i.canonical_key, 'primary' FROM travel_items i
        WHERE i.canonical_key IS NOT NULL AND i.owner_id IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM item_keys k JOIN travel_items o ON o.id = k.item_id
            WHERE k.key = i.canonical_key AND o.owner_id = i.owner_id)
          AND NOT EXISTS (
            SELECT 1 FROM travel_items e
            WHERE e.owner_id = i.owner_id AND e.canonical_key = i.canonical_key
              AND (e.created_at < i.created_at
                   OR (e.created_at = i.created_at AND e.id < i.id)))""")


def downgrade() -> None:
    # One row per key again: the oldest keeps it, as before.
    op.execute("DELETE FROM item_keys WHERE id NOT IN "
               "(SELECT keep FROM (SELECT MIN(id) AS keep FROM item_keys GROUP BY key) t)")
    op.drop_index(_NEW, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.create_unique_constraint(_OLD, ["key"])
