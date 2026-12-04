# tests/test_source_publication.py
"""Проверки публикации, цен и восстановления в существующем каталоге."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from playwright.sync_api import expect, sync_playwright

from app.application.source_groups import Group, SourceGroups, category_names
from app.application.source_import import SourceCanceled
from app.application.source_publication import SourcePublication
from app.catalog_bootstrap import build_catalog
from app.domain.catalog import ConflictError
from app.domain.product_identity import identity_profile
from app.domain.source_publication import group_signature, group_terms, group_words, next_source_run
from app.presentation.api import create_app
from app.settings import Settings
from tests.test_catalog_browser import browser_workspace as browser_workspace
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_santech_source import fake_download, process_next


def price_book(path, date, products, *, mpn=False):
    """Создаёт синтетическую выгрузку с измеримыми изменениями между версиями."""
    book = Workbook()
    sheet = book.active
    sheet.append([f"Прайс от {date}"])
    sheet.append(
        [
            "ЕНС",
            "JDE",
            "Артикул производителя" if mpn else "Артикул",
            "Название",
            "Бренд",
            "Цена с НДС",
            "Цена без НДС",
            "Ед. изм.",
        ]
    )
    sheet.append(["Товарное направление - Стройматериалы"])
    sheet.append(["Товарная категория - Смеси"])
    sheet.append(["Цемент"])
    for row in products:
        sheet.append(row)
    book.save(path)
    return path


def regular_rows(price="130.50", *, article="MIX-001", name="Цемент Вектор MIX-001"):
    """Возвращает одно известное и одно самостоятельное изделие."""
    return [
        ["100", "110", article, name, "Вектор", price, "110", "шт."],
        ["200", "220", "MIX-200", "Цемент Вектор MIX-200", "Вектор", "По запросу", None, "шт."],
    ]


def test_schedule_utc_and_group_identity():
    """Проверяет регулярный четверг и сохранение функциональных отличий устройств."""
    source = {
        "enabled": True,
        "schedule_enabled": True,
        "published_snapshot_id": "fixture",
        "schedule_minute_utc": 300,
        "schedule_weekday": 3,
        "schedule_period": "weekly",
    }
    winter = datetime(2026, 12, 2, 10, tzinfo=UTC)
    summer = datetime(2027, 6, 2, 10, tzinfo=UTC)
    assert next_source_run(source, winter) == datetime(2026, 12, 3, 5, tzinfo=UTC)
    assert next_source_run(source, summer) == datetime(2027, 6, 3, 5, tzinfo=UTC)
    assert next_source_run({**source, "published_snapshot_id": None}, winter) is None
    one = {
        "fields": {"name": "Анемостат DLVR ERA", "brand": "ERA"},
        "category_path": ["Вентиляция", "Анемостат DLVR ERA"],
    }
    alternate = {
        "fields": {"name": "Анемостат DSV ERA", "brand": "ERA"},
        "category_path": ["Вентиляция", "Анемостат DSV ERA"],
    }
    assert group_signature(one)[1:] == group_signature(alternate)[1:] == ("анемостат", True)
    assert group_terms(group_words("Блок кассетный")) != group_terms(group_words("Блок настенный"))
    mixed = {**one, "fields": {"name": "Кассетный кондиционер"}}
    assert group_signature(mixed)[2] is False


def test_group_type_requires_product_subject():
    """Назначение всего оборудования не переносится на детали, названные после «для»."""
    name = "Погружные насосы"
    terms = group_terms(group_words(name))
    lookup = {terms: {"pumps": {"path_names": ["Насосное оборудование", name]}}}
    row = {
        "fields": {"name": "Кронштейн для погружного насоса"},
        "category_path": ["Водоснабжение", name],
    }
    assert SourceGroups.match_row(row, lookup) is None
    assert SourceGroups.match_row({**row, "fields": {"name": "Насос погружной"}}, lookup) == "pumps"


def test_group_preserves_model_qualifiers_and_requires_scope_for_broad_type():
    """Учитывает канальное исполнение, перечисленные типы и назначение бытовой ветки."""
    rows = [
        ("duct", ["Инженерные системы", "Вентиляция", "Вентиляторы канальные"]),
        ("cooling", ["Инженерные системы", "Охлаждение", "Вентиляторы"]),
        ("anemo", ["Инженерные системы", "Вентиляция", "Диффузоры и анемостаты"]),
        ("switch", ["Электрика", "Розетки, выключатели", "Выключатели"]),
        ("kits", ["Электрика", "Коммуникационное оборудование", "Беспроводные мосты и комплекты"]),
        (
            "appliances",
            [
                "Инженерные системы",
                "Водоснабжение",
                "Краны и вентили для подключения бытовой техники",
            ],
        ),
    ]
    lookup, _ = category_names(
        [
            {
                "id": key,
                "name": path[-1],
                "path_names": path,
                "aliases": [],
                "semantic_exclusions": None,
                "review_status": "approved",
                "is_active": True,
                "ancestors_active": True,
                "is_assignable": True,
            }
            for key, path in rows
        ]
    )
    ventilation = ["Вентиляционное оборудование", "Вентиляция"]
    assert (
        SourceGroups.match_row(
            {
                "fields": {"name": "Вентилятор канальный центробежный D100"},
                "category_path": [*ventilation, "Вентилятор канальный центробежный PRO"],
            },
            lookup,
        )
        == "duct"
    )
    assert (
        SourceGroups.match_row(
            {
                "fields": {"name": "Анемостат D100 ERA 10АПП", "brand": "ERA"},
                "category_path": [*ventilation, "Анемостат АПП ERA"],
            },
            lookup,
        )
        == "anemo"
    )
    assert (
        SourceGroups.match_row(
            {
                "fields": {"name": "Выключатель поплавковый 3 м Grundfos"},
                "category_path": ["Насосы", "Автоматика насосов", "Выключатель поплавковый"],
            },
            lookup,
        )
        is None
    )
    assert (
        SourceGroups.match_row(
            {
                "fields": {"name": "Комплект поплавковых выключателей MS1"},
                "category_path": [
                    "Насосы и насосное оборудование",
                    "Автоматика насосов",
                    "Комплект поплавковых выключателей",
                ],
            },
            lookup,
        )
        is None
    )
    assert (
        SourceGroups.match_row(
            {
                "fields": {"name": "Кран шаровой латунный с электроприводом"},
                "category_path": [
                    "Запорная арматура и электроприводы",
                    "Краны шаровые латунные",
                    "Кран шаровой с электроприводом",
                ],
            },
            lookup,
        )
        is None
    )


def test_directory_locks_follow_same_order_for_different_supplier_rows():
    """Порядок блокировок марок и производителей не зависит от очередности товаров."""
    facts = [
        identity_profile({"brand": "Якорь", "manufacturer": "Бриз"}),
        identity_profile({"brand": "Альфа", "manufacturer": "Абсолют"}),
    ]
    observed = []

    def acquire(directory, name):
        """Фиксирует вызовы общего справочника в порядке захвата блокировок."""
        observed.append((directory, name))
        return name

    unit = SimpleNamespace(directory_candidate=acquire)
    products = [{"attributes": {"identity_profile": profile}} for profile in facts]
    SourcePublication.resolve_directories(unit, products)
    assert observed == [
        ("brands", "Альфа"),
        ("brands", "Якорь"),
        ("manufacturers", "Абсолют"),
        ("manufacturers", "Бриз"),
    ]
    assert products[0]["brand_id"] == "Якорь" and products[0]["manufacturer_id"] == "Бриз"


@pytest.mark.integration
def test_incremental_publication_immutable_prices_and_recognized_card(
    catalog, tmp_path, monkeypatch
):
    """Прайсы проходят через общий worker, сохраняя UUID, исходники и две цены."""
    service = catalog.source_import
    service.root = tmp_path / "accepted"
    source_id = service.source_id("santech")
    client = TestClient(create_app(catalog))
    path = tmp_path / "price.xlsx"
    category = next(row for row in catalog.store.categories() if row["name"] == "Цемент")
    fields = {"name": "Цемент профессиональный Вектор MIX-001", "brand": "Вектор", "mpn": "MIX-001"}
    with catalog.store.transaction() as unit:
        known = unit.add(
            "products",
            canonical_name=fields["name"],
            status="identified",
            category_id=category["id"],
        )
        unit.remember_identity(known["id"], identity_profile(fields))

    def forbidden(*_args, **_kwargs):
        """Цена и подтверждённое соответствие не зависят от inference или Qdrant."""
        pytest.fail("Обнаружен недопустимый запрос к AI или Qdrant")

    monkeypatch.setattr(catalog.inference, "answer", forbidden)
    monkeypatch.setattr(catalog.inference, "embed", forbidden)
    monkeypatch.setattr(catalog.index, "candidates", forbidden)
    price_book(path, "20.11.2026", regular_rows())
    accepted = process_next(catalog, service.submit_local("santech", path))
    first = UUID(accepted["run"]["counters"]["snapshot_id"])
    published = process_next(catalog, service.submit(source_id, "publish"))
    assert published["run"]["counters"]["result"] == "published"
    assert published["run"]["counters"]["publication"]["matched_products"] == 1
    with catalog.store.readonly() as unit:
        offers = {row["source_offer_key"]: row for row in unit.all("offers")}
        assert offers["100"]["product_id"] == known["id"]
        assert offers["200"]["product_id"] != known["id"]
        initial_ids = {row["id"] for row in unit.all("raw_records")}
        initial_norms = {row["id"] for row in unit.all("normalized_records")}
    price_book(path, "21.11.2026", list(reversed(regular_rows())))
    process_next(catalog, service.submit_local("santech", path))
    repeated = process_next(catalog, service.submit(source_id, "publish"))
    assert repeated["run"]["counters"]["publication"]["unchanged"] == 2
    with catalog.store.readonly() as unit:
        assert initial_ids == {row["id"] for row in unit.all("raw_records")}
        assert initial_norms == {row["id"] for row in unit.all("normalized_records")}
        assert len(unit.all("price_observations")) == 2
    assert service.snapshot(first, 0, 2)["items"][0]["payload"]["price_date"] == "2026-11-20"
    price_book(path, "22.11.2026", regular_rows("140.70"))
    fake_download(catalog, monkeypatch, path)
    updated = process_next(catalog, service.submit(source_id, "update"))
    assert updated["run"]["counters"]["publication"]["price_only"] == 1
    product = client.get(f"/api/v1/products/{known['id']}/offers").json()["items"][0]
    assert product["supplier_ens"] == "100" and product["id"] == str(offers["100"]["id"])
    assert product["supplier_jde"] == "110" and product["supplier_article"] == "MIX-001"
    assert Decimal(product["price_history"][0]["amount_with_vat"]) == Decimal("140.70")
    assert Decimal(product["price_history"][0]["amount_without_vat"]) == Decimal("110")
    assert product["price_history"][1]["valid_to"] is not None
    price_book(path, "23.11.2026", regular_rows("999", article="WRONG-003", name="Тройник Вектор"))
    result = process_next(catalog, service.submit(source_id, "update"))
    assert result["run"]["counters"]["publication"]["conflict"] == 1
    assert client.get(f"/api/v1/products/{known['id']}/offers").json()["items"][0] == product
    search = client.get("/api/v1/products", params={"q": "110"}).json()
    assert [product["id"] for product in search["items"]] == [str(known["id"])]


@pytest.mark.integration
def test_resume_rolled_back_publication_and_schedule_once(catalog, tmp_path, monkeypatch):
    """Откат порции не создаёт дубли, пропущенное расписание ставится только один раз."""
    service = catalog.source_import
    service.root = tmp_path / "accepted"
    source_id = service.source_id("santech")
    path = price_book(tmp_path / "price.xlsx", "20.11.2026", regular_rows())
    process_next(catalog, service.submit_local("santech", path))
    queued = service.submit(source_id, "publish")
    original = service.publication.repository.write

    def stop_after_write(unit, values):
        """Прерывается после SQL-операций, прежде чем фиксируется курсор той же порции."""
        original(unit, values)
        raise SourceCanceled

    with monkeypatch.context() as patch:
        patch.setattr(service.publication.repository, "write", stop_after_write)
        stopped = process_next(catalog, queued)
    assert stopped["job"]["status"] == "canceled"
    with catalog.store.readonly() as unit:
        assert not unit.all("offers") and not unit.all("products")
    with pytest.raises(ConflictError, match="прерванную публикацию"):
        service.submit(source_id, "publish")
    restarted = build_catalog(catalog.settings, catalog.store.engine)
    service = restarted.source_import
    done = process_next(restarted, service.resume(queued["job"]["id"]))
    assert done["run"]["counters"]["publication"]["new_products"] == 2
    due = datetime(2026, 11, 26, 5, tzinfo=UTC)
    with catalog.store.transaction() as unit:
        unit.update("sources", source_id, schedule_enabled=True, schedule_next_at=due)
    assert service.schedule(due) == 1
    assert service.schedule(due) == 0
    with catalog.store.readonly() as unit:
        assert unit.get("sources", source_id)["schedule_next_at"] == datetime(
            2026, 12, 3, 5, tzinfo=UTC
        )
    with pytest.raises(ConflictError, match="уже проверяется"):
        service.submit(source_id, "update")


@pytest.mark.integration
def test_disappearance_restoration_and_incomplete_update(catalog, tmp_path, monkeypatch):
    """Вернувшийся ЕНС сохраняет Offer и восстанавливает интервал даже при том же raw."""
    service = catalog.source_import
    service.root = tmp_path / "accepted"
    source_id = service.source_id("santech")
    path = tmp_path / "price.xlsx"
    rows = [
        [
            str(n),
            str(n + 10000),
            f"A-{n}",
            f"Цемент MIX-{n} Вектор",
            "Вектор",
            "19.00",
            "15.00",
            "шт.",
        ]
        for n in range(100, 110)
    ]
    fake_download(catalog, monkeypatch, path)
    price_book(path, "20.11.2026", rows)
    process_next(catalog, service.submit(source_id, "update"))
    with catalog.store.readonly() as unit:
        offer = unit.all("offers", source_offer_key="100")[0]
    price_book(path, "21.11.2026", rows[:2])
    result = process_next(catalog, service.submit(source_id, "update"))
    assert result["run"]["counters"]["result"] == "confirmation_required"
    with catalog.store.readonly() as unit:
        assert unit.get("offers", offer["id"])["status"] == "active"
    price_book(path, "22.11.2026", rows[1:])
    result = process_next(catalog, service.submit(source_id, "update"))
    assert result["run"]["counters"]["publication"]["disappeared"] == 1
    with catalog.store.readonly() as unit:
        assert unit.get("offers", offer["id"])["status"] == "unavailable"
    price_book(path, "23.11.2026", rows)
    result = process_next(catalog, service.submit(source_id, "update"))
    assert result["run"]["counters"]["publication"]["restored"] == 1
    with catalog.store.readonly() as unit:
        stored = unit.get("offers", offer["id"])
        assert stored["product_id"] == offer["product_id"] and stored["status"] == "active"
        observations = unit.all("price_observations", offer_id=offer["id"])
        assert len(observations) == 2 and len({row["raw_record_id"] for row in observations}) == 1
        intervals = unit.all("price_history", offer_id=offer["id"])
        assert len(intervals) == 2 and sum(row["valid_to"] is None for row in intervals) == 1


@pytest.mark.integration
def test_parallel_publication_reuses_confirmed_issuer_mpn(catalog, tmp_path):
    """Два источника пишут разные предложения одной карточки под общими identity locks."""
    service = catalog.source_import
    service.root = tmp_path / "accepted"
    source_id = service.source_id("santech")
    second = service.save(
        {
            "name": "Поставщик стенда",
            "base_url": "https://example.org/",
            "publication_url": "https://example.org/catalog",
            "kind": "price_file",
            "adapter_key": "santech",
            "enabled": True,
        }
    )
    path = price_book(tmp_path / "price.xlsx", "20.11.2026", regular_rows()[:1], mpn=True)
    for sid in (source_id, second["id"]):
        with path.open("rb") as stream:
            process_next(catalog, service.submit(sid, "import", stream=stream, filename=path.name))
    jobs = [service.submit(sid, "publish") for sid in (source_id, second["id"])]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(process_next, catalog, report) for report in jobs]
        assert all(
            future.result()["run"]["counters"]["result"] == "published" for future in futures
        )
    with catalog.store.readonly() as unit:
        assert len(unit.all("products")) == 1
        assert len(unit.all("offers")) == 2
        assert len(unit.all("product_identifiers", status="confirmed")) == 1


@pytest.mark.integration
def test_group_approval_creates_category_and_rejects_global_duplicate(catalog):
    """Применяет предложение оператора и защищает всё дерево от дублирования."""
    service = catalog.source_import
    source_id = service.source_id("santech")
    parent = next(row for row in catalog.store.categories() if row["name"] == "Инженерные системы")
    with catalog.store.transaction() as unit:
        ids = {}
        for name in ("Цемент", "Анемостаты"):
            row = unit.add(
                "category_source_mappings",
                source_id=source_id,
                external_category_key=name,
                status="ambiguous",
                evidence={
                    "goods_type": name,
                    "brands": [],
                    "coherent": True,
                    "proposal": {
                        "path": [name],
                        "parent_id": str(parent["id"]),
                        "reason": "Синтетический план",
                    },
                    "inference": {"model_revision": "fixture"},
                },
            )
            ids[name] = row["id"]
    client = TestClient(create_app(catalog))
    base = f"/api/v1/supplier-sources/{source_id}/groups"
    duplicate = client.post(f"{base}/{ids['Цемент']}/approve", json={"create": True})
    assert duplicate.status_code == 400 and "глобальный аналог" in duplicate.json()["detail"]
    created = client.post(f"{base}/{ids['Анемостаты']}/approve", json={"create": True})
    assert created.status_code == 200, created.json()
    assert created.json()["path"][-1] == "Анемостаты"
    with catalog.store.readonly() as unit:
        mapping = unit.get("category_source_mappings", ids["Анемостаты"])
        assert mapping["approved_by"] == "operator"
        assert mapping["evidence"]["created_categories"] == [created.json()["category_id"]]


@pytest.mark.integration
@pytest.mark.e2e
def test_publication_browser_actions(browser_workspace, tmp_path):
    """Проверяет расписание, доступность кнопок, F5 и карточку через HTTP."""
    service, address = browser_workspace
    service.source_import.root = tmp_path / "accepted"
    path = price_book(tmp_path / "price.xlsx", "20.11.2026", regular_rows())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1024, "height": 780})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(address + "/trusted-sites")
        page.get_by_role("button", name="Редактировать").click()
        expect(page.locator("input[name=schedule_time]")).to_have_value("05:00")
        page.locator("input[name=schedule_enabled]").check()
        page.get_by_role("button", name="Сохранить").click()
        expect(page.locator("#source-fields")).to_contain_text("Включено")
        page.screenshot(path=".tmp/browser/stage05-trusted.png", full_page=True)
        page.goto(address + "/update")
        publish = page.get_by_role("button", name="Опубликовать каталог")
        expect(publish).to_be_disabled()
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Загрузить прайс вручную").click()
        chooser.value.set_files(path)
        expect(page.locator("#source-progress-label")).to_contain_text("В очереди")
        identifier = service.store.claim_job()
        assert identifier
        service.process(identifier)
        page.reload()
        expect(publish).to_be_enabled()
        publish.click()
        expect(page.locator("#source-progress-label")).to_contain_text("В очереди")
        identifier = service.store.claim_job()
        assert identifier
        service.process(identifier)
        page.reload()
        expect(page.locator("#source-progress-label")).to_contain_text("Публикация завершена")
        expect(page.locator("#source-stats")).to_contain_text("Новых предложений")
        expect(page.locator("#source-result-meta")).to_contain_text("Из принятого снимка")
        Path(".tmp/browser").mkdir(parents=True, exist_ok=True)
        page.screenshot(path=".tmp/browser/stage05-update.png", full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(address + "/")
        page.get_by_role("button", name="Цемент Вектор MIX-001").click()
        expect(page.locator("#catalog-offers")).to_contain_text("ЕНС 100")
        expect(page.locator("#catalog-offers")).to_contain_text("с НДС")
        expect(page.locator("#catalog-offers")).to_contain_text("без НДС")
        page.screenshot(path=".tmp/browser/stage05-product.png", full_page=True)
        assert not errors
        browser.close()


@pytest.mark.integration
def test_supplier_groups_live(catalog):
    """Проверяет реальный запрос answer_2 и индекс 4096-мерной модели на малой выборке."""
    if not Settings().live_smoke_enabled:
        pytest.skip("Используйте bash scripts/test.sh --source-groups-live")
    settings = Settings(inference_mode="live", qdrant_collection_alias=catalog.index.alias)
    service = build_catalog(settings, catalog.store.engine)
    parent = next(row for row in service.store.categories() if row["name"] == "Инженерные системы")
    for name in ("Анемостаты", "Вентиляционные клапаны", "Погружные насосы"):
        service.create_category(
            {"name": name, "parent_id": str(parent["id"]), "reason": "Фикстура групп"},
            "test",
            name,
        )
    index = service.index.sync()
    assert index["status"] == "ready" and index["embedded"] > 0
    assert not index["embedding_model_revision"].startswith("mock")
    groups = [
        Group(
            "анемостат вентиляционный",
            ["Вентиляция", "Распределение воздуха"],
            True,
            count=2,
            examples=["Анемостат DLVR ERA", "Анемостат DSV ERA"],
        ),
        Group(
            "насос погружной",
            ["Водоснабжение", "Насосное оборудование"],
            True,
            count=1,
            examples=["Насос погружной колодезный"],
        ),
        Group(
            "клапан обратный вентиляционный",
            ["Вентиляция", "Клапаны"],
            True,
            count=1,
            examples=["Клапан вентиляционный для воздуховода"],
        ),
    ]
    stats = Counter()
    for group in groups:
        result = service.source_import.publication.groups.analyze(group, stats)
        assert not result["inference"]["technical_failure"], result
        assert result["inference"]["candidates"], result
        print(group.title, result["suggested_id"], result["inference"]["reason"], flush=True)
    assert stats["vlm_requests"] == stats["search_calls"] == len(groups)
    print(dict(stats), index["embedding_model_revision"], index["embedded"], flush=True)
