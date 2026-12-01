# migrations/versions/0007_ksr_catalog.py
"""Добавляет справочник КСР и checkpoints без перестройки существующего дерева."""

from alembic import op

revision = "0007_ksr_catalog"
down_revision = "0006_identity_physical_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создаёт только новые связи и служебные поля каталога."""
    op.execute("""
    CREATE TABLE ksr_versions (
        id uuid PRIMARY KEY, sha256 text NOT NULL UNIQUE, filename text NOT NULL,
        exported_at timestamptz NOT NULL, counts jsonb NOT NULL,
        collection text, embedding_revision text, active boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE UNIQUE INDEX uq_ksr_active ON ksr_versions(active) WHERE active;
    CREATE TABLE ksr_nodes (
        version_id uuid NOT NULL REFERENCES ksr_versions(id), code text NOT NULL,
        parent_code text, name text NOT NULL, kind text NOT NULL, path text NOT NULL,
        sheet text NOT NULL, row_number integer NOT NULL,
        PRIMARY KEY(version_id, code),
        FOREIGN KEY(version_id, parent_code) REFERENCES ksr_nodes(version_id, code),
        CHECK(kind IN ('book','part','section','group'))
    );
    CREATE INDEX ix_ksr_nodes_search ON ksr_nodes USING gin(to_tsvector('russian', path));
    CREATE TABLE ksr_resources (
        version_id uuid NOT NULL REFERENCES ksr_versions(id), code text NOT NULL,
        short_code text NOT NULL, group_code text NOT NULL, name text NOT NULL, unit text,
        sheet text NOT NULL, row_number integer NOT NULL,
        PRIMARY KEY(version_id, code),
        FOREIGN KEY(version_id, group_code) REFERENCES ksr_nodes(version_id, code)
    );
    CREATE INDEX ix_ksr_resources_group ON ksr_resources(version_id, group_code, short_code);
    CREATE INDEX ix_ksr_resources_short ON ksr_resources(version_id, short_code);
    CREATE INDEX ix_ksr_resources_search ON ksr_resources USING gin(to_tsvector('russian', name));
    CREATE TABLE product_resource_matches (
        id uuid PRIMARY KEY, product_id uuid NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
        directory_type text NOT NULL DEFAULT 'ksr',
        version_id uuid NOT NULL REFERENCES ksr_versions(id),
        group_code text, resource_code text, reason text NOT NULL, origin text NOT NULL,
        status text NOT NULL CHECK(status IN ('matched','not_found','conflict')),
        evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(product_id, directory_type, version_id),
        FOREIGN KEY(version_id, group_code) REFERENCES ksr_nodes(version_id, code),
        FOREIGN KEY(version_id, resource_code) REFERENCES ksr_resources(version_id, code)
    );
    CREATE INDEX ix_product_resource_code ON product_resource_matches(version_id, resource_code);
    CREATE INDEX ix_product_resource_group ON product_resource_matches(version_id, group_code);
    CREATE TABLE category_origins (
        id uuid PRIMARY KEY, category_id uuid NOT NULL UNIQUE REFERENCES categories(id),
        origin text NOT NULL, reason text NOT NULL, product_type text, model_revision text,
        version_id uuid REFERENCES ksr_versions(id), ksr_code text,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY(version_id, ksr_code) REFERENCES ksr_nodes(version_id, code)
    );
    ALTER TABLE ingest_jobs ADD COLUMN operation text NOT NULL DEFAULT 'import'
        CHECK(operation IN ('import','reclassify','ksr'));
    ALTER TABLE ingest_jobs ADD COLUMN operation_total integer;
    ALTER TABLE ingest_jobs ADD COLUMN operation_started_at timestamptz;
    CREATE TABLE ingest_ksr_items (
        id uuid PRIMARY KEY, job_id uuid NOT NULL REFERENCES ingest_jobs(id),
        product_id uuid NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        version_id uuid NOT NULL REFERENCES ksr_versions(id),
        status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done','error')),
        error text, UNIQUE(job_id, product_id)
    );
    CREATE INDEX ix_ingest_ksr_pending ON ingest_ksr_items(job_id, status, id);
    ALTER TABLE category_change_sets DROP CONSTRAINT category_change_sets_action_check;
    ALTER TABLE category_change_sets ADD CONSTRAINT category_change_sets_action_check
        CHECK(action IN ('keep','remove_child','remove_parent_reparent','merge','deactivate',
                         'rename','move'));
    """)


def downgrade() -> None:
    """Защищает накопленные сметные соответствия от неявного удаления."""
    raise RuntimeError("Откат КСР требует отдельного переноса нормативных связей")
