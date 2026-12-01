# migrations/versions/0008_category_search.py
"""Индексирует русскоязычные названия категорий и подтверждённые синонимы."""

from alembic import op

revision = "0008_category_search"
down_revision = "0007_ksr_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет поисковые индексы, сохраняя дерево и назначения."""
    op.execute("""CREATE INDEX ix_categories_lexical ON categories
        USING gin(to_tsvector('russian',name)) WHERE is_active""")
    op.execute("""CREATE INDEX ix_category_aliases_lexical ON category_aliases
        USING gin(to_tsvector('russian',alias)) WHERE status='approved'""")
    op.execute("""CREATE INDEX ix_item_inference_events ON ingest_job_events(item_id,event_id DESC)
        WHERE type='item.inference'""")


def downgrade() -> None:
    """Удаляет только производные поисковые индексы."""
    op.drop_index("ix_category_aliases_lexical", table_name="category_aliases")
    op.drop_index("ix_categories_lexical", table_name="categories")
    op.drop_index("ix_item_inference_events", table_name="ingest_job_events")
