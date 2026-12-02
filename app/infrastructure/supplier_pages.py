# app/infrastructure/supplier_pages.py
"""Получает одну разрешённую страницу и извлекает свойства её основного изделия."""

import hashlib
import ipaddress
import json
import socket
import threading
import time
from fnmatch import fnmatchcase
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx
from lxml import etree, html

from app.domain.catalog import normalize_text

AGENT = "ProductSearchEngine"
GROUP_TYPES = {"CollectionPage", "ProductGroup"}


def text_value(value, limit: int = 300) -> str | None:
    """Ограничивает сохраняемое значение, игнорируя составные структуры."""
    if isinstance(value, dict):
        value = value.get("name")
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return (normalize_text(value) or "")[:limit] or None
    return None


def types(entity: dict) -> set[str]:
    """Читает короткие и полные имена типов Schema.org."""
    value = entity.get("@type")
    return {
        item.rsplit("/", 1)[-1]
        for item in (value if isinstance(value, list) else [value])
        if isinstance(item, str)
    }


def entities(value) -> list[dict]:
    """Разворачивает документ JSON-LD без спуска в список товаров и предложения."""
    if isinstance(value, list):
        return [item for part in value for item in entities(part)]
    if not isinstance(value, dict):
        return []
    return [value, *entities(value.get("@graph")), *entities(value.get("mainEntity"))]


def page_key(value: str, base: str) -> tuple:
    """Сопоставляет адрес основного объекта, сохраняя параметры варианта."""
    try:
        parsed = urlsplit(urljoin(base, value))
        return (
            parsed.scheme,
            parsed.hostname,
            parsed.port or 443,
            parsed.path.rstrip("/"),
            parsed.query,
        )
    except ValueError:
        return ()


def breadcrumbs(records: list[dict], url: str, *, product_name: str | None = None) -> list[str]:
    """Читает путь разделов, исключая корень сайта и карточку текущего изделия."""
    paths = []
    for record in records:
        entries = record.get("itemListElement")
        if "BreadcrumbList" not in types(record) or not isinstance(entries, list):
            continue
        path = []
        for item in entries[:20]:
            if not isinstance(item, dict):
                continue
            link = item.get("item")
            address = link.get("@id") if isinstance(link, dict) else link
            if isinstance(address, str):
                key = page_key(address, url)
                if not key or not key[3] or (product_name and key == page_key(url, url)):
                    continue
            if name := text_value(item.get("name") or link, 150):
                if name.casefold() not in {"главная", "каталог", "home", "catalog"} and (
                    not product_name or name.casefold() != product_name.casefold()
                ):
                    path.append(name)
        paths.append(path)
    return max(paths, key=len, default=[])


def html_product(document, url: str, heading: str | None) -> dict:
    """Извлекает карточку с явной разметкой Product и её собственными атрибутами."""
    scopes = document.xpath(
        "//*[@itemscope and (@itemtype='https://schema.org/Product' "
        "or @itemtype='http://schema.org/Product')]"
    )
    if len(scopes) != 1 or not heading:
        return {}
    scope = scopes[0]
    if not scope.xpath(".//h1"):
        return {}
    result = {"name": heading, "url": url}
    for key in ("name", "mpn", "sku", "brand", "manufacturer", "category"):
        nodes = scope.xpath(".//*[@itemprop=$key]", key=key)
        if len(nodes) == 1:
            node = nodes[0]
            result[key] = node.get("content") or node.text_content()
    result["additionalProperty"] = [
        {"name": row[0].text_content(), "value": row[1].text_content()}
        for row in scope.xpath(".//tr")[:40]
        if len(row) == 2 and row[0].tag == "th" and row[1].tag == "td"
    ]
    return result


def parse_page(body: bytes, url: str) -> dict:
    """Предпочитает JSON-LD с привязкой к документу и различает карточку и группу."""
    document = html.document_fromstring(body, parser=html.HTMLParser(no_network=True))
    heading_values = document.xpath("//h1")
    heading = (
        text_value(heading_values[0].text_content(), 500) if len(heading_values) == 1 else None
    )
    records = []
    for block in document.xpath("//script[@type='application/ld+json']")[:32]:
        try:
            records.extend(entities(json.loads(block.text or "")))
        except (ValueError, RecursionError):
            continue
    key = page_key(url, url)
    canonical = document.xpath("//link[@rel='canonical']/@href")
    if canonical and any(page_key(address, url) != key for address in canonical):
        return {"status": "ambiguous", "reason": "Канонический адрес относится к другой странице"}
    products = []
    for entity in records:
        address = entity.get("url") or entity.get("@id")
        direct = not address or (isinstance(address, str) and page_key(address, url) == key)
        if direct and GROUP_TYPES & types(entity):
            return {
                "status": "group",
                "reason": "Страница поставщика описывает товарную группу",
                "facts": {
                    "title": heading or text_value(entity.get("name")),
                    "breadcrumbs": breadcrumbs(records, url),
                },
            }
        if direct and "Product" in types(entity):
            products.append(entity)
    listing = any("ItemList" in types(entity) for entity in records)
    if len(products) > 1 or (listing and products and not products[0].get("url")):
        return {"status": "ambiguous", "reason": "На странице несколько возможных изделий"}
    if not products and listing:
        return {
            "status": "group",
            "reason": "Страница поставщика содержит список изделий",
            "facts": {"title": heading, "breadcrumbs": breadcrumbs(records, url)},
        }
    entity = products[0] if products else html_product(document, url, heading)
    title = text_value(entity.get("name"), 500)
    mpn, sku = (text_value(entity.get(field), 100) for field in ("mpn", "sku"))
    if not title or not (mpn or sku or entity.get("gtin")) or entity.get("hasVariant"):
        return {"status": "ambiguous", "reason": "Не подтверждена карточка конкретного изделия"}
    # Заголовок карточки бывает подробнее JSON-LD. Связываем его по идентификатору.
    if heading and any(code and code.casefold() in heading.casefold() for code in (mpn, sku)):
        title = heading
    properties = entity.get("additionalProperty")
    facts = {
        "title": title,
        "mpn": mpn,
        "seller_sku": sku,
        "brand": text_value(entity.get("brand"), 120),
        "manufacturer": text_value(entity.get("manufacturer"), 120),
        "site_category": text_value(entity.get("category")),
        "breadcrumbs": breadcrumbs(records, url, product_name=text_value(entity.get("name"))),
        "characteristics": [
            {"name": label, "value": value, "unit": text_value(row.get("unitText"), 30)}
            for row in (properties[:40] if isinstance(properties, list) else [])
            if isinstance(row, dict)
            and (label := text_value(row.get("name"), 100))
            and (value := text_value(row.get("value"), 240))
        ],
    }
    return {"status": "product", "facts": facts, "method": "json_ld" if products else "html"}


def public_address(host: str) -> str:
    """Получает и проверяет все DNS-ответы, затем возвращает один закрепляемый IP."""
    ips = {
        ipaddress.ip_address(entry[4][0])
        for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    }
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        raise ValueError("В DNS есть непубличный адрес")
    return str(min(ips, key=lambda ip: (ip.version, int(ip))))


def robots_policy(text: str, url: str) -> tuple[bool, int]:
    """Выбирает правила агента и ближайший по длине шаблон REP."""
    groups: list[tuple[set[str], list[tuple[str, str]]]] = []
    agents: set[str] = set()
    rules: list[tuple[str, str]] = []
    for line in text.splitlines():
        key, _, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent" and value:
            if rules:
                groups.append((agents, rules))
                agents, rules = set(), []
            agents.add(value.casefold())
        elif agents and key in {"allow", "disallow", "crawl-delay"}:
            rules.append((key, value))
    groups.append((agents, rules))
    selected = [rules for agents, rules in groups if AGENT.casefold() in agents]
    selected = selected or [rules for agents, rules in groups if "*" in agents]
    parsed = urlsplit(url)
    path = unquote(parsed.path + (f"?{parsed.query}" if parsed.query else ""))
    matches, delay = [], 0
    for kind, pattern in (rule for rules in selected for rule in rules):
        if kind == "crawl-delay":
            if pattern.isascii() and pattern.isdigit() and len(pattern) <= 8:
                delay = max(delay, int(pattern))
            continue
        if not pattern:
            continue
        pattern = unquote(pattern)
        exact = pattern.endswith("$")
        glob = "".join(f"[{char}]" if char in "?[" else char for char in pattern.removesuffix("$"))
        if fnmatchcase(path, glob if exact else glob + "*"):
            matches.append((len(pattern.encode()), kind == "allow"))
    return max(matches, default=(0, True))[1], delay


class SupplierPages:
    """Ограниченная загрузка HTTPS без cookies, прокси, переходов и повторов."""

    def __init__(self, settings, *, transport=None, resolver=public_address):
        """Получает настройки проекта и заменяемые сетевые зависимости для тестов."""
        self.hosts = frozenset(settings.supplier_allowed_hosts)
        self.timeout = settings.supplier_timeout_seconds
        self.max_bytes = settings.supplier_max_bytes
        self.interval = settings.http_min_interval_seconds
        self.transport, self.resolver = transport, resolver
        self.lock = threading.Lock()
        self.last_request = 0.0

    def _read(self, client, url: httpx.URL, address: str, limit: int, *, html_only: bool) -> bytes:
        """Проверяет статус, тип и размер, используя закреплённое соединение с TLS."""
        deadline = time.monotonic() + self.timeout
        with client.stream(
            "GET",
            url.copy_with(host=address),
            headers={"Host": url.host, "User-Agent": AGENT, "Accept-Encoding": "identity"},
            extensions={"sni_hostname": url.host},
        ) as response:
            response.raise_for_status()
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            allowed = {"text/html", "application/xhtml+xml"} if html_only else {"text/plain"}
            if (
                mime not in allowed
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError("Неподдерживаемый тип ответа поставщика")
            data = bytearray()
            for block in response.iter_bytes(chunk_size=16384):
                if len(data) + len(block) > limit or time.monotonic() > deadline:
                    raise ValueError("Превышен лимит чтения страницы поставщика")
                data.extend(block)
            return bytes(data)

    def fetch(self, url: str) -> dict:
        """Загружает robots.txt и одну карточку после повторной проверки политики."""
        try:
            parts = urlsplit(url)
            host = parts.hostname
            if (
                parts.scheme != "https"
                or host not in self.hosts
                or parts.port not in {None, 443}
                or parts.username is not None
                or parts.password is not None
                or len(url) > 2000
                or any(char.isspace() or ord(char) < 32 for char in url)
            ):
                return {"status": "blocked", "reason": "Адрес поставщика не разрешён"}
            url = urlunsplit(("https", host, parts.path or "/", parts.query, ""))
            with (
                self.lock,
                httpx.Client(
                    timeout=self.timeout,
                    trust_env=False,
                    transport=self.transport,
                    follow_redirects=False,
                ) as client,
            ):
                address = self.resolver(host)
                time.sleep(max(0, self.interval - (time.monotonic() - self.last_request)))
                try:
                    robots_url = httpx.URL(f"https://{host}/robots.txt")
                    try:
                        robots = self._read(client, robots_url, address, 262144, html_only=False)
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code not in {404, 410}:
                            raise
                        robots = b""
                    permitted, delay = robots_policy(robots.decode("utf-8-sig"), url)
                    if not permitted:
                        return {"status": "blocked", "reason": "robots.txt запрещает загрузку"}
                    if delay > 10:
                        return {
                            "status": "blocked",
                            "reason": "Задержка robots.txt превышает лимит",
                        }
                    time.sleep(max(delay, self.interval))
                    client.cookies.clear()
                    body = self._read(
                        client, httpx.URL(url), address, self.max_bytes, html_only=True
                    )
                finally:
                    self.last_request = time.monotonic()
            result = parse_page(body, url)
            return {**result, "source_url": url, "content_sha256": hashlib.sha256(body).hexdigest()}
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return {
                "status": "blocked" if status < 500 else "unavailable",
                "reason": f"HTTP {status} при загрузке источника",
            }
        except (httpx.HTTPError, OSError):
            return {"status": "unavailable", "reason": "Поставщик временно недоступен"}
        except (ValueError, etree.LxmlError):
            return {"status": "ambiguous", "reason": "Ответ поставщика не прошёл проверку"}
