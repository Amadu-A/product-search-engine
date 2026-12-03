# app/application/source_ports.py
"""Контракт проверки и разбора прайсов без обращения к основному каталогу."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

from app.domain.catalog import CatalogError


class SourceAccessError(CatalogError):
    """Сообщает о недоступности опубликованного прайса."""


class SourceFormatError(CatalogError):
    """Сообщает, почему файл нельзя принять как версию каталога."""


@dataclass
class SourcePriceList:
    """Содержит все исходные размещения товаров и дерево одного прайса."""

    price_date: date
    rows: list[dict]
    groups: list[dict]
    statistics: dict
    issues: list[dict]
    version: str


@dataclass(frozen=True)
class SourceDownload:
    """Несёт адрес, валидаторы и результат условного получения Excel."""

    url: str
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    http_status: int = 200


class SourceAdapter(Protocol):
    """Разделяет скачивание и разбор, чтобы локальный файл проходил те же проверки."""

    name: str
    kind: str

    def download(
        self,
        publication_url: str,
        target: Path,
        found: Callable[[str], None],
        *,
        robots_exempt_hosts: frozenset[str] = frozenset(),
        previous: SourceDownload | None = None,
    ) -> SourceDownload:
        """Записывает файл и возвращает его сетевые реквизиты."""
        ...

    def parse(self, path: Path, checkpoint: Callable[[], None]) -> SourcePriceList:
        """Читает один прайс, вызывая проверку остановки между порциями."""
        ...
