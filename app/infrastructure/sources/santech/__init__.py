# app/infrastructure/sources/santech/__init__.py
"""Адаптер публичных Excel-прайсов Сантехкомплекта."""

from app.infrastructure.sources.santech.downloader import SantechDownloader
from app.infrastructure.sources.santech.parser import SantechParser


class SantechAdapter:
    """Собирает получение и разбор одного семейства прайсов."""

    name = "Сантехкомплект"
    kind = "price_file"

    def __init__(self, http, settings):
        """Переиспользует общий сетевой клиент и пределы файлов."""
        self.download = SantechDownloader(http, settings.upload_max_bytes).download
        self.parse = SantechParser(settings).parse
