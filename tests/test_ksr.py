# tests/test_ksr.py
"""Проверяет отдельно нормативное соответствие, транзакции и контрольные точки."""

from io import BytesIO
from time import perf_counter
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.catalog_bootstrap import build_catalog
from app.domain.catalog import CatalogError
from app.domain.resource_matching import resolve_ksr
from app.infrastructure.ksr_xlsx import read_ksr
from app.presentation.api import create_app
from app.settings import Settings
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_catalog_pipeline import input_file, run_import


def workbook(*, orphan=False):
    """Создаёт миниатюрную выгрузку обоих форматов КСР."""
    book = Workbook()
    for sheet, path, short, full, title, unit in (
        (
            book.active,
            [
                "Книга 20: Материалы",
                "Часть 20.2: Изделия",
                "Раздел 20.2.07: Системы",
                "Группа 20.2.07.05: Кабельные лотки",
            ],
            "20.2.07.05-0002",
            "23.65.12.190.20.2.07.05-0002-000",
            "Лоток кабельный 200×100×3000",
            "м",
        ),
        (
            book.create_sheet("Машины"),
            ["Книга 91: Машины", "Раздел 91.01: Механизмы", "Группа 91.01.01: Экскаваторы"],
            "91.01.01-014",
            "28.92.21.110.91.01.01-014-000",
            "Экскаватор гусеничный",
            "маш.-ч",
        ),
    ):
        for row in path:
            sheet.append([row])
        if not orphan or sheet.title == "Машины":
            sheet.append([short, title + " (общее)", unit])
        else:
            sheet.append(["20.2.07.05-0003", "Запасная запись", unit])
        sheet.append([full, title, unit])
        sheet.append(["Сформировано 01.12.2026 10:14"])
    result = BytesIO()
    book.save(result)
    book.close()
    return result.getvalue()


def test_ksr_workbook_preserves_formats():
    """Проверяет ведущие нули, родителя, единицы, разные строки и дату."""
    nodes, resources, counts, date = read_ksr(workbook())
    assert len(nodes) == 7 and len(resources) == 4 and len(counts) == 2
    assert nodes[-1]["parent_code"] == "91.01"
    assert resources[0]["name"] != resources[1]["name"]
    assert resources[1]["short_code"] == resources[0]["code"] == "20.2.07.05-0002"
    assert resources[3]["unit"] == "маш.-ч" and resources[3]["row_number"] == 5
    assert date.isoformat() == "2026-12-01T10:14:00+03:00"
    with pytest.raises(CatalogError, match="отсутствует короткий код"):
        read_ksr(workbook(orphan=True))


def test_exact_ksr_rejects_fabrication_and_conflicts():
    """Сохраняет валидную группу при неподтверждённом исполнении."""
    nodes, resources, _, _ = read_ksr(workbook())
    context = {"version_id": str(uuid4()), "groups": nodes[-4:-3], "resources": resources}
    reply = {
        "ksr": {
            "group_code": nodes[3]["code"],
            "short_code": resources[1]["short_code"],
            "full_code": resources[1]["code"],
        }
    }
    fields = {"name": resources[1]["name"], "unit": "м"}
    assert resolve_ksr(context, reply, fields, {})["resource_code"] == resources[1]["code"]
    for candidate in ({"name": "Лоток кабельный 400×100×3000"}, {"unit": "шт"}):
        result = resolve_ksr(context, reply, {**fields, **candidate}, {})
        assert result["group_code"] == nodes[3]["code"] and result["resource_code"] is None
    assert (
        resolve_ksr(context, {"ksr": {"group_code": "invented"}}, fields, {})["status"]
        == "not_found"
    )


@pytest.mark.integration
def test_ksr_index_and_backfill_resume(catalog, tmp_path, monkeypatch):
    """Тестирует PostgreSQL и Qdrant с mock inference, отмену и продолжение через API."""
    catalog.create_category({"name": "Лоток кабельный", "reason": "Тест"}, "test", "tray")
    catalog.index.sync()
    item = {"name": "Лоток кабельный 200×100×3000", "unit": "м", "price": 200}
    job_id = run_import(catalog, input_file(tmp_path, [item]))
    item_view = catalog.report(job_id)["items"][0]
    assert item_view["category_id"] is not None
    id_before = item_view["product_id"]
    client = TestClient(create_app(catalog))
    source = tmp_path / "ksr.xlsx"
    source.write_bytes(workbook())
    imported = catalog.ksr.import_file(source, True)
    assert catalog.ksr.import_file(source, True)["reused"]
    published = catalog.ksr.publish(imported["sha256"])
    try:
        assert published["points"] == 7
        assert catalog.ksr.publish(imported["sha256"])["reused"]
        search = client.get("/api/v1/ksr/search", params={"q": "20.2.07.05-0002"}).json()
        code = search["resources"][-1]["code"]
        assert len(search["resources"]) == 2
        before = client.get(f"/api/v1/products/{id_before}").json()
        endpoint = f"/api/v1/import-jobs/{job_id}"
        assert client.get(endpoint + "/ksr-backfill").json()["eligible"] == 1
        assert client.post(endpoint + "/ksr-backfill").json()["queued"]
        assert client.post(endpoint + "/cancel").is_success
        assert client.post(endpoint + "/resume").is_success
        assert catalog.store.claim_job(job_id) == job_id
        mock = catalog.inference.mock_answer

        def answer(step, values):
            """Использует ровно один запрос выбора из нормативных кандидатов."""
            assert step == 2 and not values["category_candidates_json"]
            reply = mock(step, values)
            return {**reply, "ksr": {**reply["ksr"], "group_code": "20.2.07.05"}}

        monkeypatch.setattr(catalog.inference, "mock_answer", answer)
        catalog.process(job_id)
        assert catalog.job(job_id)["operation_processed"] == 1
        assert client.get(endpoint + "/ksr-backfill").json()["eligible"] == 0
        after = client.get(f"/api/v1/products/{id_before}").json()
        match = after.pop("resource_matches")[0]
        before.pop("resource_matches")
        assert before == after
        assert match["group_code"] == "20.2.07.05"
        assert match["short_code"] is None and match["full_code"] is None
        assert client.get("/api/v1/products", params={"q": "20.2.07.05"}).json()["total"] == 1
        assert client.get("/api/v1/products", params={"q": code}).json()["total"] == 0
    finally:
        catalog.index.request("DELETE", "/collections/" + published["collection"])


@pytest.mark.integration
def test_automatic_category_is_unique_and_keeps_existing_fifth_level(catalog):
    """Старые глубокие узлы остаются назначаемыми при ограничении на создание."""
    before = catalog.store.categories()
    root = catalog.create_category({"name": "Защитная автоматика", "reason": "Тест"}, "test", "p")
    proposal = {"parent_id": root["id"], "name": "Блоки защиты", "reason": "Коммутация"}
    fields = {"name": "БЗК исп.01 Болид"}
    answer = {"product_type": "Коммутационный блок защиты"}
    with catalog.store.transaction() as unit:
        unit.lock_taxonomy_change()
        new, _ = unit.automatic_category(proposal, fields, answer, None, "mock", 5)
        duplicate, _ = unit.automatic_category(proposal, fields, answer, None, "mock", 5)
        assert duplicate["id"] == new["id"]
        for old in before:
            assert unit.get("categories", old["id"])["parent_id"] == old["parent_id"]
        category = new
        for name in ("Коммутационные блоки", "Промышленные блоки", "Щитовые блоки"):
            child, _ = unit.automatic_category(
                {**proposal, "parent_id": str(category["id"]), "name": name},
                fields,
                answer,
                None,
                "mock",
                5,
            )
            if len(category["path_ids"]) == 4:
                assert child is None
            else:
                assert child is not None
                category = child


@pytest.mark.integration
def test_ksr_live_smoke(catalog, tmp_path):
    """Прогоняет ограниченную предметную выборку на shared-моделях и отдельных SQL/Qdrant."""
    if not Settings().live_smoke_enabled:
        pytest.skip("Запускается отдельно через bash scripts/test.sh --ksr-live")
    service = build_catalog(
        catalog.settings.model_copy(update={"inference_mode": "live"}), catalog.store.engine
    )
    assert service.inference.mode == "live"
    service.inference.check_availability()
    source = tmp_path / "ksr.xlsx"
    source.write_bytes(workbook())
    metadata = service.ksr.import_file(source, True)
    assert service.ksr.publish(metadata["sha256"])["points"] == 7
    for name in ("Кабельные лотки", "Оптические кабели", "Медицинские изделия"):
        service.create_category({"name": name, "reason": "Изолированный тест"}, "test", name)
    service.index.sync()
    names = (
        "Лоток кабельный перфорированный 200×100×3000",
        "Оптический кабель 8 волокон",
        "Лоток почкообразный медицинский",
        "Блок защиты коммутационный БЗК исп.01 Болид",
        "Бордюрная лента ГОФРА Б-10/9",
        "Каталог товаров для дома",
    )
    started = perf_counter()
    job_id = run_import(service, input_file(tmp_path, [{"name": name} for name in names]))
    report = service.report(job_id)
    with service.store.transaction() as unit:
        decisions = unit.all("classification_decisions")
        calls = sum(row["evidence"].get("vlm_requests", 0) for row in decisions)
    print(
        {
            "seconds": round(perf_counter() - started, 2),
            "vlm_requests_in_decisions": calls,
            "rows": [
                (name, row["status"], row["category_id"])
                for name, row in zip(names, report["items"], strict=True)
            ],
        }
    )
    medical = report["items"][2]
    categories = {str(row["id"]): row["name"] for row in service.store.categories()}
    assert categories.get(medical["category_id"]) not in {
        "Кабельные лотки",
        "Аксессуары для ванной комнаты",
    }
    assert report["items"][-1]["status"] != "assigned"
    assert report["job"]["processed_count"] == len(names)
