# app/infrastructure/supplier_pages.py
"""Получает одну разрешённую страницу и извлекает свойства её основного изделия."""

import hashlib
import ipaddress
import json
import re
import socket
import threading
import time
from fnmatch import fnmatchcase
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from lxml import etree, html

from app.application.supplier_enrichment import supplier_url
from app.domain.catalog import normalize_text

AGENT = "ProductSearchEngine"
MAX_REDIRECTS = 2
REDIRECTS = {301, 302, 303, 307, 308}
TRANSITION_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)
GROUP_TYPES = {"CollectionPage", "ProductGroup"}
HTML_FIELDS = {
    "бренд": "brand",
    "brand": "brand",
    "производитель": "manufacturer",
    "изготовитель": "manufacturer",
    "manufacturer": "manufacturer",
    "артикул производителя": "mpn",
    "артикул изготовителя": "mpn",
    "mpn": "mpn",
    "код товара": "sku",
    "код продавца": "sku",
    "sku": "sku",
    "модель": "model",
    "model": "model",
    "тип изделия": "product_type",
    "назначение": "purpose",
    "категория": "category",
}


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
        "or @itemtype='http://schema.org/Product') and .//h1]"
    )
    if len(scopes) != 1 or not heading:
        return {}
    scope = scopes[0]
    result = {"name": heading, "url": url}
    for key in ("name", "mpn", "sku", "brand", "manufacturer", "model", "category", "description"):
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


def plain_html(document, heading: str | None) -> tuple[dict, dict]:
    """Читает основной видимый текст, явные поля и структурные признаки обычной страницы."""
    paths = document.xpath(
        "//nav[contains(translate(@aria-label,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
        "'breadcrumb') or contains(@aria-label,'лебные') or contains(@class,'breadcrumb')]"
        "//*[self::a or @aria-current='page']"
    )
    main = document.xpath("//main | //*[@role='main']")
    primary = main[0] if len(main) == 1 else document.find("body")
    if primary is None:
        return {}, {}
    ignored = primary.xpath(
        "./header | .//script | .//style | .//template | .//noscript"
        " | .//nav | .//footer | .//aside"
        " | .//*[@hidden or @aria-hidden='true' or @role='navigation'"
        " or @role='complementary' or contains(@class,'recommend')"
        " or contains(@class,'related-product') or contains(@class,'advert')"
        " or contains(@class,'similar-product')]"
    )
    for element in reversed(ignored):
        element.drop_tree()
    fields = {}
    conflicts = set()
    properties = []
    for label in primary.xpath(".//tr/th[1] | .//tr/td[1] | .//dt")[:80]:
        value = label.getnext()
        if value is None or value.tag not in {"td", "dd"}:
            continue
        name = text_value(label.text_content(), 100)
        content = text_value(value.text_content(), 240)
        if not name or not content:
            continue
        key = HTML_FIELDS.get(name.casefold().rstrip(":").strip())
        if key:
            if key in fields and fields[key] != content:
                conflicts.add(key)
            fields[key] = content
        elif not key:
            properties.append({"name": name, "value": content})
    path = [name for node in paths[:20] if (name := text_value(node.text_content(), 150))]
    description = document.xpath("//meta[@name='description']/@content")
    descriptions = primary.xpath(".//*[@itemprop='description']")
    for key in conflicts:
        fields.pop(key)
    return (
        {
            **fields,
            "name": heading,
            "description": text_value(
                descriptions[0].text_content() if descriptions else next(iter(description), None),
                600,
            ),
            "additionalProperty": properties,
        },
        {
            "breadcrumbs": [
                name
                for name in path
                if name.casefold() not in {"главная", "каталог", "home", "catalog"}
                and name != heading
            ],
            "page_text": text_value(" ".join(primary.itertext()), 3600),
            "structure": {
                "main": len(main) == 1,
                "heading": bool(heading),
                "product_metadata": bool(
                    document.xpath("//meta[@property='og:type' and @content='product']")
                ),
                "labelled_properties": len(fields),
            },
        },
    )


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
    semantic_product = html_product(document, url, heading) if not products else {}
    if not products and listing and not semantic_product:
        return {
            "status": "group",
            "reason": "Страница поставщика содержит список изделий",
            "facts": {"title": heading, "breadcrumbs": breadcrumbs(records, url)},
        }
    marked = products[0] if products else semantic_product
    ordinary, context = plain_html(document, heading)
    entity = {**{k: v for k, v in ordinary.items() if v}, **marked}
    title = text_value(entity.get("name"), 500)
    mpn, sku = (text_value(entity.get(field), 100) for field in ("mpn", "sku"))
    if entity.get("hasVariant"):
        return {
            "status": "group",
            "reason": "Страница описывает несколько исполнений",
            "facts": {"title": heading or title, "breadcrumbs": breadcrumbs(records, url)},
        }
    # Более полный заголовок относится к изделию, если в нём тот же идентификатор.
    if heading and any(code and code.casefold() in heading.casefold() for code in (mpn, sku)):
        title = heading
    properties = entity.get("additionalProperty")
    facts = {
        **context,
        "title": title,
        "mpn": mpn,
        "seller_sku": sku,
        "brand": text_value(entity.get("brand"), 120),
        "manufacturer": text_value(entity.get("manufacturer"), 120),
        "model": text_value(entity.get("model"), 120),
        "product_type": text_value(entity.get("product_type"), 160),
        "purpose": text_value(entity.get("purpose"), 250),
        "description": text_value(entity.get("description"), 600),
        "site_category": text_value(entity.get("category")),
        "breadcrumbs": breadcrumbs(records, url, product_name=text_value(entity.get("name")))
        or context.get("breadcrumbs", []),
        "characteristics": [
            {"name": label, "value": value, "unit": text_value(row.get("unitText"), 30)}
            for row in (properties[:40] if isinstance(properties, list) else [])
            if isinstance(row, dict)
            and (label := text_value(row.get("name"), 100))
            and (value := text_value(row.get("value"), 240))
        ],
    }
    concrete = bool(title and (mpn or sku or entity.get("gtin")) and marked)
    method = "json_ld" if products else "html" if marked else "html_text"
    if title:
        length = re.search(r"(?<![\w-])[LЛ]\s*(\d+(?:[.,]\d+)?)\s*(мм|mm)?(?![\w-])", title, re.I)
        characteristics = facts["characteristics"]
        millimeters = any(
            re.search(r"(?:мм|mm)$", row["unit"] or row["value"], re.I) for row in characteristics
        )
        if (
            length
            and (length[2] or millimeters)
            and not any("длина" in row["name"].casefold() for row in characteristics)
        ):
            characteristics.append({"name": "Длина", "value": length[1], "unit": "мм"})
    if concrete and (
        facts["site_category"] or facts["breadcrumbs"] or facts["product_type"] or facts["purpose"]
    ):
        facts.pop("page_text", None)
    return {
        "status": "product" if concrete else "ambiguous",
        "facts": facts,
        "method": method,
        **({} if concrete else {"reason": "Для определения вида страницы требуется анализ"}),
    }


class UnsafeSupplierAddress(ValueError):
    """Останавливает загрузку при запрещённом адресе или небезопасном переходе."""


def is_public_ip(address) -> bool:
    """Исключает непубличные и переходные адреса, способные маршрутизироваться внутрь."""
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not getattr(address, "ipv4_mapped", None)
        and not any(address in network for network in TRANSITION_NETWORKS)
    )


def public_address(host: str) -> str:
    """Получает и проверяет все DNS-ответы, затем возвращает один закрепляемый IP."""
    ips = {
        ipaddress.ip_address(entry[4][0])
        for entry in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    }
    if not ips or any(not is_public_ip(ip) for ip in ips):
        raise UnsafeSupplierAddress("В DNS есть непубличный адрес")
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
    """Ограниченная загрузка публичного HTTPS с проверкой каждого перехода."""

    def __init__(self, settings, *, transport=None, resolver=public_address):
        """Получает настройки проекта и заменяемые сетевые зависимости для тестов."""
        self.timeout = settings.supplier_timeout_seconds
        self.max_bytes = settings.supplier_max_bytes
        self.interval = settings.http_min_interval_seconds
        self.transport, self.resolver = transport, resolver
        self.lock = threading.Lock()
        self.last_request = 0.0

    def _read(
        self,
        client,
        url: httpx.URL,
        address: str,
        limit: int,
        *,
        html_only: bool,
        delay=0,
        allowed_types=None,
        output=None,
        conditional=None,
        metadata=None,
    ) -> tuple[bytes, str | None]:
        """Ограничивает каждый запрос и возвращает переход для отдельной проверки."""
        time.sleep(max(0, max(self.interval, delay) - (time.monotonic() - self.last_request)))
        client.cookies.clear()
        try:
            return self._request(
                client,
                url,
                address,
                limit,
                html_only=html_only,
                allowed_types=allowed_types,
                output=output,
                conditional=conditional,
                metadata=metadata,
            )
        finally:
            self.last_request = time.monotonic()

    def _request(
        self,
        client,
        url: httpx.URL,
        address: str,
        limit: int,
        *,
        html_only: bool,
        allowed_types=None,
        output=None,
        conditional=None,
        metadata=None,
    ) -> tuple[bytes, str | None]:
        """Читает ответ с закреплённым IP, исходным Host и проверяемым именем TLS."""
        deadline = time.monotonic() + self.timeout
        with client.stream(
            "GET",
            url.copy_with(host=address),
            headers={
                "Host": url.netloc.decode("ascii"),
                "User-Agent": AGENT,
                "Accept-Encoding": "identity",
                **(conditional or {}),
            },
            extensions={"sni_hostname": url.host},
        ) as response:
            if response.status_code in REDIRECTS:
                location = response.headers.get("location")
                target = supplier_url(urljoin(str(url), location)) if location else None
                if not target:
                    raise UnsafeSupplierAddress("Недопустимый адрес перенаправления")
                return b"", target
            if response.status_code == 304 and conditional and metadata is not None:
                metadata.update(not_modified=True, http_status=304)
                return b"", None
            response.raise_for_status()
            if metadata is not None:
                metadata.update(
                    http_status=response.status_code,
                    etag=response.headers.get("etag", "")[:512] or None,
                    last_modified=response.headers.get("last-modified", "")[:128] or None,
                )
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            allowed = allowed_types or (
                {"text/html", "application/xhtml+xml"} if html_only else {"text/plain"}
            )
            if (
                mime not in allowed
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                raise ValueError("Неподдерживаемый тип ответа поставщика")
            data = bytearray()
            size = 0
            for block in response.iter_bytes(chunk_size=16384):
                size += len(block)
                if size > limit or time.monotonic() > deadline:
                    raise ValueError("Превышен лимит чтения ответа поставщика")
                if output is None:
                    data.extend(block)
                else:
                    output.write(block)
            return bytes(data), None

    def _address(self, url: httpx.URL) -> str:
        """Разрешает имя каждого перехода заново и передаёт клиенту только проверенный IP."""
        try:
            address = ipaddress.ip_address(url.host)
        except ValueError:
            address = ipaddress.ip_address(self.resolver(url.host))
        if not is_public_ip(address):
            raise UnsafeSupplierAddress("Адрес поставщика не является публичным")
        return str(address)

    def _robots(self, client, page: httpx.URL, address: str) -> tuple[bool, int]:
        """Читает robots.txt с теми же сетевыми проверками и ограниченным числом переходов."""
        url = page.copy_with(path="/robots.txt", query=None, fragment=None)
        for _ in range(MAX_REDIRECTS + 1):
            try:
                body, target = self._read(client, url, address, 262144, html_only=False)
            except httpx.HTTPStatusError as error:
                if error.response.status_code in {404, 410}:
                    return True, 0
                raise
            if not target:
                return robots_policy(body.decode("utf-8-sig"), str(page))
            url = httpx.URL(target)
            address = self._address(url)
        raise UnsafeSupplierAddress("Лимит перенаправлений robots.txt исчерпан")

    def read_public(
        self,
        url: str,
        *,
        allowed_types=None,
        output=None,
        limit=None,
        robots_exempt_hosts: frozenset[str] = frozenset(),
        conditional_url: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        metadata: dict | None = None,
    ) -> tuple[bytes, str]:
        """Читает публичный HTTPS-документ в память или поток с общей проверкой robots и DNS."""
        current = supplier_url(url)
        if current is None:
            raise UnsafeSupplierAddress("Недопустимый HTTPS-адрес поставщика")
        with (
            self.lock,
            httpx.Client(
                timeout=self.timeout,
                trust_env=False,
                transport=self.transport,
                follow_redirects=False,
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as client,
        ):
            for _ in range(MAX_REDIRECTS + 1):
                page = httpx.URL(current)
                address = self._address(page)
                permitted, delay = (
                    (True, 0)
                    if page.host in robots_exempt_hosts
                    else self._robots(client, page, address)
                )
                if not permitted:
                    raise UnsafeSupplierAddress("robots.txt запрещает загрузку")
                if delay > 10:
                    raise UnsafeSupplierAddress("Задержка robots.txt превышает лимит")
                body, target = self._read(
                    client,
                    page,
                    address,
                    limit or self.max_bytes,
                    html_only=True,
                    delay=delay,
                    allowed_types=allowed_types,
                    output=output,
                    conditional={
                        name: value
                        for name, value in (
                            ("If-None-Match", etag),
                            ("If-Modified-Since", last_modified),
                        )
                        if value and value.isascii() and value.isprintable()
                    }
                    if conditional_url and page == httpx.URL(conditional_url)
                    else None,
                    metadata=metadata,
                )
                if not target:
                    return body, current
                current = target
        raise UnsafeSupplierAddress("Лимит перенаправлений страницы исчерпан")

    def fetch(self, url: str) -> dict:
        """Извлекает характеристики карточки через общий защищённый HTTP-клиент."""
        try:
            body, current = self.read_public(url)
            result = parse_page(body, current)
            return {
                **result,
                "source_url": current,
                "content_sha256": hashlib.sha256(body).hexdigest(),
            }
        except UnsafeSupplierAddress as error:
            return {"status": "blocked", "reason": str(error)}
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
