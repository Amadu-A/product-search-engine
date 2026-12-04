# tests/test_category_index_regression.py
"""Регрессии реального Qdrant: alias, перенос, удаление и конкурентный SQL snapshot."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.domain.catalog import ConflictError, DependencyUnavailable
from tests.test_catalog_pipeline import catalog as catalog

pytestmark = pytest.mark.integration


def test_lexical_search_finds_derived_category_before_vector_sync(catalog):
    """Находит созданную ветку по производной форме, пока Qdrant её не получил."""
    category = catalog.create_category(
        {"name": "Водопроводные вводы", "reason": "Фикстура"}, "test", "inlets"
    )
    assert category["id"] in catalog.store.lexical_categories({"водопроводы"})


def test_alias_move_delete_and_dimension_switch(catalog):
    """Подтверждённые aliases, SQL move/delete и новая размерность отражаются без смены UUID."""
    first = catalog.index.sync()
    rows = catalog.store.categories()
    leaf = next(r for r in rows if r["name"] == "Цемент")
    root = next(r for r in rows if r["name"] == "Инженерные системы")
    old_hash = catalog.index.scroll(first["collection_name"])[str(leaf["id"])]["document_sha256"]
    with catalog.store.transaction() as unit:
        alias = unit.add(
            "category_aliases",
            category_id=leaf["id"],
            alias="Синтетический синоним",
            normalized_alias="синтетическийсиноним",
            status="approved",
            approved_by="test",
        )
        unit.update("categories", leaf["id"], parent_id=root["id"])
    moved = catalog.index.sync()
    point = catalog.index.scroll(moved["collection_name"])[str(leaf["id"])]
    assert point["path_names"] == ["Инженерные системы", "Цемент"]
    assert point["document_sha256"] != old_hash
    with catalog.store.transaction() as unit:
        unit.update("category_aliases", alias["id"], status="rejected")
    rejected = catalog.index.sync()
    assert (
        catalog.index.scroll(rejected["collection_name"])[str(leaf["id"])]["document_sha256"]
        != point["document_sha256"]
    )
    catalog.inference.dimensions = 32
    changed = catalog.index.sync()
    assert changed["collection_name"] != first["collection_name"]
    assert changed["embedding_dimensions"] == 32
    assert catalog.index.request("GET", "/collections/" + first["collection_name"])
    deletable = next(r for r in catalog.store.categories() if r["name"] == "Штукатурка")
    with catalog.store.transaction() as unit:
        table = unit.table("categories")
        unit.connection.execute(table.delete().where(table.c.id == deletable["id"]))
    deleted = catalog.index.sync()
    assert deleted["points"] == 7
    assert str(deletable["id"]) not in catalog.index.scroll(deleted["collection_name"])
    catalog.index.request("DELETE", "/collections/" + first["collection_name"])


def test_retirement_retries_after_failed_qdrant_delete(catalog, monkeypatch):
    """Перезапуск синхронизации повторяет удаление, сохраняя защищённые поколения."""
    index = catalog.index
    oldest = index.sync()["collection_name"]
    previous = index.sync(force=True)["collection_name"]
    original = index.discard_collection

    def unreachable(name, protected):
        """Имитирует отсутствие подтверждения удаления одного старого поколения."""
        if name == oldest:
            raise DependencyUnavailable("Синтетический сетевой сбой удаления")
        return original(name, protected)

    with monkeypatch.context() as patch:
        patch.setattr(index, "discard_collection", unreachable)
        active = index.sync(force=True)
    assert active["status"] == "ready" and active["retired_collections"] == [oldest]
    assert active["previous_collection_name"] == previous
    repaired = index.sync()
    assert repaired["retired_collections"] == []
    assert repaired["embedded"] == 0
    assert repaired["collection_name"] == active["collection_name"]
    assert index.request("GET", "/collections/" + previous)
    assert not index.request("GET", "/collections/" + oldest, missing=True)


def test_change_during_embedding_is_pending_until_next_snapshot(catalog, monkeypatch):
    """Событие после snapshot revision не ACK-ается устаревшим worker build."""
    row = catalog.store.categories()[0]
    original = catalog.inference.embed
    called = False

    def concurrent_change(documents):
        """Коммитит новое имя после чтения SQL snapshot, до записи Qdrant."""
        nonlocal called
        if not called:
            called = True
            with catalog.store.transaction() as unit:
                unit.update("categories", row["id"], name="Конкурентное новое имя")
        return original(documents)

    monkeypatch.setattr(catalog.inference, "embed", concurrent_change)
    result = catalog.index.sync()
    assert result["status"] == "stale" and result["pending_events"] == 1
    result = catalog.index.sync()
    assert result["status"] == "ready" and result["pending_events"] == 0
    point = catalog.index.scroll(result["collection_name"])[str(row["id"])]
    assert point["name"] == "Конкурентное новое имя"


def test_sync_add_metadata_and_restore_alias_without_full_rebuild(catalog, monkeypatch):
    """Один новый документ векторизуется; метаданные и alias обновляются без embedding."""
    index = catalog.index
    first = index.sync()
    created = catalog.create_category(
        {"name": "Датчики давления", "reason": "Фикстура"}, "t", "add"
    )
    added = index.sync()
    assert added["collection_name"] == first["collection_name"] and added["embedded"] == 1
    with catalog.store.transaction() as unit:
        unit.update("categories", created["id"], is_assignable=False)

    def no_embedding(_documents):
        """Подтверждает отсутствие повторной векторизации неизменившегося документа."""
        pytest.fail("Изменились только метаданные точки")

    monkeypatch.setattr(catalog.inference, "embed", no_embedding)
    flags = index.sync()
    assert flags["payload_updated"] == 1 and flags["embedded"] == 0
    assert index.scroll(flags["collection_name"])[created["id"]]["is_assignable"] is False
    index.request(
        "POST", "/collections/aliases", {"actions": [{"delete_alias": {"alias_name": index.alias}}]}
    )
    repaired = index.sync()
    assert repaired["collection_name"] == first["collection_name"]
    assert repaired["embedded"] == 0 and index.aliases()[index.alias] == first["collection_name"]


def test_failed_rebuild_resumes_with_unchanged_alias_and_keeps_one_rollback(catalog, monkeypatch):
    """Сохраняет подтверждённый target, повторно использует пакет и удаляет третье поколение."""
    index = catalog.index
    old = index.sync()["collection_name"]
    catalog.settings.embedding_batch_size = 2
    original = catalog.inference.embed
    calls = 0

    def unreliable(documents):
        """Прерывает построение после ACK первого пакета."""
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise DependencyUnavailable("Синтетический сбой модели")
        return original(documents)

    with monkeypatch.context() as patch:
        patch.setattr(catalog.inference, "embed", unreliable)
        with pytest.raises(DependencyUnavailable):
            index.sync(force=True)
        staging = index.status()["building_collection_name"]
        assert len(index.scroll(staging)) == 2
        for _ in range(2):
            with pytest.raises(DependencyUnavailable):
                index.sync()
            assert index.status()["building_collection_name"] == staging
            assert index.aliases()[index.alias] == old
    resumed = index.sync()
    assert resumed["collection_name"] == staging and resumed["embedded"] == 6
    assert resumed["previous_collection_name"] == old
    third = index.sync(force=True)
    assert third["previous_collection_name"] == staging
    assert index.request("GET", f"/collections/{old}", missing=True) is None
    assert index.request("GET", f"/collections/{staging}")


def test_embedding_revision_change_stops_before_batch_write(catalog, monkeypatch):
    """Отбрасывает смешанный пакет и не переключает проверенный alias."""
    index = catalog.index
    first = index.sync()["collection_name"]
    original = catalog.inference.embed

    def change_model(documents):
        """Имитирует изменение ревизии между запросом и записью вектора."""
        vectors = original(documents)
        catalog.inference.embedding_revision = "mock-changed"
        return vectors

    with monkeypatch.context() as patch:
        patch.setattr(catalog.inference, "embed", change_model)
        with pytest.raises(DependencyUnavailable, match="Ревизия embedding"):
            index.sync(force=True)
    state = index.status()
    assert index.aliases()[index.alias] == first
    assert not index.scroll(state["building_collection_name"])
    assert state["embedding_model_revision"] != catalog.inference.embedding_revision
    fixed = index.sync()
    assert fixed["embedding_model_revision"] == "mock-changed"
    assert (
        index.request("GET", "/collections/" + state["building_collection_name"], missing=True)
        is None
    )


def test_recovers_alias_switched_before_sql_ack(catalog, monkeypatch):
    """После сбоя фиксации SQL подтверждает уже переключённый Qdrant target."""
    index = catalog.index
    first = index.sync()["collection_name"]
    catalog.create_category({"name": "Датчики расхода", "reason": "Фикстура"}, "t", "flow")

    def unavailable(*_args, **_kwargs):
        """Прерывает фиксацию PostgreSQL после переключения alias."""
        raise DependencyUnavailable("Синтетический сбой записи состояния")

    with monkeypatch.context() as patch:
        patch.setattr(index, "finish_snapshot", unavailable)
        with pytest.raises(DependencyUnavailable):
            index.sync(force=True)
    active = index.aliases()[index.alias]
    assert active != first and index.status()["collection_name"] == first
    assert index.status()["pending_events"] == 1
    reconciled = index.sync()
    assert reconciled["collection_name"] == active and reconciled["embedded"] == 0
    assert reconciled["previous_collection_name"] == first
    assert reconciled["pending_events"] == 0 and reconciled["status"] == "ready"


def test_cleanup_plan_protects_all_aliases_rollback_and_ksr(catalog):
    """Применяет только согласованный preview в пределах проектных коллекций."""
    index = catalog.index
    previous = index.sync()["collection_name"]
    active = index.sync(force=True)["collection_name"]
    names = [f"product_taxonomy_categories_v1_{uuid4().hex[:12]}_000000000000" for _ in range(3)]
    orphan, linked, build = names
    ksr = "product_ksr_" + uuid4().hex[:24]
    other_alias = "audit-test-" + uuid4().hex
    for name in (*names, ksr):
        index.request("PUT", f"/collections/{name}", {"vectors": {"size": 4, "distance": "Cosine"}})
    index.request(
        "POST",
        "/collections/aliases",
        {"actions": [{"create_alias": {"collection_name": linked, "alias_name": other_alias}}]},
    )
    index.save_state(building_collection_name=build)
    try:
        plan = index.cleanup(apply=False, expected_sha256=None, keep=[], limit=100)
        assert orphan in plan["collections"]
        assert set(plan["collections"]).isdisjoint({active, previous, linked, build, ksr})
        with pytest.raises(ConflictError, match="План изменился"):
            index.cleanup(apply=True, expected_sha256="0" * 64, keep=[], limit=100)
        assert index.request("GET", f"/collections/{orphan}")
        kept = index.cleanup(apply=False, expected_sha256=None, keep=[orphan], limit=100)
        assert orphan not in kept["collections"]
        done = index.cleanup(apply=True, expected_sha256=plan["plan_sha256"], keep=[], limit=100)
        assert orphan in done["removed"]
        assert index.request("GET", f"/collections/{orphan}", missing=True) is None
        for name in (active, previous, linked, build, ksr):
            assert index.request("GET", f"/collections/{name}")
    finally:
        index.request(
            "POST",
            "/collections/aliases",
            {"actions": [{"delete_alias": {"alias_name": other_alias}}]},
        )
        for name in (linked, ksr):
            index.request("DELETE", f"/collections/{name}", missing=True)


def test_search_reuses_sql_tree_and_batches_only_when_revision_changes(catalog, monkeypatch):
    """Читает дерево один раз для кандидатов и предков нескольких поисков."""
    store = catalog.store
    reads = 0
    original = store._category_rows

    def count_rows(unit, **options):
        """Считает полные перечитывания категорий и алиасов."""
        nonlocal reads
        reads += 1
        return original(unit, **options)

    monkeypatch.setattr(store, "_category_rows", count_rows)
    for _ in range(3):
        candidates, _ = catalog.index.candidates({"product_type": "Цемент"})
        catalog.index.parent_candidates(candidates)
    assert reads == 1
    catalog.create_category({"name": "Датчики тока", "reason": "Фикстура"}, "t", "added")
    catalog.index.candidates({"product_type": "Датчики тока"})
    assert reads == 2


def test_outbox_id_order_prevents_late_commit_below_snapshot(catalog):
    """Вторая транзакция не обгоняет первую при выделении ID outbox."""
    store = catalog.store
    original, _ = store.index_snapshot()

    def emit(unit):
        """Вставляет событие с серверной генерацией числового ID."""
        table = unit.table("taxonomy_index_outbox")
        return unit.connection.scalar(
            table.insert().returning(table.c.id),
            {"entity_kind": "category", "entity_id": uuid4(), "event_kind": "upsert"},
        )

    with store.transaction() as first:
        created = emit(first)
        with pytest.raises(sa.exc.OperationalError), store.transaction() as competing:
            competing.connection.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            emit(competing)
        assert store.index_snapshot()[0] == original
    with store.transaction() as final:
        newer = emit(final)
    assert original < created < newer == store.index_snapshot()[0]
