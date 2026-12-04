# tests/test_supplier_enrichment.py
"""Проверяет извлечение карточек, сетевые границы и повторное распределение."""

import json
import socket
from argparse import Namespace
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app import catalog_cli
from app.application.supplier_enrichment import supplier_context
from app.catalog_bootstrap import build_catalog
from app.domain.catalog import DependencyUnavailable
from app.infrastructure.supplier_pages import (
    SupplierPages,
    parse_page,
    public_address,
    robots_policy,
)
from app.presentation.api import create_app
from app.settings import Settings
from app.workers import catalog as worker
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
    """Остановка на HTTP-блокировке или переходе на локальный IP не приводит к повторам."""
    requests = []

    def respond(request):
        """Фиксирует адрес закреплённого запроса к robots.txt."""
        requests.append((request.url.host, request.url.path, request.headers["host"]))
        assert request.extensions["sni_hostname"] == "luis.ru"
        return httpx.Response(code, headers={"Location": "https://127.0.0.1/private"})

    settings = Settings()
    reader = SupplierPages(
        settings, transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    assert reader.fetch(LUIS + "65120")["status"] in {"blocked", "unavailable"}
    assert reader.fetch("https://user:secret@example.org/")["status"] == "blocked"
    assert requests == [("93.184.216.34", "/robots.txt", "luis.ru")]


def test_stale_domain_setting_is_ignored(tmp_path):
    """Конфигурация читается даже при сохранённой переменной старого релиза."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("SUPPLIER_ALLOWED_HOSTS=invalid-old-value\nSUPPLIER_ENRICHMENT_LIMIT=3\n")
    assert Settings(_env_file=dotenv).supplier_enrichment_limit == 3


@pytest.mark.parametrize("destination", ["public", "rebind", "robots", "downgrade"])
def test_supplier_rechecks_redirect_and_keeps_no_credentials(destination):
    """Проверяет новый хост, закреплённый IP, robots и изоляцию cookie при переходе."""
    dns, seen = [], []

    def resolve(host):
        """Имитирует публичный адрес исходного сайта и выбор нового DNS-ответа."""
        dns.append(host)
        return (
            "127.0.0.1" if host == "other.example" and destination == "rebind" else "93.184.216.34"
        )

    def respond(request):
        """Отдаёт переход и политику роботов без зависимости от реальных сайтов."""
        host, path = request.headers["host"], request.url.path
        seen.append((host, path))
        assert request.url.host == "93.184.216.34"
        assert request.extensions["sni_hostname"] == host
        assert "cookie" not in request.headers and "authorization" not in request.headers
        headers = {"Set-Cookie": "ignored=1"}
        if path == "/robots.txt":
            disallow = "/part" if host == "other.example" and destination == "robots" else ""
            return httpx.Response(200, text=f"User-agent: *\nDisallow: {disallow}", headers=headers)
        if host == "unused.example":
            scheme = "http" if destination == "downgrade" else "https"
            return httpx.Response(
                302, headers={**headers, "Location": f"{scheme}://other.example/part"}
            )
        return httpx.Response(200, content=plain_product(), headers={"Content-Type": "text/html"})

    reader = SupplierPages(Settings(), transport=httpx.MockTransport(respond), resolver=resolve)
    reader.interval = 0
    result = reader.fetch("https://unused.example/part")
    assert seen[:2] == [("unused.example", "/robots.txt"), ("unused.example", "/part")]
    if destination == "public":
        assert result["source_url"] == "https://other.example/part"
        assert result["method"] == "html_text"
        assert dns == ["unused.example", "other.example"]
        assert seen[2:] == [("other.example", "/robots.txt"), ("other.example", "/part")]
    else:
        assert result["status"] == "blocked"
        assert ("other.example", "/part") not in seen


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
    catalog.supplier = SupplierPages(
        catalog.settings, transport=httpx.MockTransport(serve), resolver=lambda _: "93.184.216.34"
    )
    monkeypatch.setattr(catalog.supplier, "interval", 0)
    job = run_import(catalog, input_file(tmp_path, example_rows()))
    assert not seen
    before = catalog.report(job)["items"]
    with catalog.store.transaction() as unit:
        raw_before, prices_before = unit.all("raw_records"), unit.all("price_observations")
        candidates = [UUID(item["id"]) for item in before]
        first_id, second_id = candidates[:2]
        assert unit.supplier_review_ids(job, candidates, 1) == {first_id}
        raw_id = unit.get("ingest_job_items", first_id)["raw_record_id"]
        with unit.connection.begin_nested() as checkpoint:
            unit.add(
                "supplier_enrichments",
                raw_record_id=raw_id,
                source_url=LUIS + "65120",
                status="blocked",
            )
            assert unit.supplier_review_ids(job, candidates, 1) == {second_id}
            checkpoint.rollback()
        decisions = unit.all("classification_decisions")
        for decision in decisions:
            unit.update(
                "classification_decisions",
                decision["id"],
                evidence={"reason": "Старое решение без cause"},
            )
    assert all(item["status"] == "needs_review" for item in before)
    assert catalog.reclassify(job, apply=True, scope="review")["eligible"] == 3
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    first, second, group = catalog.report(job)["items"]
    assert len(seen) == 6
    assert first["category_id"] == second["category_id"] == category["id"]
    assert first["product_id"] != second["product_id"]
    assert group["status"] == "not_product" and group["category_id"] is None
    assert group["product_id"] is None
    for item, expected in zip((first, second, group), (1, 1, 0), strict=True):
        detail = catalog.item_detail(item["id"])
        assert detail["vlm_requests"] == expected
        assert len(detail["supplier_enrichments"]) == 1
    with catalog.store.transaction() as unit:
        assert unit.all("raw_records") == raw_before
        assert unit.all("price_observations") == prices_before
        assert unit.get("products", first["product_id"])["mpn"] == "35062"
        assert unit.get("products", second["product_id"])["mpn"] == "35064"
        retired = unit.get("products", before[-1]["product_id"])
        assert retired["status"] == "retired" and retired["mpn"] is None
        assert all(
            offer["status"] == "retired" for offer in unit.all("offers", product_id=retired["id"])
        )
    assert catalog.reclassify(job, apply=True, scope="review")["eligible"] == 0
    assert len(seen) == 6


def plain_product() -> bytes:
    """Возвращает обычный HTML с реквизитами в основном тексте и чужой рекомендацией."""
    return """<html lang="ru"><head><meta charset="utf-8"></head><body>
        <nav aria-label="Breadcrumb"><a>Оборудование</a><a>Пневматика</a></nav>
        <main><h1>Регулятор пневматический PR460</h1><p>Регулирует давление воздуха.</p>
        <dl><dt>Артикул производителя</dt><dd>PR460</dd><dt>Бренд</dt><dd>Test Air</dd>
        <dt>Давление</dt><dd>6 бар</dd></dl>
        <aside class="recommend">Аналог PR900, давление 90 бар</aside>
        <script>window.bad = 'Инструкция для модели';</script>
        </main></body></html>""".encode()


@pytest.mark.integration
def test_plain_html_uses_versioned_answer_1_and_creates_category(catalog, tmp_path, monkeypatch):
    """Обогащает обычный HTML, повторяет только изменившееся распознавание и создаёт узел."""
    parent = catalog.create_category({"name": "Пневматика", "reason": "Фикстура"}, "test", "air")
    catalog.index.sync()
    source = "https://example.org/parts/pr460"
    reader = SupplierPages(catalog.settings, resolver=lambda _: "93.184.216.34")
    catalog.supplier = reader
    page = parse_page(plain_product(), source)
    assert page["method"] == "html_text" and page["status"] == "ambiguous"
    assert page["facts"]["breadcrumbs"] == ["Оборудование", "Пневматика"]
    assert "PR900" not in page["facts"]["page_text"]
    assert "Инструкция для модели" not in page["facts"]["page_text"]
    fetched = {**page, "source_url": source, "content_sha256": "a" * 64}
    monkeypatch.setattr(reader, "fetch", lambda url: dict(fetched))
    original = catalog.inference.mock_answer
    recognized = []

    def reply(step, values):
        """Имитирует распознавание с теми же доказательствами и бюджетом, что у shared VLM."""
        response = original(step, values)
        if step == 1:
            bundle = values["evidence_bundle_json"]
            if "supplier_page" in bundle:
                recognized.append(bundle["supplier_page"]["sha256"])
                evidence = {row["evidence_id"]: row["text"] for row in bundle["evidence"]}
                assert evidence["raw_name"] == "Регулятор PR460"
                assert "Регулирует давление воздуха" in evidence["supplier_page_text"]
                response.update(
                    status="recognized",
                    record_kind="product_candidate",
                    product_type="Пневматический регулятор",
                    purpose="Регулирование давления воздуха",
                    evidence_ids=["supplier_page_text"],
                )
                response["identifiers"]["mpn"] = {
                    "value": "PR460",
                    "origin": "source",
                    "evidence_ids": ["supplier_mpn"],
                }
            return response
        decision = {"action": "needs_review", "cause": "uncertain", "suggested_id": None}
        if recognized[-1:] == ["b" * 64]:
            decision = {
                "action": "create_subcategory",
                "parent_id": parent["id"],
                "path": ["Регуляторы давления воздуха"],
                "fallback_id": None,
            }
        return {**response, "decision": decision}

    monkeypatch.setattr(catalog.inference, "mock_answer", reply)
    job = run_import(
        catalog, input_file(tmp_path, [{"name": "Регулятор PR460", "product_url": source}])
    )
    row = catalog.report(job)["items"][0]
    previous = catalog.item_detail(row["id"])["understandings"][0]
    assert catalog.reclassify(job, scope="review")["supplier"] == {"selected": 1}
    for expected_count in (2, 1):
        catalog.reclassify(job, apply=True, scope="review")
        assert catalog.store.claim_job(job) == job
        catalog.process(job)
        detail = catalog.item_detail(row["id"])
        assert detail["vlm_requests"] == expected_count
        assert detail["supplier_diagnostic"]["used_vlm"] is (expected_count == 2)
    assert recognized == ["a" * 64]
    assert len(detail["understandings"]) == 2
    assert previous in detail["understandings"]
    with catalog.store.transaction() as unit:
        recent = unit.supplier_enrichments(detail["raw"]["id"], limit=1)[0]
        unit.update(
            "supplier_enrichments", recent["id"], fetched_at=datetime.now(UTC) - timedelta(days=2)
        )
    fetched["content_sha256"] = "b" * 64
    catalog.reclassify(job, apply=True, scope="review")
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    final = catalog.report(job)["items"][0]
    assert final["status"] == "assigned" and final["product_id"] == row["product_id"]
    assert final["category_path"][-1] == "Регуляторы давления воздуха"
    assert recognized == ["a" * 64, "b" * 64]
    assert catalog.reclassify(job, apply=True, scope="review")["eligible"] == 0


@pytest.mark.integration
def test_supplier_failures_and_group_preserve_source_and_manual_decisions(
    catalog, tmp_path, monkeypatch
):
    """Сохраняет ручное решение, подтверждённое изделие и конкретные причины пропуска."""
    base = "https://example.org/"
    rows = [
        {"name": "Датчик DX100", "product_url": base + "conflict"},
        {"name": "Втулка", "product_url": base + "blocked"},
        {"name": "Клапан VK25", "brand": "Марка", "mpn": "VK25", "product_url": base + "group"},
        {"name": "Лампа", "product_url": "http://other.example/parts"},
        {"name": "Модуль", "product_url": base + "manual"},
        {"name": "Контроллер"},
    ]
    original = catalog.inference.mock_answer

    def reply(step, values):
        """Сохраняет исходные строки в состоянии ручной проверки."""
        response = original(step, values)
        if step == 2:
            response["decision"] = {
                "action": "needs_review",
                "cause": "uncertain",
                "suggested_id": None,
            }
        return response

    monkeypatch.setattr(catalog.inference, "mock_answer", reply)
    job = run_import(catalog, input_file(tmp_path, rows))
    before = catalog.report(job)["items"]
    manual_id = before[4]["id"]
    with catalog.store.transaction() as unit:
        manual = unit.get("ingest_job_items", manual_id)
        unit.add(
            "classification_decisions",
            normalized_record_id=manual["normalized_record_id"],
            method="manual",
            selection_type="none",
            status="approved",
            evidence={"manual_action": "leave_uncategorized"},
        )
    seen = []

    def serve(url):
        """Отдаёт подтверждённое расхождение, блокировку и группу с доказанным исходным товаром."""
        seen.append(url)
        if url.endswith("conflict"):
            return parse_page(product_page(url, "DY200", 100), url)
        if url.endswith("blocked"):
            return {"status": "blocked", "reason": "HTTP 403"}
        assert url.endswith("group")
        return {"status": "group", "reason": "Товарная группа"}

    catalog.settings.supplier_enrichment_limit = 2
    monkeypatch.setattr(catalog.supplier, "fetch", serve)
    client = TestClient(create_app(catalog))
    route = f"/api/v1/import-jobs/{job}/reclassify?scope=review"
    preview = client.get(route).json()
    assert preview["eligible"] == 5
    assert preview["supplier"] == {
        "selected": 2,
        "limit": 1,
        "invalid_url": 1,
        "missing_url": 1,
    }
    response = client.post(route)
    assert response.status_code == 202 and response.json()["eligible"] == 5
    monkeypatch.setattr(worker, "build_catalog", lambda settings: catalog)
    assert worker.run(catalog.settings, once=True)["status"] == "worker_once_completed"
    deferred = catalog.report(job)["items"][2]
    assert deferred["supplier"]["selection"] == "limit"
    assert deferred["processing_version"] == before[2]["processing_version"] + 1
    assert base + "group" not in seen

    catalog.settings.supplier_enrichment_limit = 3
    options = Namespace(
        command="reclassify", job_id=job, apply=True, only_remaining=False, scope="review"
    )
    monkeypatch.setattr(catalog_cli, "build_catalog", lambda settings: catalog)
    assert catalog_cli.dispatch_catalog(options, catalog.settings)["queued"]
    assert worker.run(catalog.settings, once=True)["status"] == "worker_once_completed"
    after = catalog.report(job)["items"]
    assert set(seen) == {base + "conflict", base + "blocked", base + "group"}
    assert after[0]["status"] == after[1]["status"] == after[2]["status"] == "needs_review"
    assert "не согласуется" in after[0]["supplier"]["reason"]
    assert after[1]["supplier"]["reason"] == "HTTP 403"
    assert after[2]["product_id"] == before[2]["product_id"]
    assert after[2]["supplier"]["outcome"] == "source_product_preserved"
    assert after[3]["supplier"]["selection"] == "invalid_url"
    assert after[4]["supplier"] is None and after[4]["status"] == before[4]["status"]


@pytest.mark.integration
def test_retry_all_classifies_despite_supplier_budget_and_bad_address(
    catalog, tmp_path, monkeypatch
):
    """Технические ошибки и пригодные строки распределяются при одном чтении страницы."""
    base = "https://example.org/"
    rows = [
        {"name": "Труба архивная А", "product_url": base + "blocked"},
        {"name": "Труба архивная Б", "product_url": "http://example.org/item"},
        {"name": "Труба архивная В", "product_url": base + "technical", "price": "19.00"},
        {"name": "Труба архивная Г", "product_url": base + "deferred"},
        {"name": "QX45", "product_url": base + "unknown"},
        {"name": "Каталог коллекция труб", "product_url": base + "listing"},
    ]
    catalog.index.sync()
    catalog.settings.supplier_enrichment_limit = 1
    target = next(str(row["id"]) for row in catalog.store.categories() if row["name"] == "Трубы")
    original = catalog.inference.mock_answer
    retry = False
    observed = []

    def reply(step, values):
        """Моделирует восстанавливаемый сбой answer_1 и затем выбирает группу труб."""
        if (
            step == 1
            and not retry
            and values["evidence_bundle_json"]["normalized_fields"]["name"] == rows[2]["name"]
        ):
            raise DependencyUnavailable("Проверка модели временно недоступна")
        answer = original(step, values)
        if step == 2:
            answer["decision"] = (
                {"action": "assign_existing", "category_id": target}
                if retry
                else {"action": "needs_review", "cause": "uncertain", "suggested_id": None}
            )
        return answer

    def fetch(url):
        """Для обогащения доступна лишь одна страница, и она отвечает блокировкой."""
        observed.append(url)
        return {"status": "blocked", "reason": "HTTP 403"}

    monkeypatch.setattr(catalog.inference, "mock_answer", reply)
    monkeypatch.setattr(catalog.supplier, "fetch", fetch)
    job = run_import(catalog, input_file(tmp_path, rows))
    before = catalog.report(job)["items"]
    with catalog.store.readonly() as unit:
        prices_before = {row["id"]: row for row in unit.all("price_observations")}
    retry = True
    client = TestClient(create_app(catalog))
    route = f"/api/v1/import-jobs/{job}/reclassify"
    preview = client.get(route).json()
    assert preview == {
        "id": job,
        "eligible": 5,
        "queued": False,
        "supplier": {"selected": 1, "invalid_url": 1, "limit": 2},
    }
    queued = client.post(route).json()
    assert queued == {**preview, "queued": True}
    assert catalog.job(job)["operation_processed"] == 0
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    report = catalog.report(job)
    assigned = report["items"][:4]
    assert all(item["status"] == "assigned" and item["category_id"] == target for item in assigned)
    assert len({item["product_id"] for item in assigned}) == 4
    assert [item["raw_record_id"] for item in report["items"]] == [
        item["raw_record_id"] for item in before
    ]
    with catalog.store.readonly() as unit:
        assert {row["id"]: row for row in unit.all("price_observations")} == prices_before
    assert report["job"]["operation_total"] == report["job"]["operation_processed"] == 5
    assert report["items"][4]["status"] == "needs_review"
    assert catalog.item_detail(before[4]["id"])["vlm_requests"] == 0
    assert report["items"][5]["status"] == "not_product"
    assert catalog.reclassify(job, scope="technical")["eligible"] == 0
    assert observed == [base + "blocked"]


@pytest.mark.integration
@pytest.mark.live
def test_three_supplier_pages_and_shared_models(db_engine, tmp_path):
    """Проверяет ровно три документа и реальную классификацию на отдельном стенде."""
    configured = Settings()
    if not configured.live_smoke_enabled:
        pytest.skip("Предметная проверка выполняется командой bash scripts/test.sh --supplier-live")
    tree_path = Path(".tmp/reports/supplier-taxonomy.json")
    assert tree_path.is_file(), "Нужна read-only выгрузка фактического дерева"
    service = build_catalog(
        configured.model_copy(
            update={
                "inference_mode": "live",
                "job_transport": "postgres",
                "import_item_concurrency": 1,
                "supplier_enrichment_limit": 3,
                "upload_dir": tmp_path / "uploads",
                "qdrant_collection_alias": "product_taxonomy_categories_test_" + uuid4().hex,
            }
        ),
        db_engine,
    )
    tree_count = restore_supplier_tree(service, tree_path)
    report_file = Path(".tmp/reports/supplier-live-classification.json")
    report = {"tree_count": tree_count, "rows": [], "phase": "shared_availability"}
    report_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    service.inference.check_availability()
    report["phase"] = "indexing"
    report_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    service.index.sync()
    source = tmp_path / "ksr.xlsx"
    source.write_bytes(workbook())
    service.ksr.publish(service.ksr.import_file(source, True)["sha256"])
    job = prepare_legacy_supplier_job(service, tmp_path)
    before = service.report(job)["items"]
    with service.store.transaction() as unit:
        original_raw, original_prices = unit.all("raw_records"), unit.all("price_observations")

    assert service.reclassify(job, apply=True, scope="review")["eligible"] == 3
    assert service.store.claim_job(job) == job
    report["phase"] = "reclassification"
    report_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    service.process(job)
    rows = report["rows"]
    for item in service.report(job)["items"]:
        detail = service.item_detail(item["id"])
        rows.append(
            {
                "name": item["name"],
                "status": item["status"],
                "category_id": item["category_id"],
                "category_path": item["category_path"],
                "product_id": item["product_id"],
                "vlm_requests": detail["vlm_requests"],
                "enrichment": detail["supplier_enrichments"],
                "diagnostic": detail["supplier_diagnostic"],
                "reason": detail["classification_reason"],
            }
        )
    with service.store.transaction() as unit:
        report["raw_unchanged"] = original_raw == unit.all("raw_records")
        report["prices_unchanged"] = original_prices == unit.all("price_observations")
        report["group_archived"] = (
            unit.get("products", before[2]["product_id"])["status"] == "retired"
        )
    report["repeat_eligible"] = service.reclassify(job, apply=True, scope="review")["eligible"]
    report["phase"] = "completed"
    report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    first, second, group = rows
    assert first["status"] == second["status"] == "assigned"
    assert first["category_id"] == second["category_id"]
    assert "кабельн" in first["category_path"][-1].casefold()
    assert first["product_id"] != second["product_id"]
    assert (
        first["product_id"] == before[0]["product_id"]
        and second["product_id"] == before[1]["product_id"]
    )
    assert [item["vlm_requests"] for item in rows] == [1, 1, 0]
    assert [item["enrichment"][0]["status"] for item in rows] == ["product", "product", "group"]
    assert (
        group["status"] == "not_product"
        and group["category_id"] is None
        and group["product_id"] is None
    )
    assert report["raw_unchanged"] and report["prices_unchanged"] and report["group_archived"]
    assert report["repeat_eligible"] == 0


def restore_supplier_tree(service, path: Path) -> int:
    """Копирует только категории и утверждённые синонимы в тестовую схему."""
    tree = json.loads(path.read_text(encoding="utf-8-sig"))
    children = defaultdict(list)
    for row in tree["categories"]:
        children[row["parent_id"]].append(row)
    inserted = 0
    level = children[None]
    with service.store.transaction() as unit:
        while level:
            for row in level:
                unit.add("categories", **row)
                inserted += 1
            level = [child for row in level for child in children[row["id"]]]
        for row in tree["aliases"]:
            unit.add("category_aliases", **row)
    assert inserted == len(tree["categories"]) and inserted > 100
    return inserted


def prepare_legacy_supplier_job(service, tmp_path) -> str:
    """Создаёт изолированные аналоги старых строк без подмены решений новой модели."""
    source = input_file(tmp_path, example_rows())
    job = service.upload([(source.name, source)])["job"]["id"]
    service.start(job, "supplier-live:" + job)
    with service.store.transaction() as unit:
        for item in unit.all("ingest_job_items", job_id=UUID(job)):
            norm = unit.get("normalized_records", item["normalized_record_id"])
            product = service.create_provisional(unit, item, norm["attributes"]["fields"])
            unit.attach_offer(item["raw_record_id"], product["id"])
            unit.update(
                "ingest_job_items", item["id"], status="needs_review", product_id=product["id"]
            )
            unit.add(
                "classification_decisions",
                normalized_record_id=norm["id"],
                product_id=product["id"],
                method="none",
                selection_type="none",
                status="needs_review",
                evidence={"reason": "Неполное прежнее распознавание"},
            )
        unit.update("ingest_jobs", job, status="completed_with_issues")
        unit.refresh_counts(job)
    return job
