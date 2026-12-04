# app/infrastructure/sources/store.py
"""SQL-проекция поставщиков поверх существующих jobs, runs и исходных строк."""

from datetime import UTC, datetime
from uuid import UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from app.domain.catalog import ConflictError, fingerprint

ACTIVE = ("queued", "running", "cancel_requested")


class SourceStore:
    """Изолирует выборки и пакетную запись состава каталога."""

    def sources(self, unit) -> list[dict]:
        """Перечисляет зарегистрированные источники прайсов без архивов АИТИМ."""
        table = unit.table("sources")
        query = sa.select(table).where(table.c.adapter_key.is_not(None)).order_by(table.c.name)
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def latest_job(self, unit, source_id, *, active=False) -> dict | None:
        """Читает состояние последней проверки или запуска источника."""
        jobs, runs = (unit.table(name) for name in ("ingest_jobs", "source_runs"))
        query = (
            sa.select(jobs)
            .join(runs, runs.c.id == jobs.c.supplier_run_id)
            .where(runs.c.source_id == source_id)
            .order_by(jobs.c.created_at.desc(), jobs.c.id)
            .limit(1)
        )
        if active:
            query = query.where(jobs.c.status.in_(ACTIVE))
        row = unit.connection.execute(query).mappings().first()
        return dict(row) if row else None

    def snapshots(self, unit, source_id, *, files_only=False, limit=20) -> list[dict]:
        """Возвращает актуальные версии по дате прайса, затем получения."""
        snapshots = unit.table("source_catalog_snapshots")
        query = (
            sa.select(*(c for c in snapshots.c if c.name != "groups"))
            .where(snapshots.c.source_id == source_id)
            .order_by(
                snapshots.c.price_date.desc(),
                snapshots.c.downloaded_at.desc(),
                snapshots.c.id.desc(),
            )
            .limit(limit)
        )
        if files_only:
            query = query.where(snapshots.c.file_name.is_not(None))
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def latest_successful_check(self, unit, source_id):
        """Читает время последней проверки, прошедшей скачивание и валидацию."""
        runs = unit.table("source_runs")
        query = (
            sa.select(runs.c.finished_at)
            .where(
                runs.c.source_id == source_id,
                runs.c.status == "completed",
                runs.c.counters["mode"].astext == "check",
                runs.c.counters["result"].astext.in_(["checked", "unchanged"]),
            )
            .order_by(runs.c.finished_at.desc())
            .limit(1)
        )
        return unit.connection.scalar(query)

    def published_date(self, unit, snapshot_id):
        """Показывает дату именно опубликованного прайса без чтения дерева снимка."""
        if not snapshot_id:
            return None
        table = unit.table("source_catalog_snapshots")
        return unit.connection.scalar(
            sa.select(table.c.price_date).where(table.c.id == snapshot_id)
        )

    def latest_error(self, unit, source_id) -> str | None:
        """Сохраняет видимость последней ошибки после удачных операций."""
        runs = unit.table("source_runs")
        query = (
            sa.select(runs.c.counters["reason"].astext)
            .where(runs.c.source_id == source_id, runs.c.status == "failed")
            .order_by(runs.c.finished_at.desc())
            .limit(1)
        )
        return unit.connection.scalar(query)

    def identifiers(self, unit, snapshot_id) -> tuple[set[str], set[str]]:
        """Читает первичные ЕНС и JDE для сравнения состава с последним снимком."""
        rows = unit.table("source_catalog_rows")
        query = sa.select(rows.c.ens_number, rows.c.jde_number).where(
            rows.c.snapshot_id == snapshot_id, rows.c.is_primary
        )
        ens, jde = set(), set()
        for number, extra in unit.connection.execute(query):
            ens.add(number)
            if extra:
                jde.add(extra)
        return ens, jde

    def priced_rows(self, unit, snapshot_id) -> int:
        """Возвращает наличие числовой цены для снимков со старой статистикой."""
        rows, norm = (unit.table(name) for name in ("source_catalog_rows", "normalized_records"))
        flags = norm.c.attributes["fields"]["price_flags"]
        return unit.connection.scalar(
            sa.select(sa.func.count())
            .select_from(rows.join(norm, rows.c.normalized_id == norm.c.id))
            .where(
                rows.c.snapshot_id == snapshot_id,
                sa.or_(
                    flags["price_with_vat"].astext == "numeric",
                    flags["price_without_vat"].astext == "numeric",
                ),
            )
        )

    def rows(self, unit, snapshot_id, offset, limit, ens=None, jde=None) -> list[dict]:
        """Возвращает исторический состав и дословные ячейки с исходной группой."""
        items, norm, raw = (
            unit.table(name)
            for name in ("source_catalog_rows", "normalized_records", "raw_records")
        )
        query = (
            sa.select(items, norm.c.attributes, raw.c.payload)
            .join(norm, norm.c.id == items.c.normalized_id)
            .join(raw, raw.c.id == norm.c.raw_record_id)
            .where(items.c.snapshot_id == snapshot_id)
            .order_by(items.c.sheet_name, items.c.row_number)
            .offset(offset)
            .limit(limit)
        )
        if ens is not None:
            query = query.where(items.c.ens_number == ens)
        if jde is not None:
            query = query.where(items.c.jde_number == jde)
        date = unit.get("source_catalog_snapshots", snapshot_id)["price_date"].isoformat()
        result = []
        for row in unit.connection.execute(query).mappings():
            record = dict(row)
            record["payload"] = {**record["payload"], "price_date": date}
            record["attributes"]["fields"]["price_date"] = date
            result.append(record)
        return result

    def previous_content(self, unit, snapshot_id, version, batch: list[dict]) -> dict:
        """Даёт ссылки прежнего снимка для одинаковых ячеек, включая записи до миграции."""
        if not snapshot_id:
            return {}
        items, norm, raw = (
            unit.table(name)
            for name in ("source_catalog_rows", "normalized_records", "raw_records")
        )
        query = (
            sa.select(items.c.ens_number, norm.c.id, raw.c.payload)
            .join(norm, norm.c.id == items.c.normalized_id)
            .join(raw, raw.c.id == norm.c.raw_record_id)
            .where(
                items.c.snapshot_id == snapshot_id,
                norm.c.normalizer_version == version,
                items.c.ens_number.in_({r["values"]["ens_number"] for r in batch}),
            )
        )
        return {
            (key, fingerprint(row["cells"])): norm_id
            for key, norm_id, row in unit.connection.execute(query)
        }

    def save(self, unit, source: dict, run: dict, metadata: dict, result) -> dict:
        """Пишет снимок и все размещения одной транзакцией с повторным использованием raw."""
        versions = self.snapshots(unit, source["id"], limit=1)
        previous = versions[0]["id"] if versions else None
        snapshot = unit.add(
            "source_catalog_snapshots",
            **metadata,
            source_id=source["id"],
            run_id=run["id"],
            price_date=result.price_date,
            parser_version=result.version,
            statistics=result.statistics,
            groups=result.groups,
        )
        raw, norm, items = (
            unit.table(name)
            for name in ("raw_records", "normalized_records", "source_catalog_rows")
        )
        for start in range(0, len(result.rows), 1500):
            raw_rows, normalized_rows, links = {}, {}, []
            batch = result.rows[start : start + 1500]
            reused = self.previous_content(unit, previous, result.version, batch)
            for row in batch:
                fields = {
                    k: v
                    for k, v in row["values"].items()
                    if k not in {"category_path", "price_date"}
                }
                fields["source"] = source["source_key"]
                ens = fields["ens_number"]
                payload = {"cells": row["raw"]}
                sha = fingerprint(payload)
                raw_id = uuid5(source["id"], f"price:{ens}:{sha}")
                norm_id = uuid5(raw_id, result.version)
                fields_id = reused.get((ens, fingerprint(row["raw"])))
                if fields_id is None:
                    raw_rows[raw_id] = {
                        "id": raw_id,
                        "source_id": source["id"],
                        "first_run_id": run["id"],
                        "source_key": ens,
                        "payload_sha256": sha,
                        "payload": payload,
                        "collected_at": metadata["downloaded_at"],
                        "source_reported_date": result.price_date,
                    }
                    normalized_rows[norm_id] = {
                        "id": norm_id,
                        "raw_record_id": raw_id,
                        "normalizer_version": result.version,
                        "normalized_name": fields["name"],
                        "brand_candidate": fields["brand"],
                        "unit_candidate": fields["unit"],
                        "attributes": {"fields": fields},
                    }
                links.append(
                    {
                        "snapshot_id": snapshot["id"],
                        "normalized_id": fields_id or norm_id,
                        "sheet_name": row["sheet"],
                        "row_number": row["row"],
                        "ens_number": ens,
                        "jde_number": fields["jde_number"],
                        "category_path": row["values"]["category_path"],
                        "is_primary": row["primary"],
                    }
                )
            if raw_rows:
                unit.connection.execute(
                    insert(raw).on_conflict_do_nothing(), list(raw_rows.values())
                )
                unit.connection.execute(
                    insert(norm).on_conflict_do_nothing(), list(normalized_rows.values())
                )
            unit.connection.execute(items.insert(), links)
        return snapshot

    def due_sources(self, unit, now) -> list[dict]:
        """Блокирует ограниченную порцию расписаний за один цикл существующего worker."""
        table = unit.table("sources")
        query = (
            sa.select(table)
            .where(
                table.c.enabled,
                table.c.schedule_enabled,
                table.c.published_snapshot_id.is_not(None),
                table.c.access_policy != "blocked",
                table.c.schedule_next_at <= now,
            )
            .order_by(table.c.schedule_next_at, table.c.id)
            .with_for_update(skip_locked=True)
            .limit(5)
        )
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def interrupted(self, unit, source_id) -> dict | None:
        """Возвращает незавершённое применение снимка, которое нужно продолжить."""
        jobs, runs = (unit.table(name) for name in ("ingest_jobs", "source_runs"))
        query = (
            sa.select(jobs)
            .join(runs, runs.c.id == jobs.c.supplier_run_id)
            .where(
                runs.c.source_id == source_id,
                jobs.c.status.in_(("canceled", "failed")),
                runs.c.counters["publication_snapshot_id"].astext.is_not(None),
                runs.c.counters["mode"].astext.in_(("publish", "update")),
            )
            .limit(1)
        )
        row = unit.connection.execute(query).mappings().first()
        return dict(row) if row else None

    def queue(self, unit, source: dict, mode: str, upload: dict | None = None, **options) -> dict:
        """Привязывает запуск к общей очереди без параллельных операций одного источника."""
        if self.latest_job(unit, source["id"], active=True):
            raise ConflictError("Источник уже проверяется или обновляется")
        if mode != "check" and self.interrupted(unit, source["id"]):
            raise ConflictError("Сначала продолжите прерванную публикацию этого источника")
        run = unit.add(
            "source_runs",
            source_id=source["id"],
            input_sha256="0" * 64,
            status="pending",
            counters={
                "mode": mode,
                "acquisition": "manual" if upload else "automatic",
                "base_url": source["base_url"],
                "publication_url": source["publication_url"],
                "adapter": source["adapter_key"],
                "respect_robots_txt": source["respect_robots_txt"],
                **(upload or {}),
                **options,
            },
        )
        job = unit.add(
            "ingest_jobs",
            status="queued",
            operation="source",
            supplier_run_id=run["id"],
            total_count=4,
            operation_total=4,
            operation_started_at=datetime.now(UTC),
        )
        unit.event(job["id"], "source.queued", "Задание поставщика поставлено в очередь")
        return job

    def report(self, unit, job_id) -> dict:
        """Читает durable прогресс, события и реквизиты источника."""
        job = unit.get("ingest_jobs", job_id)
        if job["operation"] != "source":
            raise ConflictError("Задание не относится к каталогу поставщика")
        run = unit.get("source_runs", job["supplier_run_id"])
        return {
            "job": job,
            "run": run,
            "source": unit.get("sources", run["source_id"]),
            "events": unit.events(UUID(str(job_id)), 0),
        }
