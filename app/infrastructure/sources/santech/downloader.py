# app/infrastructure/sources/santech/downloader.py
"""Находит однозначную ссылку прайса и передаёт скачивание защищённому клиенту."""

from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from lxml import etree, html

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.infrastructure.sources.santech.rules import LINK_TEXT, key
from app.infrastructure.supplier_pages import UnsafeSupplierAddress

EXCEL_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/octet-stream",
    "application/zip",
    "application/vnd.ms-excel",
}


def price_link(body: bytes, publication_url: str) -> str:
    """Выбирает единственный Excel по тексту ссылки и расширению её адреса."""
    try:
        document = html.document_fromstring(body, parser=html.HTMLParser(no_network=True))
    except etree.LxmlError as error:
        raise SourceFormatError("Страница публикации не содержит читаемого HTML") from error
    links = set()
    for anchor in document.xpath("//a[@href]"):
        if LINK_TEXT not in key(anchor.text_content()):
            continue
        address = supplier_url(urljoin(publication_url, anchor.get("href")))
        if address and unquote(urlsplit(address).path).lower().endswith(".xlsx"):
            links.add(address)
    if len(links) != 1:
        raise SourceFormatError(
            "Ссылка на прайс не найдена" if not links else "Найдены разные ссылки на прайс"
        )
    return links.pop()


class SantechDownloader:
    """Читает только страницу публикации и найденный файл. Политику задаёт общий HTTP-клиент."""

    def __init__(self, http, max_size: int):
        """Получает общий клиент и предел размера файла."""
        self.http = http
        self.max_size = max_size

    def download(
        self,
        url: str,
        path: Path,
        found: Callable[[str], None],
        *,
        robots_exempt_hosts: frozenset[str] = frozenset(),
        previous: SourceDownload | None = None,
    ) -> SourceDownload:
        """Пишет ответ порциями и сообщает оператору найденную ссылку до загрузки."""
        try:
            body, origin = self.http.read_public(url, robots_exempt_hosts=robots_exempt_hosts)
            price = price_link(body, origin)
            found(price)
            metadata = {}
            with path.open("wb") as output:
                _, final = self.http.read_public(
                    price,
                    allowed_types=EXCEL_TYPES,
                    output=output,
                    limit=self.max_size,
                    robots_exempt_hosts=robots_exempt_hosts,
                    conditional_url=previous.url if previous else None,
                    etag=previous.etag if previous else None,
                    last_modified=previous.last_modified if previous else None,
                    metadata=metadata,
                )
            return SourceDownload(final, **metadata)
        except UnsafeSupplierAddress as error:
            raise SourceAccessError(str(error)) from error
        except httpx.HTTPStatusError as error:
            raise SourceAccessError(
                f"Поставщик вернул HTTP {error.response.status_code}"
            ) from error
        except (httpx.HTTPError, OSError) as error:
            raise SourceAccessError(
                f"Не удалось получить прайс поставщика ({type(error).__name__})"
            ) from error
        except ValueError as error:
            raise SourceFormatError(str(error)) from error
