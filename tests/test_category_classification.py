# tests/test_category_classification.py
"""Регрессии автоматического назначения, допуска широких категорий и аудита VLM."""

import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from app.application.category_selection import (
    candidate_view,
    category_understanding,
    suggested_category_ids,
)
from app.application.taxonomy_review import TaxonomyReview
from app.domain.catalog import (
    DependencyUnavailable,
    InvalidModelOutput,
    approved_category_exclusion,
    category_purpose_key,
)
from app.domain.product_identity import identity_profile
from app.infrastructure.inference import SharedInference
from app.settings import Settings
from tests.test_catalog_pipeline import catalog as catalog
from tests.test_catalog_pipeline import input_file, run_import


def test_one_repair_preserves_invalid_json_and_finish_reason():
    """Обрыв диагностируется отдельно, второй запрос получает конкретное исправление."""
    client = SharedInference(Settings(inference_mode="live", shared_vlm_model_revision="test"))
    payloads = []
    values = {"answer_1_json": {}, "category_candidates_json": []}

    def completion(request):
        """Имитирует обрыв первой генерации и компактное валидное решение."""
        payloads.append(json.loads(request.content))
        content, finish = (
            ('{"decision":', "length")
            if len(payloads) == 1
            else (json.dumps(client.mock_answer(2, values)), "stop")
        )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]}
        )

    client.client = httpx.Client(transport=httpx.MockTransport(completion))
    with client.budget() as usage:
        result = client.answer(2, values)
    assert usage["vlm_requests"] == 2
    assert result["attempts"][0]["code"] == "truncated"
    assert result["attempts"][0]["raw_response_text"] == '{"decision":'
    assert "Генерация оборвалась по лимиту" in payloads[1]["messages"][0]["content"]


@pytest.mark.parametrize("first_status", [429, 503])
def test_transport_and_json_share_one_retry(first_status):
    """После восстановления HTTP второй этап не получает ещё один скрытый ретрай."""
    client = SharedInference(
        Settings(inference_mode="live", shared_vlm_model_revision="test", inference_retries=3)
    )
    values = {
        "evidence_bundle_json": {
            "normalized_fields": {"name": "Труба тестовая"},
            "evidence": [{"evidence_id": "raw_name", "text": "Труба тестовая"}],
        }
    }
    responses = iter([first_status, 200, 200])

    def completion(request):
        """Первый ответ временно недоступен, третий содержит невалидный JSON."""
        status = next(responses)
        stage = json.loads(request.content)["response_format"]["json_schema"]["name"]
        content = json.dumps(client.mock_answer(1, values)) if stage == "answer_1" else "{"
        return httpx.Response(
            status,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            },
        )

    client.client = httpx.Client(transport=httpx.MockTransport(completion))
    with client.budget() as usage:
        assert client.answer(1, values)["attempts"][0]["code"] == "transport"
        with pytest.raises(InvalidModelOutput, match="корректный JSON"):
            client.answer(2, {"answer_1_json": {}, "category_candidates_json": []})
    assert usage["vlm_requests"] == 3


def test_vlm_model_probe_retries_with_processing_timeout(monkeypatch):
    """Краткий сбой /models не расходует генерацию и не ослабляет readiness."""
    settings = Settings(
        inference_mode="live", inference_timeout_seconds=20, readiness_timeout_seconds=3
    )
    client = SharedInference(settings)
    timeouts = []
    values = {"answer_1_json": {}, "category_candidates_json": []}

    def respond(request):
        """Восстанавливает метаданные один раз, а строгая проверка видит следующий сбой."""
        if request.url.path.endswith("/models"):
            timeouts.append(request.extensions["timeout"]["read"])
            if len(timeouts) != 2:
                raise httpx.ReadTimeout("Синтетический сбой", request=request)
            return httpx.Response(200, json={"data": [{"id": settings.shared_vlm_model}]})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(client.mock_answer(2, values))}}]},
        )

    monkeypatch.setattr("app.infrastructure.inference.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client.client = transport
        with client.budget() as usage:
            assert client.answer(2, values)["model_revision"].startswith("observed-api-")
        assert usage["vlm_requests"] == 1
        with pytest.raises(DependencyUnavailable, match="не готов"):
            client.check_availability()
        with pytest.raises(DependencyUnavailable, match="/models"):
            client.ensure_revision(refresh=True)
    assert timeouts == [20, 20, 3, 3]


@pytest.mark.integration
def test_unconfirmed_model_mpn_does_not_block_group_assignment(catalog, tmp_path, monkeypatch):
    """Сохраняет распознанный тип и raw ответа без выдуманного ключа Product."""
    original = catalog.inference.mock_answer

    def reply(step, values):
        """Добавляет реквизит, отсутствующий в исходном наименовании."""
        answer = original(step, values)
        if step == 1:
            answer["mpn_candidate"] = "FAKE999"
            answer["identifiers"]["mpn"] = {
                "value": "FAKE999",
                "origin": "source",
                "evidence_ids": ["raw_name"],
            }
        return answer

    monkeypatch.setattr(catalog.inference, "mock_answer", reply)
    job = run_import(catalog, input_file(tmp_path, [{"name": "Труба стальная", "brand": "Тест"}]))
    item = catalog.report(job)["items"][0]
    assert item["status"] == "assigned" and item["category_id"]
    detail = catalog.item_detail(item["id"])
    understanding = detail["understandings"][0]
    assert understanding["answer_json"]["product_type"] == "Труба"
    assert understanding["answer_json"]["identifiers"]["mpn"] is None
    assert understanding["answer_json"]["mpn_candidate"] is None
    assert json.loads(understanding["raw_response_text"])["mpn_candidate"] == "FAKE999"
    assert detail["product"]["mpn"] is None and detail["vlm_requests"] == 2
    with catalog.store.readonly() as unit:
        events = unit.all(
            "ingest_job_events", job_id=UUID(job), type="classification.identifiers_discarded"
        )
        assert events[0]["data"]["fields"] == ["mpn"]


@pytest.mark.parametrize("case,code", [("json", "json"), ("schema", "schema"), ("id", "candidate")])
def test_answer2_output_diagnostics(case, code):
    """Проверяет JSON, взаимоисключающие поля решений и UUID из контекста."""
    client = SharedInference(Settings(inference_mode="mock"))
    values = {"answer_1_json": {}, "category_candidates_json": []}
    reply = client.mock_answer(2, values)
    if case == "schema":
        reply["decision"]["parent_id"] = "unexpected"
    if case == "id":
        reply["decision"] = {
            "action": "assign_existing",
            "category_id": "bb683614-e371-4c1a-863e-7d54daf75a40",
        }
    with pytest.raises(InvalidModelOutput) as failure:
        client.validate_answer(2, values, "{" if case == "json" else json.dumps(reply), "stop")
    assert failure.value.code == code


def test_answer2_parent_role_does_not_authorize_assignment():
    """Один UUID можно предложить для расширения, сохранив отдельную проверку назначения."""
    parent = "bb683614-e371-4c1a-863e-7d54daf75a40"
    foreign = "6a6940d0-763c-4573-a90e-5c52f7699fe5"
    values = {
        "answer_1_json": {"category_parents": [{"category_id": parent, "is_assignable": False}]},
        "category_candidates_json": [{"category_id": foreign}],
    }
    create = {"action": "create_subcategory", "parent_id": parent, "path": ["Общий тип"]}
    SharedInference.validate_selection(values, create)
    for decision in (
        {"action": "assign_existing", "category_id": parent},
        {**create, "parent_id": foreign},
        {**create, "fallback_id": parent},
        {"action": "needs_review", "suggested_id": parent},
    ):
        with pytest.raises(ValueError, match="UUID категории"):
            SharedInference.validate_selection(values, decision)


def test_classification_uses_kind_after_title_abbreviation():
    """Уточнение заголовка влияет на поиск категории и сохраняет исходный answer_1."""
    original = {"generic_type": "Реверс", "product_type": "Реверс для привода"}
    view = category_understanding("Реверс. привод РП12", original)
    assert view["product_type"] == view["generic_type"] == "привод"
    assert original["product_type"] == "Реверс для привода"
    assert category_understanding("Реверс для привода", original) is original


def test_category_purpose_variants_need_source_support():
    """Учитывает грамматическую форму только при том же подтверждённом объекте применения."""
    source = "Чехол для противогаза"
    expected = ("чехлы", "противогаз")
    assert category_purpose_key("Чехлы для противогазов", source) == expected
    assert category_purpose_key("Чехлы противогазные", source) == expected
    assert category_purpose_key("Чехлы для респираторов", source) is None
    assert category_purpose_key("Чехлы магнитные", "Чехол для магнитов") is None


@pytest.mark.integration
def test_selected_broader_assigns_without_optional_fields(catalog, tmp_path):
    """Реальные SQL-решение и Product получают категорию при broader без цены или MPN."""
    catalog.index.sync()
    job = run_import(catalog, input_file(tmp_path, [{"name": "Цемент строительный"}]))
    report = catalog.report(job)
    item = report["items"][0]
    assert report["job"]["auto_assigned_count"] == 1
    assert report["job"]["manual_assigned_count"] == 0
    assert item["status"] == "assigned" and item["assignment_origin"] == "auto"
    with catalog.store.transaction() as unit:
        product = unit.get("products", item["product_id"])
        decision = unit.all("classification_decisions")[0]
        assert str(product["category_id"]) == item["category_id"]
        assert decision["status"] == "approved" and decision["decided_by"] == "system"
        assert decision["selection_type"] == "broader"
        assert decision["evidence"]["mode"] == "mock"


@pytest.mark.integration
def test_ambiguous_product_matching_still_classifies(catalog, tmp_path):
    """Два подтверждаемых совпадения оставляют самостоятельную карточку без ключа слияния."""
    fields = {"name": "Кабель СТД-200", "brand": "Стенд", "mpn": "СТД-200"}
    catalog.create_category({"name": "Кабели", "reason": "Фикстура"}, "test", "cables")
    catalog.index.sync()
    profile = identity_profile(fields)
    with catalog.store.transaction() as unit:
        existing = [unit.add("products", canonical_name=fields["name"])["id"] for _ in range(2)]
        for product in existing:
            unit.remember_identity(product, profile)
    job = run_import(catalog, input_file(tmp_path, [fields]))
    item = catalog.report(job)["items"][0]
    detail = catalog.item_detail(item["id"])
    assert item["status"] == "assigned"
    assert UUID(item["product_id"]) not in existing
    assert detail["matches"][-1]["evidence"]["identity"]["reason"] == "multiple_proven"
    assert detail["decisions"][-1]["evidence"]["answer_2"]
    with catalog.store.transaction() as unit:
        assert not unit.all("product_identity_keys", product_id=UUID(item["product_id"]))
        assert all(unit.get("products", product)["category_id"] is None for product in existing)


@pytest.mark.integration
@pytest.mark.parametrize("scenario", ["empty", "outage"])
def test_sql_options_preserve_exclusions_without_tree_walk(
    catalog, tmp_path, monkeypatch, scenario
):
    """SQL оставляет допустимые ветки и исключает медицинский омоним до модели."""
    root = catalog.create_category(
        {"name": "Выключатели концевые", "reason": "Фикстура"}, "test", "switch"
    )
    tray = catalog.create_category(
        {"name": "Лотки кабельные", "reason": "Фикстура", "exclusions": "Лоток почкообразный"},
        "test",
        "tray",
    )
    catalog.index.sync()
    original = catalog.inference.mock_answer
    if scenario == "outage":

        def outage(*args):
            """Вызывает текстовый режим поиска вместо доступа в Qdrant."""
            raise DependencyUnavailable("Qdrant недоступен")

        monkeypatch.setattr(catalog.index, "request", outage)
    else:
        rows = catalog.store.categories()
        options = [candidate_view(r) for r in rows if str(r["id"]) in {root["id"], tray["id"]}]
        monkeypatch.setattr(catalog.index, "candidates", lambda _: (options, []))

    def answer(step, values):
        """Проверяет итоговый контекст и не выполняет дополнительные смысловые запросы."""
        assert step in {1, 2}
        if step == 1:
            return original(step, values)
        name = values["answer_1_json"]["source_product_name"]
        candidates = values["category_candidates_json"]
        ids = {row["category_id"] for row in candidates}
        if "почкообразный" in name:
            assert tray["id"] not in ids
            return {**original(step, {**values, "category_candidates_json": []})}
        assert root["id"] in ids
        return {
            **original(step, values),
            "decision": {
                "action": "assign_existing",
                "category_id": root["id"],
            },
        }

    monkeypatch.setattr(catalog.inference, "mock_answer", answer)
    job = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": "Выключатель концевой"},
                {"name": "Лоток почкообразный"},
            ],
        ),
    )
    first, second = catalog.report(job)["items"]
    assert first["category_id"] == root["id"]
    assert second["category_id"] is None
    assert catalog.item_detail(UUID(first["id"]))["vlm_requests"] == 2


@pytest.mark.integration
def test_reclassify_old_proposed_preserves_row_identity_and_manual(catalog, tmp_path, monkeypatch):
    """Повтор использует SQL, старый answer_1 и прежний Product, сохраняя ручные решения."""
    original = catalog.index.candidates
    monkeypatch.setattr(catalog.index, "candidates", lambda _: ([], []))
    job = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": "Цемент строительный"},
                {"name": "Штукатурка гипсовая"},
            ],
        ),
    )
    first, second = catalog.report(job)["items"]
    category = catalog.store.categories()[0]
    with catalog.store.transaction() as unit:
        unit.add(
            "classification_decisions",
            normalized_record_id=first["normalized_record_id"],
            product_id=first["product_id"],
            category_id=category["id"],
            status="proposed",
            method="retrieval_vlm",
            selection_type="broader",
        )
    catalog.decide(
        second["id"],
        {
            "category_id": str(category["id"]),
            "expected_version": 1,
            "reason": "Ручная проверка",
        },
        "test",
        "manual",
    )
    catalog.index.sync()
    monkeypatch.setattr(catalog.index, "candidates", original)
    first_answer = catalog.inference.answer

    def no_answer1(step, values):
        """Проверяет, что сохранённый answer_1 повторно не генерируется."""
        assert step != 1
        return first_answer(step, values)

    monkeypatch.setattr(catalog.inference, "answer", no_answer1)
    assert catalog.reclassify(job)["eligible"] == 1
    assert catalog.reclassify(job, apply=True)["queued"]
    assert catalog.store.claim_job(job) == job
    catalog.process(job)
    result = catalog.report(job)
    assert result["job"]["auto_assigned_count"] == result["job"]["manual_assigned_count"] == 1
    assert result["database_counts"]["products"] == result["database_counts"]["raw_records"] == 2
    assert result["items"][0]["product_id"] == first["product_id"]
    assert result["items"][1]["category_id"] == str(category["id"])
    assert catalog.reclassify(job, apply=True)["eligible"] == 0


def test_budget_stops_before_unbounded_hierarchy():
    """Бюджет исчерпывается до нового вызова VLM."""
    client = SharedInference(Settings(inference_mode="mock", classification_vlm_budget=3))
    with client.budget() as usage:
        for _ in range(3):
            client.consume_request()
        with pytest.raises(DependencyUnavailable, match="бюджет"):
            client.consume_request()
    assert usage["vlm_requests"] == 3


@pytest.mark.parametrize(
    "name,conflict",
    [
        ("Лоток почкообразный ЛМП-160", True),
        ("Лоток хирургический", True),
        ("Лоток кабельный 150×50", False),
    ],
)
def test_approved_category_exclusion(name, conflict):
    """Фразы берутся из данных узла и предков, а не из каталога исключений в коде."""
    category = {
        "exclusions": "Лоток хирургический",
        "ancestor_exclusions": ["Лоток почкообразный\nВетеринарный лоток"],
    }
    assert bool(approved_category_exclusion(name, category)) is conflict


def test_review_suggestions_use_only_compared_and_not_rejected_categories():
    """Предложения берутся из ответов моделей и ограничены входами соответствующего шага."""
    decision = {
        "status": "needs_review",
        "category_id": None,
        "candidates": [{"category_id": "hierarchy"}],
        "evidence": {
            "hybrid": {
                "candidates": [{"category_id": "hybrid"}, {"category_id": "uncompared"}],
                "answer_2": {
                    "status": "needs_review",
                    "compared_candidate_ids": ["hybrid", "outside"],
                },
            },
            "hierarchical_steps": [
                {
                    "allowed_ids": ["hierarchy"],
                    "answer_3": {"action": "select_child", "category_id": "hierarchy"},
                },
                {
                    "allowed_ids": [],
                    "answer_3": {"action": "select_current", "category_id": "hierarchy"},
                },
            ],
        },
    }
    assert suggested_category_ids(decision) == ["hierarchy", "hybrid"]
    decision["evidence"].update(
        semantic_check={"status": "no_suitable_category"},
        semantic_check_candidates=[{"category_id": "hierarchy"}],
    )
    assert suggested_category_ids(decision) == ["hybrid"]


@pytest.mark.integration
def test_cross_branch_audit_reports_homonyms_and_aliases_without_writes(catalog):
    """Совпадения разных веток возвращаются оператору с полными путями."""
    parents = [row for row in catalog.store.categories() if not row["parent_id"]][:2]
    assert len(parents) == 2
    ids = [
        catalog.create_category(
            {"name": name, "parent_id": str(parent["id"]), "reason": "Фикстура"},
            "test",
            "same-label:" + name,
        )["id"]
        for parent, name in zip(parents, ("Крепления опор", "Держатели опор"), strict=True)
    ]
    with catalog.store.transaction() as unit:
        unit.add(
            "category_aliases",
            category_id=UUID(ids[1]),
            alias="Крепления опор",
            normalized_alias="крепленияопор",
            status="approved",
            approved_by="test",
        )
    before = catalog.store.categories()
    report = TaxonomyReview(catalog.store).singletons()
    assert report["mutated"] is False
    entry = next(row for row in report["cross_branch_candidates"] if row["term"] == "крепленияопор")
    assert entry["requires_review"] and {row["id"] for row in entry["categories"]} == set(ids)
    assert catalog.store.categories() == before


@pytest.mark.integration
@pytest.mark.parametrize("expand", [True, False])
def test_single_answer_creates_root_and_subcategory_without_ksr(
    catalog, tmp_path, monkeypatch, expand
):
    """Два товара переиспользуют один устойчивый путь, название с цифрами допустимо."""
    catalog.settings.taxonomy_auto_branch_enabled = expand
    original = catalog.inference.mock_answer

    def answer(step, values):
        """Одна и та же устойчивая ветка предложена независимо двумя обработчиками."""
        base = original(step, values)
        if step == 1:
            return {**base, "purpose": "Соединение вычислительного оборудования"}
        assert step == 2
        return {
            **base,
            "decision": {
                "action": "create_root",
                "path": ["Сетевые системы", "Сетевые системы", "Разъёмы RJ45"],
                "fallback_id": None,
            },
        }

    monkeypatch.setattr(catalog.inference, "mock_answer", answer)
    job = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": "Разъём RJ45 экранированный"},
                {"name": "Разъём RJ45 обжимной"},
            ],
        ),
    )
    rows = catalog.report(job)["items"]
    assert rows[0]["category_id"] == rows[1]["category_id"]
    assert bool(rows[0]["category_id"]) is expand
    assert all(row["status"] == ("assigned" if expand else "needs_review") for row in rows)
    assert rows[0]["product_id"] != rows[1]["product_id"]
    with catalog.store.transaction() as unit:
        assert len(unit.all("category_origins", origin="automatic")) == (2 if expand else 0)
        for record in (*unit.all("classification_decisions"), *unit.all("product_match_decisions")):
            evidence = record["evidence"]
            assert "answer_1" not in evidence
            assert unit.get("product_understandings", evidence["understanding_id"])["answer_json"]


@pytest.mark.integration
def test_existing_deep_category_and_creation_limit(catalog, tmp_path, monkeypatch):
    """Глубокий действующий узел назначается, образование новой пятой ступени отклоняется."""
    parent = anchor = None
    for name in ("Связь", "Монтаж связи", "Комплектующие связи", "Серверные узлы"):
        parent = catalog.create_category(
            {"name": name, "parent_id": parent, "reason": "Фикстура"}, "test", name
        )["id"]
        if name == "Комплектующие связи":
            anchor = parent
    with catalog.store.transaction() as unit:
        legacy = unit.add(
            "categories",
            parent_id=UUID(parent),
            name="Сетевые шасси",
            slug="legacy-network-fixture",
            sort_order=0,
            source="custom",
            is_assignable=True,
            review_status="provisional",
        )["id"]
    options = [
        candidate_view(row)
        for row in catalog.store.categories()
        if str(row["id"]) in {parent, str(legacy)}
    ]
    monkeypatch.setattr(catalog.index, "candidates", lambda _: (options, []))
    original = catalog.inference.mock_answer

    def answer(step, values):
        """Имитирует корректное назначение и расширение с безопасным запасным узлом."""
        reply = original(step, values)
        if step == 1:
            return reply
        assert step == 2
        name = values["answer_1_json"]["source_product_name"]
        chosen = (
            {"action": "assign_existing", "category_id": str(legacy)}
            if "шасси" in name
            else {
                "action": "create_subcategory",
                "parent_id": anchor,
                "path": ["Серверные узлы", "Серверные стойки 19″"],
                "fallback_id": parent,
            }
        )
        return {**reply, "decision": chosen}

    monkeypatch.setattr(catalog.inference, "mock_answer", answer)
    job = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": "Серверное шасси для коммутатора"},
                {"name": "Опора серверной стойки 19″"},
            ],
        ),
    )
    first, second = catalog.report(job)["items"]
    assert first["category_id"] == str(legacy) and second["category_id"] == parent
    detail = catalog.item_detail(UUID(second["id"]))
    assert detail["classification_proposal"]["path"] == ["Серверные узлы", "Серверные стойки 19″"]
    assert detail["vlm_requests"] == 2
    assert all(row["name"] != "Серверные стойки 19″" for row in catalog.store.categories())


@pytest.mark.integration
def test_answer1_raw_name_creates_standalone_product(catalog, tmp_path, monkeypatch):
    """После технического отказа используются явные факты исходного имени."""
    catalog.index.sync()
    answer = catalog.inference.answer

    def broken_understanding(step, values):
        """Проваливает распознавание, сохраняя рабочий выбор категории."""
        if step == 1:
            raise InvalidModelOutput("Ошибка схемы", "{", code="schema", step=1)
        return answer(step, values)

    monkeypatch.setattr(catalog.inference, "answer", broken_understanding)
    job = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": "Цемент строительный"},
                {"name": "ABC-123"},
            ],
        ),
    )
    report = catalog.report(job)
    selected, bare = report["items"]
    assert selected["assignment_origin"] == "auto" and selected["product_id"]
    assert bare["status"] == "needs_review" and bare["category_id"] is None
    assert report["job"]["technical_error_count"] == 1
    assert report["database_counts"]["products"] == 1
    assert (
        report["job"]["products_created_count"] == report["job"]["categorized_products_count"] == 1
    )
    with catalog.store.transaction() as unit:
        decision = next(row for row in unit.all("classification_decisions") if row["category_id"])
        assert decision["evidence"]["understanding_origin"] == "raw_name"
        assert decision["evidence"]["answer_1_issues"][0]["code"] == "schema"
        product = unit.get("products", selected["product_id"])
        assert (
            product["status"] == "provisional"
            and str(product["category_id"]) == selected["category_id"]
        )
    repeated = run_import(catalog, input_file(tmp_path, [{"name": "Цемент строительный"}]))
    repeated_report = catalog.report(repeated)
    assert repeated_report["items"][0]["product_id"] == selected["product_id"]
    assert repeated_report["job"]["products_created_count"] == 0
    assert repeated_report["job"]["categorized_products_count"] == 1


@pytest.mark.integration
def test_reclassify_fills_legacy_assignments_without_file_or_inference(
    catalog, tmp_path, monkeypatch
):
    """Два задания одной строки получают общий Product, ручная категория сохраняется."""
    path = input_file(tmp_path, [{"name": "Цемент строительный"}, {"name": "Кабель тестовый"}])
    jobs = [catalog.upload([(path.name, path)])["job"]["id"] for _ in range(2)]
    category = catalog.store.categories()[0]
    with catalog.store.transaction() as unit:
        assert not unit.all("products")
    for job in jobs:
        catalog.start(job, "legacy-" + job)
        with catalog.store.transaction() as unit:
            for row in unit.all("ingest_job_items", job_id=UUID(job)):
                unit.update(
                    "ingest_job_items", row["id"], status="assigned", category_id=category["id"]
                )
                if job == jobs[0]:
                    unit.add(
                        "classification_decisions",
                        normalized_record_id=row["normalized_record_id"],
                        category_id=category["id"],
                        status="approved",
                        selection_type="exact",
                        method="manual" if row["row_number"] == 1 else "retrieval_vlm",
                        decided_by="reviewer" if row["row_number"] == 1 else "system",
                    )
            for file in unit.all("ingest_job_files", job_id=UUID(job)):
                Path(file["storage_key"]).unlink()
            unit.refresh_counts(job)
            unit.update("ingest_jobs", job, status="completed")

    def unavailable(*args):
        """Гарантирует восстановление только по сохранённому решению."""
        pytest.fail("Для восстановления не нужны запросы VLM")

    monkeypatch.setattr(catalog.inference, "answer", unavailable)
    assert catalog.job(jobs[0])["assigned_without_product_count"] == 2
    assert catalog.job(jobs[0])["status"] == "completed_with_issues"
    assert catalog.reclassify(jobs[0])["eligible"] == 2
    assert catalog.reclassify(jobs[0], apply=True)["queued"]
    assert catalog.store.claim_job(jobs[0])
    catalog.process(jobs[0])
    first, repeated = [catalog.report(job) for job in jobs]
    assert first["job"]["manual_assigned_count"] == 1
    assert first["job"]["products_created_count"] == 2
    assert repeated["job"]["products_created_count"] == 0
    assert repeated["job"]["categorized_products_count"] == 2
    assert first["database_counts"]["products"] == first["database_counts"]["raw_records"] == 2
    assert [row["product_id"] for row in first["items"]] == [
        row["product_id"] for row in repeated["items"]
    ]
    assert catalog.reclassify(jobs[1])["eligible"] == 0
    with catalog.store.transaction() as unit:
        manual = unit.all("classification_decisions", method="manual")[0]
        assert manual["decided_by"] == "reviewer" and manual["category_id"] == category["id"]


@pytest.mark.integration
def test_manual_assignment_and_reject_keep_a_standalone_product(catalog, tmp_path):
    """Ручная категоризация материализует конкретную позицию, отказ от связи не сливает товары."""
    path = input_file(tmp_path, [{"name": "Выключатель концевой"}])
    job = catalog.upload([(path.name, path)])["job"]["id"]
    catalog.start(job, "fresh-manual")
    row = catalog.report(job)["items"][0]
    category = catalog.store.categories()[0]
    assigned = catalog.decide(
        row["id"],
        {"expected_version": 1, "category_id": str(category["id"]), "reason": "Проверено"},
        "operator",
        "assign",
    )
    updated = catalog.decide(
        row["id"],
        {"expected_version": 2, "action": "reject_product", "reason": "Отдельный товар"},
        "operator",
        "reject",
    )
    assert assigned["product_id"] and updated["product_id"]
    assert updated["product_id"] != assigned["product_id"]
    assert updated["status"] == "assigned" and updated["category_id"] == assigned["category_id"]


@pytest.mark.integration
def test_inactive_manual_category_on_existing_product_is_preserved(catalog, tmp_path):
    """Автоматический импорт не заменяет недоступное ручное назначение с другой строки."""
    catalog.index.sync()
    name = "Цемент строительный"
    first = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": name, "brand": "Test", "mpn": "T-1"},
            ],
        ),
    )
    row = catalog.report(first)["items"][0]
    category_id = row["category_id"]
    for action in ("assign_category", "confirm_product"):
        current = catalog.report(first)["items"][0]
        catalog.decide(
            row["id"],
            {
                "action": action,
                "category_id": category_id,
                "expected_version": current["processing_version"],
                "reason": "Ручная проверка",
            },
            "test",
            action,
        )
    with catalog.store.transaction() as unit:
        unit.update("categories", category_id, is_active=False)
    second = run_import(
        catalog,
        input_file(
            tmp_path,
            [
                {"name": name, "brand": "Test", "mpn": "T-1", "price": "14.50"},
            ],
        ),
    )
    later = catalog.report(second)["items"][0]
    assert later["status"] == "needs_review" and later["product_id"] == row["product_id"]
    with catalog.store.transaction() as unit:
        assert str(unit.get("products", row["product_id"])["category_id"]) == category_id


@pytest.mark.parametrize("embedding", [False, True])
def test_model_revision_ignores_response_timestamp(embedding):
    """Разные процессы используют один ключ кэша и поколение индекса для тех же весов."""
    settings = Settings(inference_mode="live")
    logical = settings.shared_embedding_model if embedding else settings.shared_vlm_model
    sample = {"id": logical, "root": "/model-snapshot/one", "created": 100}

    def models(request):
        """Возвращает метаданные одного логического shared endpoint."""
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [sample]})

    client = SharedInference(settings)
    attribute = "embedding_revision" if embedding else "model_revision"
    with httpx.Client(transport=httpx.MockTransport(models)) as transport:
        client.client = transport
        client.ensure_revision(embedding)
        first = getattr(client, attribute)
        client.probe_times[attribute] = float("-inf")
        sample["created"] = 200
        client.ensure_revision(embedding)
        assert getattr(client, attribute) == first
        client.probe_times[attribute] = float("-inf")
        sample["root"] = "/model-snapshot/two"
        client.ensure_revision(embedding)
        assert getattr(client, attribute) != first
