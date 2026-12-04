# migrations/versions/0013_supplier_publication.py
"""Связывает публикацию с принятыми снимками и дополняет историю цен."""

from alembic import op

revision = "0013_supplier_publication"
down_revision = "0012_index_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет состояния, сохраняя существующие товары и наблюдения АИТИМ."""
    op.execute("""
    ALTER TABLE sources
        ADD COLUMN published_snapshot_id uuid REFERENCES source_catalog_snapshots(id),
        ADD COLUMN published_at timestamptz,
        ADD COLUMN publication_summary jsonb NOT NULL DEFAULT '{}',
        ADD COLUMN schedule_enabled boolean NOT NULL DEFAULT false,
        ADD COLUMN schedule_period text NOT NULL DEFAULT 'weekly'
            CHECK (schedule_period IN ('daily', 'weekly')),
        ADD COLUMN schedule_weekday smallint NOT NULL DEFAULT 3
            CHECK (schedule_weekday BETWEEN 0 AND 6),
        ADD COLUMN schedule_minute_utc smallint NOT NULL DEFAULT 300
            CHECK (schedule_minute_utc BETWEEN 0 AND 1439),
        ADD COLUMN schedule_next_at timestamptz;
    CREATE INDEX ix_sources_schedule ON sources(schedule_next_at)
        WHERE enabled AND schedule_enabled AND published_snapshot_id IS NOT NULL;

    ALTER TABLE offers
        ADD COLUMN supplier_snapshot_id uuid REFERENCES source_catalog_snapshots(id),
        ADD COLUMN supplier_normalized_id uuid REFERENCES normalized_records(id),
        ADD COLUMN supplier_jde text,
        ADD COLUMN supplier_article text,
        ADD COLUMN supplier_sku text;
    CREATE INDEX ix_offers_supplier_ens ON offers (lower(source_offer_key))
        WHERE supplier_normalized_id IS NOT NULL;
    CREATE INDEX ix_offers_supplier_jde ON offers (lower(supplier_jde))
        WHERE supplier_jde IS NOT NULL;
    CREATE INDEX ix_offers_source_jde ON offers (source_id, supplier_jde)
        WHERE supplier_jde IS NOT NULL;
    CREATE INDEX ix_offers_supplier_article ON offers (lower(supplier_article))
        WHERE supplier_article IS NOT NULL;
    CREATE INDEX ix_offers_supplier_sku ON offers (lower(supplier_sku))
        WHERE supplier_sku IS NOT NULL;
    CREATE INDEX ix_products_mpn ON products (normalized_mpn)
        WHERE status <> 'retired' AND normalized_mpn IS NOT NULL;

    ALTER TABLE price_observations
        ADD COLUMN supplier_snapshot_id uuid REFERENCES source_catalog_snapshots(id),
        ADD COLUMN amount_with_vat numeric(20,6) CHECK (amount_with_vat >= 0),
        ADD COLUMN amount_without_vat numeric(20,6) CHECK (amount_without_vat >= 0),
        ADD COLUMN price_status text CHECK (price_status IN ('numeric','on_request','missing')),
        DROP CONSTRAINT price_observations_offer_id_raw_record_id_key;
    CREATE UNIQUE INDEX ux_observations_archive ON price_observations(offer_id, raw_record_id)
        WHERE supplier_snapshot_id IS NULL;
    CREATE UNIQUE INDEX ux_observations_supplier
        ON price_observations(offer_id,supplier_snapshot_id)
        WHERE supplier_snapshot_id IS NOT NULL;
    ALTER TABLE price_history ALTER COLUMN currency DROP NOT NULL,
        ALTER COLUMN sale_unit DROP NOT NULL;

    CREATE TABLE source_publication_issues (
        snapshot_id uuid NOT NULL REFERENCES source_catalog_snapshots(id),
        ens_number text NOT NULL,
        status text NOT NULL CHECK (status IN ('review','conflict','error')),
        evidence jsonb NOT NULL,
        PRIMARY KEY (snapshot_id, ens_number)
    );
    ALTER TABLE taxonomy_index_state
        ADD COLUMN retired_collections text[] NOT NULL DEFAULT '{}';
    ALTER TABLE ingest_jobs ADD COLUMN preparation_pending boolean NOT NULL DEFAULT false;
    ALTER TABLE ingest_job_files ADD COLUMN prepared_rows integer NOT NULL DEFAULT 0
        CHECK (prepared_rows >= 0);
    """)


def downgrade() -> None:
    """Допускает возврат схемы до появления сведений, которые иначе были бы потеряны."""
    op.execute("""
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM sources
                   WHERE published_snapshot_id IS NOT NULL OR schedule_enabled)
           OR EXISTS (SELECT 1 FROM offers WHERE supplier_normalized_id IS NOT NULL)
           OR EXISTS (SELECT 1 FROM source_publication_issues)
           OR EXISTS (SELECT 1 FROM taxonomy_index_state WHERE cardinality(retired_collections)>0)
           OR EXISTS (SELECT 1 FROM ingest_jobs WHERE preparation_pending)
           OR EXISTS (SELECT 1 FROM price_observations WHERE supplier_snapshot_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Сначала сохраните данные публикации и завершите очистку индекса';
        END IF;
    END $$;
    ALTER TABLE ingest_jobs DROP COLUMN preparation_pending;
    ALTER TABLE ingest_job_files DROP COLUMN prepared_rows;
    ALTER TABLE taxonomy_index_state DROP COLUMN retired_collections;
    DROP TABLE source_publication_issues;
    ALTER TABLE price_history ALTER COLUMN currency SET NOT NULL,
        ALTER COLUMN sale_unit SET NOT NULL;
    DROP INDEX ux_observations_supplier, ux_observations_archive;
    ALTER TABLE price_observations
        DROP COLUMN supplier_snapshot_id, DROP COLUMN amount_with_vat,
        DROP COLUMN amount_without_vat, DROP COLUMN price_status,
        ADD UNIQUE (offer_id, raw_record_id);
    DROP INDEX ix_products_mpn, ix_offers_supplier_ens, ix_offers_supplier_jde,
        ix_offers_supplier_article, ix_offers_supplier_sku, ix_offers_source_jde,
        ix_sources_schedule;
    ALTER TABLE offers DROP COLUMN supplier_snapshot_id, DROP COLUMN supplier_normalized_id,
        DROP COLUMN supplier_jde, DROP COLUMN supplier_article, DROP COLUMN supplier_sku;
    ALTER TABLE sources DROP COLUMN published_snapshot_id, DROP COLUMN published_at,
        DROP COLUMN publication_summary, DROP COLUMN schedule_enabled, DROP COLUMN schedule_period,
        DROP COLUMN schedule_weekday, DROP COLUMN schedule_minute_utc, DROP COLUMN schedule_next_at;
    """)
