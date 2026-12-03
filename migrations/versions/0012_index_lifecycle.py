# migrations/versions/0012_index_lifecycle.py
"""Сохраняет поколения индекса и упорядочивает видимость событий таксономии."""

from alembic import op

revision = "0012_index_lifecycle"
down_revision = "0011_source_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Дополняет состояние без смены alias и записи в Qdrant."""
    op.execute("""
    ALTER TABLE taxonomy_index_state
        ADD COLUMN previous_collection_name text,
        ADD COLUMN building_collection_name text,
        ADD COLUMN indexed_revision bigint;

    CREATE FUNCTION taxonomy_order_outbox() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM pg_advisory_xact_lock(hashtext('product_taxonomy_outbox_order'));
        RETURN NULL;
    END $$;
    CREATE TRIGGER taxonomy_outbox_insert_order
        BEFORE INSERT ON taxonomy_index_outbox
        FOR EACH STATEMENT EXECUTE FUNCTION taxonomy_order_outbox();
    """)


def downgrade() -> None:
    """Убирает только метаданные жизненного цикла; данные Qdrant остаются доступны."""
    op.execute("""
    DROP TRIGGER taxonomy_outbox_insert_order ON taxonomy_index_outbox;
    DROP FUNCTION taxonomy_order_outbox();
    ALTER TABLE taxonomy_index_state
        DROP COLUMN indexed_revision,
        DROP COLUMN building_collection_name,
        DROP COLUMN previous_collection_name;
    """)
