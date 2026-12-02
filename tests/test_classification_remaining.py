# tests/test_classification_remaining.py
"""Повторная классификация девяти строк AITIM-200 через штатное сохранённое задание."""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.catalog_bootstrap import build_catalog
from app.domain.catalog import evidence_bundle
from app.settings import Settings
from tests.catalog_fixture import restore_categories
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_catalog_pipeline import input_file
from tests.test_ksr import workbook

REMAINING = {
    51: "Лоток почкообразный",
    53: "Лоток теплотрассный Л16-3/2",
    61: "Лоток листовой 35062",
    62: "Лоток листовой 35064",
    87: "Лоток теплотрассы Л 7д-8",
    88: "ЛОТОК ТЕПЛОТРАСС Л 16-11",
    96: "Лоток теплотрассы Л 16-3 1580х900",
    175: "КОНТАКТЫ РАЗРЫВНЫЕ (ДУГОГАСИТЕЛЬНЫЕ) ДЛЯ ВЫКЛЮЧАТЕЛЕЙ АВМ",
    189: "Аварийный трос. выключатель АТВ-70П02 АТВ-7002",
}
HEATING = {53, 87, 88, 96}
PARTIAL = {61, 62}
PREVIOUS_GAPS = HEATING | {175}


def completed_job(service, tmp_path, recognition):
    """Готовит старое задание с сохранёнными распознаваниями и прежними статусами."""
    source = input_file(tmp_path, [{"name": name} for name in REMAINING.values()])
    job = service.upload([(source.name, source)])["job"]["id"]
    service.start(job, "stage0362:" + job)
    with service.store.transaction() as unit:
        items = sorted(
            unit.all("ingest_job_items", job_id=UUID(job)), key=lambda i: i["row_number"]
        )
        for row, item in zip(REMAINING, items, strict=True):
            norm = unit.get("normalized_records", item["normalized_record_id"])
            provenance, answer = recognition(row, norm)
            understanding = unit.save_understanding(
                norm["id"],
                provenance,
                {
                    "answer_json": answer,
                    "raw_response_text": json.dumps(answer, ensure_ascii=False),
                },
            )
            product_id = None
            if row not in PARTIAL:
                product = service.create_provisional(
                    unit,
                    item,
                    norm["attributes"]["fields"],
                    answer,
                    understanding_id=str(understanding),
                )
                product_id = product["id"]
                unit.attach_offer(item["raw_record_id"], product_id)
            unit.update(
                "ingest_job_items",
                item["id"],
                product_id=product_id,
                status="taxonomy_gap" if row in PREVIOUS_GAPS else "needs_review",
            )
        unit.update("ingest_jobs", job, status="completed_with_issues")
        unit.refresh_counts(job)
    return job


def run_remaining(service, job):
    """Выполняет повтор через обычную очередь и читает SQL-аудит всех результатов."""
    assert service.reclassify(job, apply=True)["eligible"] == len(REMAINING)
    assert service.store.claim_job(job) == job
    service.process(job)
    paths = {str(row["id"]): row["path_names"] for row in service.store.categories()}
    rows = {}
    for number, item in zip(REMAINING, service.report(job)["items"], strict=True):
        detail = service.item_detail(UUID(item["id"]))
        decision = detail["decisions"][-1]
        evidence = decision["evidence"]
        rows[number] = {
            "name": item["name"],
            "status": item["status"],
            "product_id": item["product_id"],
            "category_id": item["category_id"],
            "path": paths.get(item["category_id"]),
            "vlm_requests": detail["vlm_requests"],
            "reason": evidence["reason"],
            "answer_2": evidence.get("answer_2"),
            "proposal_outcome": evidence.get("proposal_outcome"),
        }
    return rows


def assert_shared_heating(rows):
    """Проверяет единый узел теплотрасс и самостоятельный Product каждого исполнения."""
    heating = [rows[number] for number in HEATING]
    assert all(row["status"] == "assigned" for row in heating)
    assert len({row["category_id"] for row in heating}) == 1
    assert len({row["product_id"] for row in heating}) == 4
    path = " ".join(heating[0]["path"]).casefold()
    assert "тепл" in path and "кабел" not in path


@pytest.mark.integration
def test_aitim_remaining_reuses_partial_recognition_and_creates_category(
    catalog, tmp_path, monkeypatch
):
    """Проверяет все девять строк, раздельные списки UUID и переиспользование одной ветки."""
    parent = catalog.create_category(
        {"name": "Теплоснабжение", "reason": "Фикстура", "is_assignable": False}, "test", "heating"
    )
    other = catalog.create_category(
        {"name": "Электротехника", "reason": "Фикстура", "is_assignable": False},
        "test",
        "electrical",
    )
    original = catalog.inference.mock_answer
    heating_labels = ("Лотки теплотрассные", "Лотки для теплотрасс")
    numbers = {name: number for number, name in REMAINING.items()}

    def recognition(number, norm):
        """Воссоздаёт сохранённый тип без ввода неизвестных артикула и производителя."""
        values = {
            "evidence_bundle_json": evidence_bundle(
                str(norm["id"]),
                {"fields": norm["attributes"]["fields"]},
                norm["attributes"]["locator"],
                catalog.settings.inference_max_input_chars,
            )
        }
        answer = original(1, values)
        if number in PARTIAL:
            answer.update(status="insufficient_evidence", product_type=None, generic_type="Лоток")
        else:
            answer.update(status="recognized", product_type=REMAINING[number])
        return catalog.inference.provenance(1, values), answer

    def selection(step, values):
        """Отрабатывает только answer_2 и подтверждает недоступность родителя для назначения."""
        assert step == 2
        context = values["answer_1_json"]
        assert parent["id"] in {row["category_id"] for row in context["category_parents"]}
        assert parent["id"] not in {
            row["category_id"] for row in values["category_candidates_json"]
        }
        number = numbers[context["source_product_name"]]
        reply = original(step, values)
        if number in PARTIAL:
            assert (
                context["status"] == "insufficient_evidence" and context["product_type"] == "Лоток"
            )
            decision = {"action": "needs_review", "cause": "uncertain", "suggested_id": None}
        elif number == 51:
            decision = {"action": "needs_review", "cause": "uncertain", "suggested_id": None}
        else:
            name = (
                heating_labels[number % 2]
                if number in HEATING
                else ("Дугогасительные контакты" if number == 175 else "Аварийные выключатели")
            )
            decision = {
                "action": "create_subcategory",
                "parent_id": parent["id"] if number in HEATING else other["id"],
                "path": [name],
                "fallback_id": None,
            }
        return {**reply, "decision": decision}

    monkeypatch.setattr(catalog.index, "candidates", lambda _: ([], []))
    monkeypatch.setattr(catalog.inference, "mock_answer", selection)
    rows = run_remaining(catalog, completed_job(catalog, tmp_path, recognition))
    assert len(rows) == 9 and all(r["vlm_requests"] == 1 and r["answer_2"] for r in rows.values())
    assert_shared_heating(rows)
    assert rows[175]["status"] == rows[189]["status"] == "assigned"
    assert all(rows[number]["status"] == "needs_review" for number in {51, *PARTIAL})
    assert sum(row["name"] in heating_labels for row in catalog.store.categories()) == 1


@pytest.mark.integration
@pytest.mark.live
def test_aitim_remaining_on_shared_vlm(db_engine, tmp_path):
    """Повторяет ровно девять позиций с рабочим answer_1 и настоящим shared VLM."""
    settings = Settings()
    path = Path(".tmp/reports/stage0362-replay.json")
    if not settings.live_smoke_enabled or not path.exists():
        pytest.skip("Нужны LIVE и локальный санитаризированный снимок answer_1 девяти позиций")
    prior = json.loads(path.read_text(encoding="utf-8"))
    assert {int(row): value["name"] for row, value in prior.items()} == REMAINING
    restore_categories(db_engine)
    service = build_catalog(
        settings.model_copy(
            update={
                "inference_mode": "live",
                "job_transport": "postgres",
                "import_item_concurrency": 1,
                "upload_dir": tmp_path / "uploads",
                "qdrant_collection_alias": "product_taxonomy_categories_test_" + uuid4().hex,
            }
        ),
        db_engine,
    )
    service.inference.check_availability()
    service.index.sync()
    xlsx = Path(".tmp/reports/stage0362-ksr.xlsx")
    if not xlsx.is_file():
        xlsx = tmp_path / "ksr.xlsx"
        xlsx.write_bytes(workbook())
    metadata = service.ksr.import_file(xlsx, True)
    service.ksr.publish(metadata["sha256"])

    def recognition(number, norm):
        """Загружает ровно сохранённое распознавание соответствующей исходной строки."""
        recorded = prior[str(number)]
        return recorded["provenance"], recorded["answer"]

    rows = run_remaining(service, completed_job(service, tmp_path, recognition))
    Path(".tmp/reports/stage0362-live.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    assert all(row["vlm_requests"] == 1 and row["answer_2"] for row in rows.values())
    assert_shared_heating(rows)
    if rows[51]["path"]:
        assert not any(name in " ".join(rows[51]["path"]).casefold() for name in ("кабел", "ванн"))
    if rows[189]["path"]:
        leaf = rows[189]["path"][-1].casefold()
        assert "выключател" in leaf and not any(word in leaf for word in ("привод", "для "))
