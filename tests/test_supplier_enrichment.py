# tests/test_supplier_enrichment.py
"""Проверяет извлечение карточек, сетевые границы и повторное распределение."""

import json
import socket
from html import escape
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from app.application.supplier_enrichment import supplier_context
from app.catalog_bootstrap import build_catalog
from app.infrastructure.supplier_pages import (
    SupplierPages,
    parse_page,
    public_address,
    robots_policy,
)
from app.settings import Settings
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_catalog_pipeline import input_file, run_import
from tests.test_ksr import workbook

LUIS = "https://luis.ru/p/"
MEDMART = "https://medmart.pro/catalog/lotok-pochkoobraznyj"
CATALOG_NAME = "Кабельные лотки и аксессуары"


def example_rows() -> list[dict]:
    """Возвращает три контрольные строки с исторической ценой для проверки неизменности."""
    return [
        {"name": name, "product_url": url, "price": "648.04", "price_date": "2024-11-18"}
        for name, url in (
            ("Лоток листовой 35062", LUIS + "65120"),
            ("Лоток листовой 35064", LUIS + "65470"),
            ("Лоток почкообразный", MEDMART),
        )
    ]


def product_page(url: str, mpn: str, width: int) -> bytes:
    """Воспроизводит типы разметки и проверенные факты карточки без копирования страницы."""
    root, sku = url.rsplit("/", 1)
    heading = f"Лоток листовой DKC {width}х80, неперфорированный, L3000 {mpn}"
    data = {
        "@graph": [
            {
                "@type": "Product",
                "@id": url + "#product",
                "url": url,
                "name": f"Лоток листовой {mpn}",
                "sku": sku,
                "mpn": mpn,
                "brand": {"name": "DKC"},
                "category": "Системные элементы листовых лотков",
                "offers": {"@type": "Offer", "price": "1999.99", "priceCurrency": "RUB"},
                "additionalProperty": [
                    {"name": "Размеры элемента", "value": f"{width}x80", "unitText": "мм"},
                ],
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"name": "Главная", "item": root},
                    {"name": CATALOG_NAME},
                    {"name": f"Лоток листовой {mpn}", "item": url},
                ],
            },
        ]
    }
    return document(url, heading, data)


def group_page() -> bytes:
    """Воспроизводит коллекцию с несколькими исполнениями и вложенными данными товаров."""
    return document(
        MEDMART,
        "Лоток почкообразный",
        {
            "@graph": [
                {"@type": "CollectionPage", "url": MEDMART, "name": "Лоток почкообразный"},
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [{"name": "Медицинские инструменты"}],
                },
                {
                    "@type": "ItemList",
                    "itemListElement": [
                        {
                            "item": {
                                "@type": "Product",
                                "sku": "101",
                                "brand": "А",
                                "name": "Лоток 160 мм",
                            }
                        },
                        {
                            "item": {
                                "@type": "Product",
                                "sku": "102",
                                "brand": "Б",
                                "name": "Лоток 260 мм",
                            }
                        },
                    ],
                },
            ]
        },
    )


def document(url, name, data) -> bytes:
    """Собирает небольшой HTML с явной кодировкой и каноническим адресом."""
    return (
        f'<html><head><meta charset="utf-8"><link rel="canonical" href="{escape(url)}">'
        f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False)}</script>'
        f"</head><body><h1>{escape(name)}</h1></body></html>"
    ).encode()


@pytest.mark.parametrize("sku,mpn,width", [("65120", "35062", 100), ("65470", "35064", 200)])
def test_luis_product_separates_manufacturer_code_from_seller_code(sku, mpn, width):
    """Выбирает свойства только текущей карточки и сохраняет доказательство идентификатора."""
    url = LUIS + sku
    parsed = parse_page(product_page(url, mpn, width), url)
    assert parsed["status"] == "product" and parsed["method"] == "json_ld"
    facts = parsed["facts"]
    assert facts["brand"] == "DKC" and facts["mpn"] == mpn and facts["seller_sku"] == sku
    assert facts["characteristics"][0]["value"] == f"{width}x80"
    assert "price" not in facts
    row = {"name": f"Лоток листовой {mpn}", "origin_url": url, "price": "648.04"}
    fields, answer, profile = supplier_context(row, {**parsed, "source_url": url})
    assert fields["price"] == "648.04" and fields["name"] == row["name"]
    assert CATALOG_NAME in answer["supplier_category_path"]
    assert profile["claims"]["mpn"] == {
        "value": mpn,
        "evidence": "verified_document",
        "reference": url,
    }
    assert supplier_context({**row, "mpn": "40001"}, {**parsed, "source_url": url}) is None


def test_medmart_collection_has_no_product_facts():
    """Коллекция остаётся группой, свойства карточек внутри списка не импортируются."""
    parsed = parse_page(group_page(), MEDMART)
    assert parsed["status"] == "group"
    assert parsed["facts"] == {
        "title": "Лоток почкообразный",
        "breadcrumbs": ["Медицинские инструменты"],
    }


def test_html_product_fallback_limits_properties_to_card():
    """Без JSON-LD читает только явный HTML Product с заголовком и идентификатором."""
    body = b"""<html><div itemscope itemtype="https://schema.org/Product">
        <h1>Switch X500</h1><span itemprop="mpn">X500</span><span itemprop="brand">ACME</span>
        <table><tr><th>Voltage</th><td>220 V</td></tr></table></div>
        <table><tr><th>Voltage</th><td>400 V</td></tr></table></html>"""
    result = parse_page(body, "https://example.org/product")
    assert result["method"] == "html" and result["facts"]["mpn"] == "X500"
    assert result["facts"]["characteristics"] == [
        {"name": "Voltage", "value": "220 V", "unit": None}
    ]


def test_robots_query_wildcard_and_allow_specific_page():
    """Проверяет строгую обработку вопросительного знака и более точного Allow."""
    rules = "User-agent: *\nDisallow: /*?\nDisallow: /private/*\nAllow: /private/public$"
    assert robots_policy(rules, LUIS + "65120") == (True, 0)
    assert robots_policy(rules, LUIS + "65120?x=1") == (False, 0)
    assert robots_policy(rules, "https://luis.ru/private/public") == (True, 0)
    assert robots_policy(rules, "https://luis.ru/private/other") == (False, 0)


@pytest.mark.parametrize("code", [302, 403, 429, 503])
def test_supplier_stops_at_block_or_redirect(code):
    """Остановка на robots или HTTP блокировке не приводит к переходу и повтору."""
    requests = []

    def respond(request):
        """Фиксирует адрес закреплённого запроса к robots.txt."""
        requests.append((request.url.host, request.url.path, request.headers["host"]))
        assert request.extensions["sni_hostname"] == "luis.ru"
        return httpx.Response(code, headers={"Location": "https://127.0.0.1/private"})

    settings = Settings(supplier_allowed_hosts=["luis.ru"])
    reader = SupplierPages(
        settings, transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    assert reader.fetch(LUIS + "65120")["status"] in {"blocked", "unavailable"}
    assert reader.fetch("https://luis.ru.evil.example/p/65120")["status"] == "blocked"
    assert requests == [("93.184.216.34", "/robots.txt", "luis.ru")]


def test_supplier_rejects_mixed_public_and_private_dns(monkeypatch):
    """Не выбирает публичную запись из DNS-ответа с приватным адресом."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(ValueError, match="непубличный"):
        public_address("luis.ru")


@pytest.mark.integration
def test_review_enrichment_classifies_two_different_products_preserving_raw(
    catalog, tmp_path, monkeypatch
):
    """Обычная очередь обогащает три строки и сохраняет исходные предложения и цены."""
    category = catalog.create_category({"name": CATALOG_NAME, "reason": "Проверка"}, "test", "tray")
    catalog.index.sync()
    original = catalog.inference.mock_answer
    seen = []

    def reply(step, values):
        """После обогащения использует один штатный выбор категории по новому контексту."""
        response = original(step, values)
        if step == 1:
            return response
        facts = values["answer_1_json"]
        if facts.get("supplier_category_path"):
            assert CATALOG_NAME in facts["supplier_category_path"]
            assert category["id"] in {
                row["category_id"] for row in values["category_candidates_json"]
            }
            action = {"action": "assign_existing", "category_id": category["id"]}
        else:
            action = {"action": "needs_review", "cause": "uncertain", "suggested_id": None}
        return {**response, "decision": action}

    def serve(request):
        """Возвращает локальные документы только по трём разрешённым маршрутам."""
        path = request.url.path
        seen.append((request.headers["host"], path))
        if path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nDisallow: /*?", headers={"Set-Cookie": "private=1"}
            )
        assert "cookie" not in request.headers
        bodies = {
            "/p/65120": product_page(LUIS + "65120", "35062", 100),
            "/p/65470": product_page(LUIS + "65470", "35064", 200),
            "/catalog/lotok-pochkoobraznyj": group_page(),
        }
        return httpx.Response(200, content=bodies[path], headers={"content-type": "text/html"})

    monkeypatch.setattr(catalog.inference, "mock_answer", reply)
    catalog.settings.supplier_allowed_hosts = ["luis.ru", "medmart.pro"]
    catalog.supplier = SupplierPages(
        catalog.settings, transport=httpx.MockTransport(serve), resolver=lambda _: "93.184.216.34"
    )
    monkeypatch.setattr(catalog.supplier, "interval", 0)
    job = run_import(catalog, input_file(tmp_path, example_rows()))
    assert not seen
    before = catalog.report(job)["items"]
    with catalog.store.transaction() as unit:
        raw_before, prices_before = unit.all("raw_records"), unit.all("price_observations")
        hosts = catalog.settings.supplier_allowed_hosts
        first_id, second_id = (UUID(item["id"]) for item in before[:2])
        assert unit.supplier_review_ids(job, hosts, 1) == {first_id}
        raw_id = unit.get("ingest_job_items", first_id)["raw_record_id"]
        with unit.connection.begin_nested() as checkpoint:
            unit.add(
                "supplier_enrichments",
                raw_record_id=raw_id,
                source_url=LUIS + "65120",
                status="blocked",
            )
            assert unit.supplier_review_ids(job, hosts, 1) == {second_id}
            checkpoint.rollback()
    assert all(item["status"] == "needs_review" for item in before)
    assert catalog.reclassify(job, apply=True, scope="review")["eligible"] == 3
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    first, second, group = catalog.report(job)["items"]
    assert len(seen) == 6
    assert first["category_id"] == second["category_id"] == category["id"]
    assert first["product_id"] != second["product_id"]
    assert group["status"] == "needs_review" and group["category_id"] is None
    for item, expected in zip((first, second, group), (1, 1, 0), strict=True):
        detail = catalog.item_detail(item["id"])
        assert detail["vlm_requests"] == expected
        assert len(detail["supplier_enrichments"]) == 1
    with catalog.store.transaction() as unit:
        assert unit.all("raw_records") == raw_before
        assert unit.all("price_observations") == prices_before
        assert unit.get("products", first["product_id"])["mpn"] == "35062"
        assert unit.get("products", second["product_id"])["mpn"] == "35064"
        assert unit.get("products", group["product_id"])["mpn"] is None
    assert catalog.reclassify(job, apply=True, scope="review")["eligible"] == 1
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    assert len(seen) == 6


@pytest.mark.integration
@pytest.mark.live
def test_three_supplier_pages_and_shared_models(catalog, tmp_path, monkeypatch):
    """Проверяет ровно три документа и реальную классификацию на отдельном стенде."""
    configured = Settings()
    if not configured.live_smoke_enabled:
        pytest.skip("Предметная проверка выполняется командой bash scripts/test.sh --supplier-live")
    original = catalog.inference.mock_answer

    def initial_review(step, values):
        """Готовит прежнее состояние трёх строк без сетевых вызовов."""
        response = original(step, values)
        if step == 2:
            response["decision"] = {
                "action": "needs_review",
                "cause": "uncertain",
                "suggested_id": None,
            }
        return response

    monkeypatch.setattr(catalog.inference, "mock_answer", initial_review)
    job = run_import(catalog, input_file(tmp_path, example_rows()))
    service = build_catalog(
        configured.model_copy(
            update={
                "inference_mode": "live",
                "job_transport": "postgres",
                "import_item_concurrency": 1,
                "supplier_allowed_hosts": ["luis.ru", "medmart.pro"],
                "supplier_enrichment_limit": 3,
                "qdrant_collection_alias": catalog.index.alias,
            }
        ),
        catalog.store.engine,
    )
    service.inference.check_availability()
    root = service.create_category({"name": "Электрика", "reason": "Проверка"}, "test", "electro")
    parent = service.create_category(
        {"name": "Системы прокладки кабеля", "parent_id": root["id"], "reason": "Проверка"},
        "test",
        "lay",
    )
    category = service.create_category(
        {"name": CATALOG_NAME, "parent_id": parent["id"], "reason": "Проверка"}, "test", "trays"
    )
    service.index.sync()
    source = tmp_path / "ksr.xlsx"
    source.write_bytes(workbook())
    service.ksr.publish(service.ksr.import_file(source, True)["sha256"])

    assert service.reclassify(job, apply=True, scope="review")["eligible"] == 3
    assert service.store.claim_job(job) == job
    service.process(job)
    rows = []
    for item in service.report(job)["items"]:
        detail = service.item_detail(item["id"])
        rows.append(
            {
                "name": item["name"],
                "status": item["status"],
                "category_id": item["category_id"],
                "product_id": item["product_id"],
                "vlm_requests": detail["vlm_requests"],
                "enrichment": detail["supplier_enrichments"],
                "reason": detail["classification_reason"],
            }
        )
    Path(".tmp/reports/supplier-live-classification.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    first, second, group = rows
    assert first["category_id"] == second["category_id"] == category["id"]
    assert first["product_id"] != second["product_id"]
    assert [item["vlm_requests"] for item in rows] == [1, 1, 0]
    assert [item["enrichment"][0]["status"] for item in rows] == ["product", "product", "group"]
    assert group["status"] == "needs_review" and group["category_id"] is None
