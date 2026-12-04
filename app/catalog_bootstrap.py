# app/catalog_bootstrap.py
"""Composition root этапа 02 без создания параллельных сервисов inference."""

from app.application.catalog_import import CatalogImport
from app.application.source_groups import SourceGroups
from app.application.source_import import SourceImport
from app.application.source_publication import SourcePublication
from app.infrastructure.catalog_formats import CatalogFileParser
from app.infrastructure.catalog_store import CatalogStore
from app.infrastructure.category_index import CategoryIndex
from app.infrastructure.database import create_db_engine
from app.infrastructure.inference import SharedInference
from app.infrastructure.job_queue import JobQueue
from app.infrastructure.ksr import KsrDirectory
from app.infrastructure.sources.publication import PublicationStore
from app.infrastructure.sources.registry import source_adapters
from app.infrastructure.sources.store import SourceStore
from app.infrastructure.supplier_pages import SupplierPages
from app.settings import Settings


def build_catalog(settings: Settings | None = None, engine=None) -> CatalogImport:
    """Собирает те же use-case для CLI, HTTP и worker; engine заменяется только тестом."""
    settings = settings or Settings()
    store = CatalogStore(engine or create_db_engine(settings))
    inference = SharedInference(settings, vlm_slot=store.inference_slot)
    index = CategoryIndex(store, inference, settings)
    queue = JobQueue(settings)
    http = SupplierPages(settings)
    publications = PublicationStore()
    groups = SourceGroups(store, publications, index, inference, settings)
    return CatalogImport(
        store,
        CatalogFileParser(settings),
        inference,
        index,
        queue,
        settings,
        ksr=KsrDirectory(store, index, inference, settings),
        supplier=http,
        source_import=SourceImport(
            store,
            SourceStore(),
            source_adapters(http, settings),
            queue,
            settings,
            publication=SourcePublication(store, publications, groups),
        ),
    )
