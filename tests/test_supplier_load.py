# tests/test_supplier_load.py
"""Нагрузка поставщиков на настоящей изолированной PostgreSQL."""

import os
from datetime import UTC, date, datetime
from time import perf_counter
from uuid import uuid4

import pytest
import sqlalchemy as sa

from tests.test_catalog_pipeline import catalog as catalog
from tests.test_santech_source import process_next

pytestmark = pytest.mark.integration


def prepared_snapshot(catalog, source, *, second=False):
    """Создаёт один подготовленный структурированный снимок из ста тысяч строк."""
    sid, moment = uuid4(), datetime.now(UTC)
    sha = ("2" if second else "1") * 64
    with catalog.store.transaction() as unit:
        run = unit.add("source_runs", source_id=source, status="completed", input_sha256=sha)
        unit.add(
            "source_catalog_snapshots",
            id=sid,
            source_id=source,
            run_id=run["id"],
            content_sha256=sha,
            file_size=1,
            downloaded_at=moment,
            price_date=date(2026, 12, 2 if second else 1),
            publication_url="https://example.org/",
            parser_version="synthetic-v1",
            statistics={"unique_ens": 100000},
            groups=[],
        )
    for lower in range(1, 100001, 5000):
        values = {
            "low": lower,
            "high": lower + 4999,
            "snapshot": sid,
            "source": source,
            "run": run["id"],
            "now": moment,
            "second": second,
        }
        with catalog.store.transaction() as unit:
            unit.connection.execute(
                sa.text("""
                INSERT INTO raw_records(id, source_id, first_run_id, source_key, payload_sha256,
                    payload, collected_at)
                SELECT md5('raw:' || token)::uuid, :source, :run, n::text,
                    md5(token) || md5(token), jsonb_build_object('i', n), :now
                FROM (SELECT n, n::text || CASE WHEN :second AND n <= 1000 THEN 'b' ELSE 'a' END
                    AS token FROM generate_series(CAST(:low AS integer),CAST(:high AS integer)) n)
                    staged
                ON CONFLICT DO NOTHING
            """),
                values,
            )
            unit.connection.execute(
                sa.text("""
                INSERT INTO normalized_records(id,raw_record_id,normalizer_version,normalized_name,
                    attributes)
                SELECT md5('norm:' || token)::uuid, md5('raw:' || token)::uuid, 'synthetic-v1',
                    'Цемент MIX-' || n, jsonb_build_object('fields',jsonb_build_object(
                        'name','Цемент MIX-' || n,'brand','Тест','currency','RUB','unit','шт.',
                        'price_with_vat',
                            CASE WHEN :second AND n <= 1000 THEN '120.20' ELSE '100.10' END,
                        'price_without_vat','80.05','price_flags','{"price_with_vat":"numeric"}'::jsonb
                    ))
                FROM (SELECT n, n::text || CASE WHEN :second AND n <= 1000 THEN 'b' ELSE 'a' END
                    AS token FROM generate_series(CAST(:low AS integer),CAST(:high AS integer)) n)
                    staged
                ON CONFLICT DO NOTHING
            """),
                values,
            )
            unit.connection.execute(
                sa.text("""
                INSERT INTO source_catalog_rows(snapshot_id,sheet_name,row_number,ens_number,
                    category_path,is_primary,normalized_id)
                SELECT :snapshot,'Нагрузка',n,n::text,'["Материалы","Смеси","Цемент"]'::jsonb,true,
                    md5('norm:' || n || CASE WHEN :second AND n <= 1000 THEN 'b' ELSE 'a' END)::uuid
                FROM generate_series(CAST(:low AS integer),CAST(:high AS integer)) n
            """),
                values,
            )
    return sid


def additional_catalog(catalog, source):
    """Доводит каталог до миллиона Product и добавляет разнородную историю предложений."""
    for lower in range(1, 900001, 30000):
        values = {"low": lower, "high": lower + 29999, "source": source}
        with catalog.store.transaction() as unit:
            unit.connection.execute(
                sa.text("""
                INSERT INTO products(id,canonical_name,mpn,normalized_mpn)
                SELECT md5('product:' || n)::uuid, 'Нагрузка изделие ' || n,
                    'LOAD-' || n,'load' || n
                FROM generate_series(CAST(:low AS integer),CAST(:high AS integer)) n
            """),
                values,
            )
            unit.connection.execute(
                sa.text("""
                INSERT INTO offers(id,product_id,source_id,source_offer_key,status,sale_unit)
                SELECT md5('offer:' || n)::uuid, md5('product:' || n)::uuid, :source,
                    'load-offer-' || n, 'active','шт.'
                FROM generate_series(CAST(:low AS integer),CAST(:high AS integer),12) n
            """),
                values,
            )
            unit.connection.execute(
                sa.text("""
                INSERT INTO price_observations(id,offer_id,raw_record_id,amount,currency,
                    sale_unit,observed_at,quality_status)
                SELECT md5('obs:' || n || ':' || v)::uuid, md5('offer:' || n)::uuid,
                    md5('raw:' || v || 'a')::uuid, 20.25 + v,'RUB','шт.',
                    now() - make_interval(days => v),'parsed'
                FROM generate_series(CAST(:low AS integer),CAST(:high AS integer),12) n
                CROSS JOIN generate_series(1,3) v
            """),
                values,
            )


def test_supplier_publication_scale(catalog, monkeypatch):
    """Меряет 100 тысяч позиций и обновление цен на фоне миллиона товаров."""
    if os.getenv("CATALOG_LOAD_TEST") != "1":
        pytest.skip("Нагрузочный прогон запускается через bash scripts/test.sh --supplier-load")
    engine = catalog.store.engine
    service = catalog.source_import
    source = service.source_id("santech")
    queries = 0

    def count_sql(*_args):
        """Считает все клиентские вызовы к PostgreSQL для замера стадии."""
        nonlocal queries
        queries += 1

    def forbidden(*_args):
        """Запрещает скрытые обращения к inference в детерминированной публикации."""
        pytest.fail("Нагрузка публикации не должна обращаться к моделям или Qdrant")

    def publish():
        """Использует штатную очередь и печатает фазу публикации отдельно от подготовки."""
        start = perf_counter()
        queued = service.submit(source, "publish")
        enqueue = perf_counter() - start
        start = perf_counter()
        result = process_next(catalog, queued)["run"]["counters"]
        print(
            f"Постановка {enqueue:.3f} с, публикация {perf_counter() - start:.2f} с, "
            f"SQL {queries}, VLM/Embedding/Qdrant 0/0/0",
            flush=True,
        )
        assert enqueue < 2 and result["result"] == "published", result
        return result["publication"]

    def database_size():
        """Снимает размер только той SQL схемы, которую создал тест."""
        with engine.connect() as connection:
            return connection.scalar(
                sa.text("""
                SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relkind='r'
            """)
            )

    monkeypatch.setattr(catalog.inference, "answer", forbidden)
    monkeypatch.setattr(catalog.inference, "embed", forbidden)
    monkeypatch.setattr(catalog.index, "candidates", forbidden)
    sa.event.listen(engine, "before_cursor_execute", count_sql)
    start = perf_counter()
    before = database_size()
    prepared_snapshot(catalog, source)
    print(f"Подготовка 100000 позиций: {perf_counter() - start:.2f} с, SQL {queries}", flush=True)
    queries = 0
    first = publish()
    assert first["processed"] == first["new_products"] == first["new_offers"] == 100000
    start = perf_counter()
    additional_catalog(catalog, source)
    mid = database_size()
    print(
        f"Миллион карточек: добавление данных {perf_counter() - start:.2f} с; "
        f"объём {before} → {mid} байт",
        flush=True,
    )
    with catalog.store.transaction() as unit:
        started = perf_counter()
        exact = unit.products_page("LOAD-899991", 0, 20, None, False, None)
        assert exact["items"][0]["mpn"] == "LOAD-899991"
        print(f"Точный MPN: {perf_counter() - started:.4f} с", flush=True)
        started = perf_counter()
        page = unit.products_page("", 990000, 20, None, False, None)
        assert page["total"] == 1000000 and len(page["items"]) == 20
        print(f"Страница 990000: {perf_counter() - started:.4f} с", flush=True)
    prepared_snapshot(catalog, source, second=True)
    queries = 0
    changed = publish()
    assert changed["price_only"] == changed["price_events"] == 1000
    assert changed["unchanged"] == 99000
    print(f"Размер SQL после обновления {database_size()} байт", flush=True)
