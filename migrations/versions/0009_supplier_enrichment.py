# migrations/versions/0009_supplier_enrichment.py
"""Хранит наблюдения сайта отдельно от исходных строк и цен."""

from alembic import op

revision = "0009_supplier_enrichment"
down_revision = "0008_category_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет историю паспортных данных, не обновляя существующие записи."""
    op.execute("""CREATE TABLE supplier_enrichments (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        raw_record_id uuid NOT NULL REFERENCES raw_records(id),
        source_url text NOT NULL,
        fetched_at timestamptz NOT NULL DEFAULT now(),
        status text NOT NULL
            CHECK (status IN ('product','group','ambiguous','blocked','unavailable')),
        method text,
        content_sha256 text,
        facts jsonb NOT NULL DEFAULT '{}'::jsonb,
        reason text
    )""")
    op.execute("""CREATE INDEX ix_supplier_enrichments_recent ON supplier_enrichments
        (raw_record_id, fetched_at DESC)""")


def downgrade() -> None:
    """Удаляет только таблицу наблюдений поставщика."""
    op.drop_table("supplier_enrichments")
