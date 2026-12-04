# migrations/versions/0014_supplier_article_policy.py
"""Индексирует артикулы структурированных каталогов с сохранением разделителей."""

from alembic import op

revision = "0014_supplier_article_policy"
down_revision = "0013_supplier_publication"


def upgrade() -> None:
    """Добавляет единый ключ поиска для исходного артикула и известного MPN."""
    op.execute(r"""
        ALTER TABLE offers ADD COLUMN supplier_separate boolean NOT NULL DEFAULT false;
        CREATE FUNCTION supplier_article_key(value text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT CASE WHEN key IN ('', '-', '–', '—', 'нет', 'б/а', 'б/н', 'n/a', 'na',
                                     'n.a.', 'none', 'null', 'без артикула', 'не указан', '.')
                             OR key ~ '^[-.–—]+$' THEN NULL ELSE key END
            FROM (SELECT lower(btrim(regexp_replace(
                translate(normalize(value), chr(160) || chr(8239), '  '),
                '[[:space:]]+', ' ', 'g'))) AS key) s
        $$;
        CREATE INDEX ix_supplier_article_offers
            ON offers (supplier_article_key(supplier_article), product_id)
            WHERE supplier_article IS NOT NULL AND status <> 'retired';
        CREATE INDEX ix_supplier_article_products ON products (supplier_article_key(mpn), id)
            WHERE mpn IS NOT NULL AND status <> 'retired';
        CREATE INDEX ix_supplier_article_identifiers
            ON product_identifiers (supplier_article_key(raw_value), product_id)
            WHERE identifier_type = 'MPN' AND status = 'confirmed';
        CREATE INDEX ix_supplier_merge_match ON product_match_decisions(product_id);
        CREATE INDEX ix_supplier_merge_gaps ON taxonomy_gaps(product_id);
        CREATE INDEX ix_supplier_merge_reviews ON review_tasks(product_id);
        CREATE INDEX ix_supplier_merge_ksr_jobs ON ingest_ksr_items(product_id);
    """)


def downgrade() -> None:
    """Убирает только поисковые индексы и их вычисляемый ключ."""
    op.execute("""
        DROP INDEX ix_supplier_article_identifiers, ix_supplier_article_products,
            ix_supplier_article_offers;
        DROP INDEX ix_supplier_merge_match, ix_supplier_merge_gaps, ix_supplier_merge_reviews,
            ix_supplier_merge_ksr_jobs;
        ALTER TABLE offers DROP COLUMN supplier_separate;
        DROP FUNCTION supplier_article_key(text);
    """)
