# migrations/versions/0011_source_intake.py
"""Хранит политику HTTP и происхождение принятого прайса."""

from alembic import op

revision = "0011_source_intake"
down_revision = "0010_source_catalogs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет настройки и реквизиты, сохраняя ранее принятые версии."""
    op.execute("""
    ALTER TABLE sources ADD COLUMN respect_robots_txt boolean NOT NULL DEFAULT true;
    ALTER TABLE source_catalog_snapshots ADD COLUMN acquisition text NOT NULL DEFAULT 'automatic'
        CHECK (acquisition IN ('automatic', 'manual'));
    ALTER TABLE source_catalog_snapshots ADD COLUMN etag text;
    ALTER TABLE source_catalog_snapshots ADD COLUMN last_modified text;
    ALTER TABLE source_catalog_snapshots ADD COLUMN validator_url text;
    ALTER TABLE source_catalog_snapshots ALTER COLUMN download_url DROP NOT NULL;
    CREATE INDEX ix_source_snapshot_price_date
        ON source_catalog_snapshots (source_id, price_date DESC, downloaded_at DESC, id DESC);
    """)


def downgrade() -> None:
    """Сохраняет историю ручных загрузок при несовместимом понижении схемы."""
    op.execute("""
    DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM source_catalog_snapshots WHERE acquisition = 'manual') THEN
            RAISE EXCEPTION 'Сначала перенесите историю вручную принятых прайсов';
        END IF;
    END $$;
    DROP INDEX ix_source_snapshot_price_date;
    ALTER TABLE source_catalog_snapshots ALTER COLUMN download_url SET NOT NULL;
    ALTER TABLE source_catalog_snapshots DROP COLUMN last_modified, DROP COLUMN etag,
        DROP COLUMN validator_url,
        DROP COLUMN acquisition;
    ALTER TABLE sources DROP COLUMN respect_robots_txt;
    """)
