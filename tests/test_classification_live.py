# tests/test_classification_live.py
"""Сравнивает одну предметную выборку на реальном VLM с отдельными SQL и Qdrant."""

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import UUID

import pytest

from app.catalog_bootstrap import build_catalog
from app.domain.catalog import evidence_bundle
from app.settings import Settings
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_catalog_pipeline import input_file
from tests.test_ksr import workbook

pytestmark = [pytest.mark.integration, pytest.mark.live]

CONTROL_NAMES = (
    "Воздушный клапан для круглых каналов LuftMeer LM DUCT R 250 /V.1",
    "Труба водопроводная ПВХ 110 мм",
    "Труба медная общего назначения 15 мм",
    "Труба медная для кондиционирования 1/4 дюйма",
    "Труба капиллярная из нержавеющей стали",
    "Клей для труб ПВХ",
    "Клапан запорный для водоснабжения",
    "Полка монтажная для серверной стойки 19″",
    "Разъём RJ45 для витой пары",
    "Блок защиты коммутационный БЗК исп.01 Болид",
    "Бордюрная лента ГОФРА Б-10/9",
    "Клапан противопожарный огнезадерживающий",
    "Лоток кабельный перфорированный металлический 200×100×3000",
    "Лоток почкообразный медицинский",
)


def prepare_categories(service):
    """Воссоздаёт конкурирующие узкие ветки, широкие родители и нормативные кандидаты."""
    for name, children in {
        "Вентиляция и кондиционирование": [
            "Пластиковые воздуховоды",
            "Трубы для кондиционирования",
        ],
        "Трубы и фитинги": ["Трубы ПВХ", "Медные трубы", "Нержавеющие трубы"],
        "Противопожарное оборудование": ["Пожарная арматура", "Пожарные клапаны"],
        "Электромонтаж": ["Кабельные лотки", "Разъёмы RJ45"],
        "Медицинские изделия": ["Медицинские лотки"],
        "Сетевое оборудование": ["Серверные стойки 19″"],
        "Сад и благоустройство": ["Бордюры"],
    }.items():
        parent = service.create_category({"name": name, "reason": "Фикстура"}, "test", name)
        for child in children:
            service.create_category(
                {"name": child, "parent_id": parent["id"], "reason": "Фикстура"}, "test", child
            )
    service.index.sync()


def test_live_classification_control(catalog, tmp_path, monkeypatch):
    """Измеряет фактические обращения, назначения, открытия веток и время по каждой строке."""
    if not Settings().live_smoke_enabled:
        pytest.skip("Отдельная проверка bash scripts/test.sh --classification-live")
    service = build_catalog(
        catalog.settings.model_copy(update={"inference_mode": "live"}), catalog.store.engine
    )
    service.inference.check_availability()
    prepare_categories(service)
    xlsx = tmp_path / "ksr.xlsx"
    xlsx.write_bytes(workbook())
    imported = service.ksr.import_file(xlsx, True)
    service.ksr.publish(imported["sha256"])
    names = CONTROL_NAMES[:1] if os.environ.get("CLASSIFICATION_LUFTMEER_ONLY") else CONTROL_NAMES
    path = input_file(
        tmp_path,
        [
            {"name": name, "unit": "м" if name.startswith(("Труба", "Лоток кабельный")) else "шт"}
            for name in names
        ],
    )
    job = service.upload([(path.name, path)])["job"]["id"]
    service.start(job, "test-0361")
    assert service.store.claim_job(job) == job
    with service.store.transaction() as unit:
        items = unit.all("ingest_job_items", job_id=UUID(job))
        first = min(items, key=lambda row: row["row_number"])
        norm = unit.get("normalized_records", first["normalized_record_id"])
    saved = Path(".tmp/reports/stage0361-luftmeer-understanding.json")
    values = {
        "evidence_bundle_json": evidence_bundle(
            str(norm["id"]),
            {"fields": norm["attributes"]["fields"]},
            norm["attributes"]["locator"],
            service.settings.inference_max_input_chars,
        )
    }
    if saved.exists():
        fixture = json.loads(saved.read_text(encoding="utf-8"))
        assert fixture["name"] == CONTROL_NAMES[0]
        recognized = fixture["answer"]
    else:
        recognized = {
            **service.inference.mock_answer(1, values),
            "product_type": "Воздушный клапан для круглых вентиляционных каналов",
            "purpose": "Управление потоком воздуха в вентиляционном канале",
        }
    assert recognized["status"] == "recognized"
    with service.store.transaction() as unit:
        unit.save_understanding(
            norm["id"],
            service.inference.provenance(1, values),
            {
                "answer_json": recognized,
                "raw_response_text": json.dumps(recognized, ensure_ascii=False),
            },
        )

    current = ContextVar("classification_comparison_item", default=None)
    measurements = {}
    original_budget, original_process = service.inference.budget, service.process_item

    @contextmanager
    def count_requests():
        """Считает все попытки внутри бюджетного контекста одной строки."""
        with original_budget() as usage:
            try:
                yield usage
            finally:
                if row := current.get():
                    measurements[row]["calls"] = usage["vlm_requests"]

    def timed_process(item):
        """Измеряет время обработки отдельной позиции, включая поиск кандидатов."""
        key = str(item["id"])
        token = current.set(key)
        started = perf_counter()
        measurements[key] = {"calls": 0}
        try:
            original_process(item)
        finally:
            measurements[key]["seconds"] = round(perf_counter() - started, 3)
            current.reset(token)

    monkeypatch.setattr(service.inference, "budget", count_requests)
    monkeypatch.setattr(service, "process_item", timed_process)
    started = perf_counter()
    service.process(job)
    total = perf_counter() - started
    report = service.report(job)
    with service.store.transaction() as unit:
        automatic = [
            row for row in unit.all("category_origins") if row["origin"] in {"ksr", "automatic"}
        ]
        matches = {str(row["product_id"]): row for row in unit.all("product_resource_matches")}
    tree = {str(row["id"]): row["path_names"] for row in service.store.categories()}
    rows = []
    for name, item in zip(names, report["items"], strict=True):
        ksr = matches.get(item["product_id"], {})
        rows.append(
            {
                "name": name,
                "status": item["status"],
                "path": tree.get(item["category_id"]),
                "ksr_group": ksr.get("group_code"),
                "ksr_resource": ksr.get("resource_code"),
                **measurements[item["id"]],
            }
        )
    tag = os.environ.get("CLASSIFICATION_COMPARISON_TAG", "current")
    summary = {
        "version": tag,
        "mode": "live",
        "vlm_requests": sum(row["calls"] for row in rows),
        "mean_seconds": round(mean(row["seconds"] for row in rows), 3),
        "max_seconds": max(row["seconds"] for row in rows),
        "total_seconds": round(total, 3),
        "assigned": sum(row["status"] == "assigned" for row in rows),
        "technical": report["job"]["technical_error_count"],
        "created_categories": len(automatic),
        "rows": rows,
    }
    filename = Path(".tmp/reports") / f"stage0361-live-{tag}.json"
    filename.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    assert report["job"]["processed_count"] == len(names)
    if tag != "baseline":
        assert rows[0]["calls"] <= 2
        assert all(row["calls"] <= 3 for row in rows)
        if len(rows) > 1:
            medium = " ".join(rows[-1]["path"] or []).casefold()
            assert "кабель" not in medium and "ванн" not in medium
        valve = " ".join(rows[0]["path"] or []).casefold()
        assert "пластиковые воздуховоды" not in valve
        if len(rows) == 1:
            assert rows[0]["calls"] == 1 and rows[0]["status"] == "assigned"
            assert len(rows[0]["path"]) == len(set(rows[0]["path"]))
