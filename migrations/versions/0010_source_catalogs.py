# migrations/versions/0010_source_catalogs.py
"""Добавляет настройки поставщиков и неизменяемый состав принятых выгрузок."""

from alembic import op

revision = "0010_source_catalogs"
down_revision = "0009_supplier_enrichment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Расширяет реестр и подключает получение прайса к имеющейся очереди."""
    op.execute("""
    ALTER TABLE sources ADD COLUMN source_key text UNIQUE
        CHECK(source_key ~ '^[a-z][a-z0-9_-]{0,79}$');
    ALTER TABLE sources ADD COLUMN publication_url text;
    ALTER TABLE sources ADD COLUMN adapter_key text;
    INSERT INTO sources(id, source_key, name, kind, base_url, publication_url, adapter_key,
                        access_policy, enabled)
    VALUES (gen_random_uuid(), 'santech', 'Сантехкомплект', 'price_file',
            'https://www.santech.ru/', 'https://www.santech.ru/catalog/brandcatalogs/',
            'santech', 'unverified', true);
    ALTER TABLE ingest_jobs DROP CONSTRAINT ingest_jobs_operation_check;
    ALTER TABLE ingest_jobs ADD CHECK(operation IN ('import','reclassify','ksr','source'));
    ALTER TABLE ingest_jobs ADD COLUMN supplier_run_id uuid UNIQUE REFERENCES source_runs(id);
    CREATE TABLE source_catalog_snapshots (
        id uuid PRIMARY KEY,
        source_id uuid NOT NULL REFERENCES sources(id),
        run_id uuid NOT NULL UNIQUE REFERENCES source_runs(id),
        content_sha256 char(64) NOT NULL,
        file_size bigint NOT NULL CHECK(file_size > 0),
        file_name text,
        price_date date NOT NULL,
        downloaded_at timestamptz NOT NULL,
        parser_version text NOT NULL,
        publication_url text NOT NULL,
        download_url text NOT NULL,
        statistics jsonb NOT NULL,
        groups jsonb NOT NULL,
        UNIQUE(source_id, content_sha256)
    );
    CREATE TABLE source_catalog_rows (
        snapshot_id uuid NOT NULL REFERENCES source_catalog_snapshots(id),
        sheet_name text NOT NULL,
        row_number integer NOT NULL CHECK(row_number > 0),
        ens_number text NOT NULL,
        jde_number text,
        category_path jsonb NOT NULL,
        is_primary boolean NOT NULL,
        normalized_id uuid NOT NULL REFERENCES normalized_records(id),
        PRIMARY KEY(snapshot_id, sheet_name, row_number)
    );
    CREATE UNIQUE INDEX ux_source_snapshot_ens ON source_catalog_rows(snapshot_id, ens_number)
      WHERE is_primary;
    CREATE INDEX ix_source_snapshot_ens ON source_catalog_rows(snapshot_id, ens_number);
    CREATE INDEX ix_source_snapshot_jde ON source_catalog_rows(snapshot_id, jde_number);
    """)


def downgrade() -> None:
    """Блокирует потерю принятой истории при понижении версии модуля."""
    op.execute("""
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM ingest_jobs WHERE operation = 'source')
          OR EXISTS (SELECT 1 FROM sources WHERE source_key <> 'santech') THEN
            RAISE EXCEPTION 'Сначала перенесите историю заданий поставщиков';
        END IF;
    END $$;
    DROP TABLE source_catalog_rows;
    DROP TABLE source_catalog_snapshots;
    ALTER TABLE ingest_jobs DROP COLUMN supplier_run_id;
    ALTER TABLE ingest_jobs DROP CONSTRAINT ingest_jobs_operation_check;
    ALTER TABLE ingest_jobs ADD CHECK(operation IN ('import','reclassify','ksr'));
    DELETE FROM sources WHERE source_key = 'santech';
    ALTER TABLE sources
        DROP COLUMN adapter_key, DROP COLUMN publication_url, DROP COLUMN source_key;
    """)
