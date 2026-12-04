# app/application/source_import.py
"""Управляет источниками и принимает прайсы через общую долговременную очередь."""

import hashlib
import logging
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter
from typing import BinaryIO
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.application.source_completeness import completeness
from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.domain.catalog import (
    CatalogError,
    ConflictError,
    DependencyUnavailable,
    json_value,
    normalize_text,
)
from app.domain.source_publication import SUPPLIER_POLICY, next_source_run
from app.observability import timed


class SourceCanceled(Exception):
    """Завершает текущий запрос в безопасной точке до публикации версии."""


def digest(path: Path) -> str:
    """Вычисляет SHA-256 без загрузки всего файла в память."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class SourceImport:
    """Координирует конфигурацию, получение файла и транзакцию снимка."""

    def __init__(
        self,
        store,
        repository,
        adapters,
        queue,
        settings,
        root: Path = Path("data/sources"),
        publication=None,
    ):
        """Получает существующее хранилище, очередь и реестр адаптеров."""
        self.store, self.repository, self.adapters, self.queue = store, repository, adapters, queue
        self.root = root
        self.staging = settings.upload_dir / "supplier-prices"
        self.max_bytes = settings.upload_max_bytes
        self.ttl = settings.upload_ttl_seconds
        self.publication = publication

    def configuration(self, values: dict) -> dict:
        """Проверяет адреса, тип и доступный адаптер до записи в SQL."""
        adapter = self.adapters.get(values["adapter_key"])
        if not adapter or adapter.kind != values["kind"]:
            raise CatalogError("Выберите реализованный адаптер для этого типа источника")
        name = normalize_text(values["name"])
        home, publication = (supplier_url(values[key]) for key in ("base_url", "publication_url"))
        if not name or not home or not publication:
            raise CatalogError("Укажите название и два корректных публичных HTTPS-адреса")
        return {
            **values,
            "name": name,
            "base_url": home,
            "publication_url": publication,
            "respect_robots_txt": values.get("respect_robots_txt", True),
        }

    def read_source(self, unit, source_id, *, lock=False) -> dict:
        """Получает только управляемый источник прайса, не архив импорта."""
        source = unit.get("sources", source_id, lock=lock)
        if source["adapter_key"] not in self.adapters:
            raise CatalogError("Для источника не зарегистрирован адаптер прайса")
        return source

    def list_sources(self) -> dict:
        """Возвращает отдельные состояния последней операции и принятой версии."""
        with self.store.transaction() as unit:
            sources = self.repository.sources(unit)
            for source in sources:
                source_id = source["id"]
                job = self.repository.latest_job(unit, source_id)
                run = unit.get("source_runs", job["supplier_run_id"]) if job else None
                versions = self.repository.snapshots(unit, source_id, limit=1)
                source.update(
                    last_job=job,
                    last_run=run,
                    last_snapshot=versions[0] if versions else None,
                    published_price_date=self.repository.published_date(
                        unit, source["published_snapshot_id"]
                    ),
                    last_successful_check=self.repository.latest_successful_check(unit, source_id),
                    last_error=self.repository.latest_error(unit, source_id),
                    interrupted_job=self.repository.interrupted(unit, source_id),
                )
        adapters = [
            {"key": key, "name": adapter.name, "kind": adapter.kind}
            for key, adapter in self.adapters.items()
        ]
        return json_value({"sources": sources, "adapters": adapters})

    def save(self, values: dict, source_id=None) -> dict:
        """Меняет настройки под блокировкой, сохраняя историю и неизменный ключ."""
        config = self.configuration(values)
        with self.store.transaction() as unit:
            if source_id is not None:
                source = self.read_source(unit, source_id, lock=True)
                if self.repository.latest_job(unit, source["id"], active=True):
                    raise ConflictError("Дождитесь окончания операции источника")
                scheduling = {**source, **config}
                if any(
                    config.get(key, source[key]) != source[key]
                    for key in (
                        "enabled",
                        "schedule_enabled",
                        "schedule_weekday",
                        "schedule_minute_utc",
                        "schedule_period",
                    )
                ):
                    config["schedule_next_at"] = next_source_run(scheduling, datetime.now(UTC))
                unit.update("sources", source["id"], **config)
            else:
                source_id = uuid4()
                unit.add(
                    "sources",
                    id=source_id,
                    source_key=f"{config['adapter_key']}-{source_id.hex}",
                    **config,
                )
            return json_value(unit.get("sources", source_id))

    def staged_path(self, run_id) -> Path:
        """Выводит имя безопасного файла из UUID запуска, игнорируя имя пользователя."""
        return self.staging / f"{UUID(str(run_id))}.xlsx"

    def stage(self, run_id, stream: BinaryIO) -> tuple[int, str]:
        """Ограничивает загрузку и публикует файл целиком на общем томе API и worker."""
        self.staging.mkdir(parents=True, exist_ok=True)
        checksum, size = hashlib.sha256(), 0
        with NamedTemporaryFile(dir=self.staging, suffix=".part", delete=False) as target:
            temporary = Path(target.name)
            try:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise SourceFormatError("Превышен лимит размера XLSX")
                    target.write(chunk)
                    checksum.update(chunk)
                if not size:
                    raise SourceFormatError("Файл прайса пуст")
                target.flush()
                os.fsync(target.fileno())
                target.close()
                temporary.replace(self.staged_path(run_id))
            finally:
                target.close()
                temporary.unlink(missing_ok=True)
        return size, checksum.hexdigest()

    def submit(
        self, source_id, mode: str, *, stream: BinaryIO | None = None, filename: str = ""
    ) -> dict:
        """Размещает ручную проверку или принятие в общей очереди."""
        with self.store.transaction() as unit:
            source = self.read_source(unit, source_id, lock=True)
            if not source["enabled"] or source["access_policy"] == "blocked":
                raise ConflictError("Источник отключён")
            if mode not in {"check", "import", "analyze", "publish", "update"}:
                raise CatalogError("Неизвестная операция с прайсом")
            options = {}
            if mode in {"publish", "analyze"}:
                snapshots = self.repository.snapshots(unit, source["id"], limit=1)
                if not snapshots:
                    raise CatalogError("Сначала примите снимок прайса")
                options = {"publication_snapshot_id": str(snapshots[0]["id"])}
            upload = None
            if stream is not None:
                if mode != "import" or Path(filename).suffix.lower() != ".xlsx":
                    raise SourceFormatError("Для ручной загрузки выберите файл XLSX")
                upload = {
                    "original_filename": filename.replace("\\", "/").split("/")[-1][:200],
                    "received_at": datetime.now(UTC).isoformat(),
                }
            job = self.repository.queue(unit, source, mode, upload, **options)
            if stream is not None:
                run_id = job["supplier_run_id"]
                size, sha = self.stage(run_id, stream)
                run = unit.get("source_runs", run_id)
                unit.update(
                    "source_runs",
                    run_id,
                    input_sha256=sha,
                    counters={**run["counters"], "bytes": size, "sha256": sha},
                )
        self.notify(job["id"])
        return self.report(job["id"])

    def schedule(self, now: datetime | None = None) -> int:
        """Переносит каждый наступивший срок в задание с блокировкой источника."""
        now = now or datetime.now(UTC)
        queued = []
        with self.store.transaction() as unit:
            for source in self.repository.due_sources(unit, now):
                sid = source["id"]
                active = self.repository.latest_job(unit, sid, active=True)
                if active:
                    run = unit.get("source_runs", active["supplier_run_id"])
                    if run["counters"]["mode"] == "update":
                        unit.update("sources", sid, schedule_next_at=next_source_run(source, now))
                    continue
                if self.repository.interrupted(unit, sid):
                    continue
                job = self.repository.queue(
                    unit,
                    source,
                    "update",
                    trigger="schedule",
                    scheduled_at=source["schedule_next_at"].isoformat(),
                )
                unit.update("sources", sid, schedule_next_at=next_source_run(source, now))
                queued.append(job["id"])
        for job_id in queued:
            self.notify(job_id)
        return len(queued)

    def resume(self, job_id) -> dict:
        """Возвращает остановленную операцию в очередь без повторной публикации порций."""
        with self.store.transaction() as unit:
            report = self.repository.report(unit, job_id)
            source = self.read_source(unit, report["source"]["id"], lock=True)
            job = unit.get("ingest_jobs", job_id, lock=True)
            run = unit.get("source_runs", report["run"]["id"], lock=True)
            counters = run["counters"]
            if not source["enabled"] or source["access_policy"] == "blocked":
                raise ConflictError("Источник отключён")
            if job["status"] not in {"canceled", "failed"} or (
                self.repository.latest_job(unit, source["id"], active=True)
            ):
                raise ConflictError(
                    "Продолжить можно только прерванное задание свободного источника"
                )
            if counters.get("publication_phase") == "done":
                raise ConflictError("Публикация уже завершена")
            if not counters.get("publication_snapshot_id") and counters["acquisition"] == "manual":
                if not self.staged_path(run["id"]).is_file():
                    raise ConflictError("Срок хранения файла истёк. Загрузите его заново.")
            unit.update("source_runs", run["id"], status="pending", finished_at=None)
            unit.update(
                "ingest_jobs", job["id"], status="queued", finished_at=None, cancel_requested=False
            )
            unit.event(job["id"], "source.resumed", "Продолжаю с сохранённой контрольной точки")
        self.notify(job_id)
        return self.report(job_id)

    def submit_local(self, source_key: str, path: Path) -> dict:
        """Использует ту же ручную очередь из CLI без обращения к сайту."""
        source_id = self.source_id(source_key)
        with path.open("rb") as stream:
            return self.submit(source_id, "import", stream=stream, filename=path.name)

    def source_id(self, source_key: str):
        """Разрешает стабильный ключ настройки при вызове CLI."""
        with self.store.transaction() as unit:
            sources = unit.all("sources", source_key=source_key)
            if not sources:
                raise CatalogError("Источник прайса не найден")
            return sources[0]["id"]

    def groups(self, source_id, after, limit) -> dict:
        """Отдаёт одну страницу спорных правил для ручной проверки."""
        with self.store.readonly() as unit:
            source = self.read_source(unit, source_id)
            items = self.publication.repository.group_page(
                unit, source["id"], after=after, limit=limit
            )
        return json_value(
            {
                "items": items,
                "after": items[-1]["external_category_key"] if len(items) == limit else None,
            }
        )

    def group_approval(self, source_id, mapping_id, category_id, create) -> dict:
        """Проверяет принадлежность правила источнику и фиксирует ручное решение."""
        with self.store.transaction() as unit:
            source = self.read_source(unit, source_id, lock=True)
            if self.repository.latest_job(unit, source["id"], active=True):
                raise ConflictError("Дождитесь окончания текущего задания источника")
            mapping = unit.get("category_source_mappings", mapping_id, lock=True)
            if mapping["source_id"] != source["id"] or mapping["status"] != "ambiguous":
                raise ConflictError("Доступно только спорное соответствие выбранного источника")
            return json_value(
                self.publication.groups.approve(unit, mapping, category_id, create=create)
            )

    def issues(self, snapshot_id, after, limit) -> dict:
        """Отдаёт страницу позиций, требующих проверки, с причинами и реквизитами."""
        with self.store.readonly() as unit:
            snapshot = unit.get("source_catalog_snapshots", snapshot_id)
            items = self.publication.repository.issues(
                unit, snapshot["id"], after=after, limit=limit
            )
        return json_value(
            {"items": items, "after": items[-1]["ens_number"] if len(items) == limit else None}
        )

    def notify(self, job_id) -> None:
        """Передаёт уже зафиксированное задание существующему worker."""
        try:
            self.queue.publish(str(job_id))
        except DependencyUnavailable:
            logging.getLogger(__name__).warning(
                "Задание поставщика сохранено для повторной доставки"
            )

    def confirm(self, job_id, sha256: str) -> dict:
        """Одобряет ровно проверенный файл и действовавший при сравнении снимок."""
        with self.store.transaction() as unit:
            report = self.repository.report(unit, job_id)
            source = self.read_source(unit, report["source"]["id"], lock=True)
            job = unit.get("ingest_jobs", job_id, lock=True)
            run = unit.get("source_runs", report["run"]["id"])
            counters = run["counters"]
            if not source["enabled"] or source["access_policy"] == "blocked":
                raise ConflictError("Источник отключён")
            if (
                job["status"] != "completed_with_issues"
                or counters.get("result") != "confirmation_required"
                or counters.get("sha256") != sha256
                or not self.staged_path(run["id"]).is_file()
            ):
                raise ConflictError("Файл ожидающей версии недоступен или изменился")
            if self.repository.latest_job(unit, source["id"], active=True):
                raise ConflictError("Источник уже проверяется или обновляется")
            counters["confirmation"] = {
                "sha256": sha256,
                "baseline_id": counters["completeness"]["baseline_id"],
                "confirmed_at": datetime.now(UTC).isoformat(),
            }
            unit.update(
                "source_runs", run["id"], status="pending", finished_at=None, counters=counters
            )
            unit.update(
                "ingest_jobs",
                job["id"],
                status="queued",
                finished_at=None,
                cancel_requested=False,
            )
            unit.event(job["id"], "source.confirmed", "Оператор подтвердил проверенный прайс")
        self.notify(job_id)
        return self.report(job_id)

    def report(self, job_id) -> dict:
        """Возвращает фактические результаты и события сохранённого запуска."""
        with self.store.transaction() as unit:
            return json_value(self.repository.report(unit, job_id))

    def versions(self, source_id) -> list[dict]:
        """Возвращает список принятых версий источника."""
        with self.store.transaction() as unit:
            source = self.read_source(unit, source_id)
            return json_value(self.repository.snapshots(unit, source["id"]))

    def snapshot(self, key, offset, limit, ens=None, jde=None) -> dict:
        """Возвращает дерево и страницу исходных российских товарных реквизитов."""
        with self.store.transaction() as unit:
            snapshot = unit.get("source_catalog_snapshots", key)
            return json_value(
                {
                    "snapshot": snapshot,
                    "items": self.repository.rows(unit, snapshot["id"], offset, limit, ens, jde),
                }
            )

    def stop(self, job_id) -> dict:
        """Запрашивает отмену без удаления предыдущих успешных версий."""
        with self.store.transaction() as unit:
            job = unit.get("ingest_jobs", job_id, lock=True)
            if job["operation"] != "source":
                raise CatalogError("Задание не относится к источнику прайса")
            if job["status"] == "queued" or job["status"] == "completed_with_issues":
                run = unit.get("source_runs", job["supplier_run_id"])
                counters = run["counters"]
                if job["status"] == "queued" or counters.get("result") == "confirmation_required":
                    self.finish(unit, job, run, "canceled", {**counters, "result": "canceled"})
            elif job["status"] == "running":
                unit.update("ingest_jobs", job_id, status="cancel_requested", cancel_requested=True)
                unit.event(job["id"], "source.stopping", "Запрошена остановка получения прайса")
        result = self.report(job_id)
        return result

    def discard_staged(self, run_id) -> None:
        """Удаляет файл завершённой загрузки или оставляет его плановой очистке."""
        try:
            self.staged_path(run_id).unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning("Отложено удаление файла загрузки прайса")

    def progress(self, job_id, run_id, step, counters, message) -> None:
        """Проверяет отмену и публикует этап одной транзакцией."""
        with self.store.transaction() as unit:
            job = unit.get("ingest_jobs", job_id, lock=True)
            if job["cancel_requested"]:
                raise SourceCanceled
            unit.update("ingest_jobs", job_id, processed_count=step)
            unit.update("source_runs", run_id, status="running", counters=counters)
            unit.event(job["id"], "source.progress", message)

    def checkpoint(self, job_id) -> None:
        """Прерывает чтение длинной книги между порциями строк."""
        with self.store.transaction() as unit:
            job = unit.get("ingest_jobs", job_id)
            if job["cancel_requested"]:
                raise SourceCanceled
            if datetime.now(UTC) - job["updated_at"] > timedelta(seconds=10):
                unit.update("ingest_jobs", job_id)

    def finish(self, unit, job: dict, run: dict, status: str, counters: dict) -> None:
        """Фиксирует результат задания и журнала поставщика в одном коммите."""
        now = datetime.now(UTC)
        run_status = {"canceled": "cancelled", "completed_with_issues": "completed"}.get(
            status, status
        )
        reason = counters.get("reason")
        unit.update(
            "source_runs",
            run["id"],
            status=run_status,
            finished_at=now,
            input_sha256=counters.get("sha256", run["input_sha256"]),
            counters=counters,
            errors=[reason] if reason else [],
        )
        unit.update(
            "ingest_jobs",
            job["id"],
            status=status,
            finished_at=now,
            processed_count=job["operation_total"]
            if status in {"completed", "completed_with_issues"}
            else job["processed_count"],
            error_count=int(status == "failed"),
        )
        unit.event(job["id"], "source." + status, reason or "Операция поставщика завершена")

    def draft_check(self, values: dict) -> dict:
        """Проверяет ещё не сохранённые настройки без принятия версии."""
        config = self.configuration(values)
        if not config["respect_robots_txt"]:
            raise CatalogError("Сохраните источник, затем проверьте его с выбранной политикой")
        adapter = self.adapters[config["adapter_key"]]
        with TemporaryDirectory(dir=Path(".tmp/temp")) as folder:
            path = Path(folder) / "price.xlsx"
            downloaded = adapter.download(config["publication_url"], path, lambda _: None)
            result = adapter.parse(path, noop)
            if result.statistics["errors"]:
                raise SourceFormatError("В прайсе есть ошибки строк или конфликтующие ЕНС")
            return json_value(
                {
                    "download_url": downloaded.url,
                    "price_date": result.price_date,
                    "statistics": result.statistics,
                    "size": path.stat().st_size,
                    "sha256": digest(path),
                }
            )

    @timed("source_import")
    def process(self, job_id) -> None:
        """Повторно проверяет состояние под блокировкой, затем выполняет существующее задание."""
        with self.store.transaction() as unit:
            initial = self.repository.report(unit, job_id)
        with self.store.record_lock(f"source:{initial['source']['id']}"):
            with self.store.transaction() as unit:
                current = self.repository.report(unit, job_id)
            if current["job"]["status"] in {"running", "cancel_requested"}:
                self.run(current["job"], current["run"], current["source"])

    def run(self, job: dict, run: dict, source: dict) -> None:
        """Сохраняет точную причину сбоя и оставляет принятый каталог доступным."""
        counters = {**run["counters"]}
        counters.pop("reason", None)
        counters["timings"] = dict(counters.get("timings", {}))
        try:
            if not counters.get("publication_snapshot_id"):
                with TemporaryDirectory(dir=Path(".tmp/temp")) as folder:
                    self.retrieve(job, run, source, counters, Path(folder) / "price.xlsx")
            if counters.get("publication_snapshot_id"):
                self.publish(job, run, source, counters)
        except (SourceCanceled, SourceAccessError, SourceFormatError) as error:
            canceled = isinstance(error, SourceCanceled)
            result = (
                "canceled"
                if canceled
                else "download_error"
                if isinstance(error, SourceAccessError)
                else "format_error"
            )
            with self.store.transaction() as unit:
                fresh = unit.get("ingest_jobs", job["id"], lock=True)
                saved = unit.get("source_runs", run["id"])["counters"]
                self.finish(
                    unit,
                    fresh,
                    run,
                    "canceled" if canceled else "failed",
                    {
                        **(saved if counters.get("publication_snapshot_id") else counters),
                        "result": result,
                        "reason": str(error) or "Операция остановлена",
                    },
                )
        except Exception as error:
            logging.getLogger(__name__).error(
                "Не удалось сохранить прайс, класс ошибки %s", type(error).__name__
            )
            with self.store.transaction() as unit:
                fresh = unit.get("ingest_jobs", job["id"], lock=True)
                if fresh["status"] != "completed":
                    saved = unit.get("source_runs", run["id"])["counters"]
                    self.finish(
                        unit,
                        fresh,
                        run,
                        "failed",
                        {
                            **saved,
                            "result": "storage_error",
                            "reason": "Не удалось применить порцию каталога"
                            if saved.get("publication_snapshot_id")
                            else "Не удалось сохранить результат прайса",
                        },
                    )
        finally:
            with self.store.transaction() as unit:
                status = unit.get("ingest_jobs", job["id"])["status"]
            if status == "completed":
                self.discard_staged(run["id"])

    def publish(self, job, run, source, counters) -> None:
        """Возобновляет этап над принятыми строками, обходя скачивание и парсинг."""

        def advance(unit, state, processed, message):
            """Пишет прогресс в той же транзакции, что карточки и цены."""
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            unit.update("ingest_jobs", job["id"], processed_count=processed)
            unit.update("source_runs", run["id"], status="running", counters=state)
            if message:
                unit.event(job["id"], "source.progress", message)

        def finish(unit, state):
            """Завершает применение одновременно со сменой опубликованного снимка."""
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            stats = state.get("publication", {})
            status = (
                "completed_with_issues"
                if any(stats.get(key) for key in ("review", "conflict", "error"))
                else "completed"
            )
            self.finish(unit, fresh, run, status, {**counters, **state})

        with self.store.transaction() as unit:
            snapshot = unit.get("source_catalog_snapshots", counters["publication_snapshot_id"])
            latest = self.repository.snapshots(unit, source["id"], limit=1)
            if not latest or latest[0]["id"] != snapshot["id"]:
                raise SourceFormatError("Для публикации доступен только последний принятый снимок")
            counters.update(
                snapshot_id=str(snapshot["id"]),
                sha256=snapshot["content_sha256"],
                price_date=snapshot["price_date"].isoformat(),
                statistics=snapshot["statistics"],
                file_name=snapshot["file_name"],
                bytes=snapshot["file_size"],
            )
            total = snapshot["statistics"]["unique_ens"]
            unit.update(
                "ingest_jobs",
                job["id"],
                total_count=total,
                operation_total=total,
                processed_count=counters.get("publication", {}).get("processed", 0),
            )
        self.publication.run(
            snapshot, source, counters, lambda: self.checkpoint(job["id"]), advance, finish
        )

    def acquire(self, job, run, counters, path, baseline) -> Path | None:
        """Получает общий вход парсера или завершает подтверждённое HTTP 304."""
        jid, rid = job["id"], run["id"]
        if counters.get("acquisition") == "manual" or counters.get("confirmation"):
            local = self.staged_path(rid)
            if not local.is_file() or digest(local) != counters["sha256"]:
                raise SourceFormatError("Сохранённый файл отсутствует или не совпадает по SHA-256")
            self.progress(jid, rid, 2, counters, "Проверяю сохранённый Excel")
            return local

        adapter = self.adapters[counters["adapter"]]
        self.progress(jid, rid, 0, counters, "Получаю страницу публикации")
        exempt = frozenset()
        if not counters.get("respect_robots_txt", True):
            exempt = frozenset(
                urlsplit(counters[key]).hostname for key in ("base_url", "publication_url")
            )
            with self.store.transaction() as unit:
                unit.event(
                    jid,
                    "source.robots_exception",
                    "Применено индивидуальное исключение robots.txt",
                    data={"hosts": sorted(exempt)},
                )

        def found(url: str) -> None:
            """Сохраняет URL, в том числе если отдельный Excel будет недоступен."""
            counters["download_url"] = url
            self.progress(jid, rid, 1, counters, "Найдена ссылка на Excel")

        started = perf_counter()
        previous = None
        if baseline and baseline["validator_url"]:
            previous = SourceDownload(
                baseline["validator_url"], baseline["etag"], baseline["last_modified"]
            )
        try:
            received = adapter.download(
                counters["publication_url"],
                path,
                found,
                robots_exempt_hosts=exempt,
                previous=previous,
            )
        finally:
            counters["timings"]["download_seconds"] = round(perf_counter() - started, 3)
        if received.not_modified:
            if previous is None or not (previous.etag or previous.last_modified):
                raise SourceAccessError("HTTP 304 получен без валидатора принятого снимка")
            counters.update(download_url=received.url, http_not_modified=True, http_status=304)
            self.finish_unchanged(job, run, counters, baseline)
            return None
        size, sha = path.stat().st_size, digest(path)
        counters.update(
            download_url=received.url,
            received_at=datetime.now(UTC).isoformat(),
            bytes=size,
            sha256=sha,
            etag=received.etag,
            last_modified=received.last_modified,
            http_status=received.http_status,
        )
        self.progress(jid, rid, 2, counters, "Excel получен, проверяю формат и содержимое")
        return path

    def finish_unchanged(self, job, run, counters, snapshot, *, update_validators=False) -> None:
        """Сохраняет повтор операции без нового снимка и с проверкой отмены."""
        counters.update(
            result="unchanged",
            snapshot_id=str(snapshot["id"]),
            sha256=snapshot["content_sha256"],
            statistics=snapshot["statistics"],
            price_date=snapshot["price_date"].isoformat(),
        )
        with self.store.transaction() as unit:
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            if update_validators:
                unit.update(
                    "source_catalog_snapshots",
                    snapshot["id"],
                    validator_url=counters["download_url"],
                    etag=counters["etag"],
                    last_modified=counters["last_modified"],
                )
            if counters["mode"] == "update":
                source = unit.get("sources", snapshot["source_id"])
                latest = self.repository.snapshots(unit, source["id"], limit=1)[0]
                if latest["id"] != snapshot["id"]:
                    raise SourceFormatError("Получен более старый ранее принятый прайс")
                if (
                    source["published_snapshot_id"] != snapshot["id"]
                    or source["publication_summary"].get("policy_version") != SUPPLIER_POLICY
                ):
                    self.ready_for_publication(unit, fresh, run, counters, snapshot)
                    return
            self.finish(unit, fresh, run, "completed", counters)

    def compare(self, baseline, result) -> dict:
        """Сопоставляет поставку с действующим прайсом по всем группам и первичным кодам."""
        with self.store.transaction() as unit:
            previous = unit.get("source_catalog_snapshots", baseline["id"])
            ens, jde = self.repository.identifiers(unit, baseline["id"])
            if "priced_rows" not in previous["statistics"]:
                previous["statistics"]["priced_rows"] = self.repository.priced_rows(
                    unit, baseline["id"]
                )
        return completeness(result, previous, ens, jde)

    def retrieve(self, job, run, source, counters, path) -> None:
        """Обрабатывает ручной и автоматический файл общим парсером и публикацией."""
        jid, rid = job["id"], run["id"]
        with self.store.transaction() as unit:
            versions = self.repository.snapshots(unit, source["id"], limit=1)
        baseline = versions[0] if versions else None
        path = self.acquire(job, run, counters, path, baseline)
        if path is None:
            return
        with self.store.transaction() as unit:
            old = unit.all(
                "source_catalog_snapshots",
                source_id=source["id"],
                content_sha256=counters["sha256"],
            )
        if old:
            self.finish_unchanged(
                job,
                run,
                counters,
                old[0],
                update_validators=counters.get("acquisition") != "manual",
            )
            return
        started = perf_counter()
        result = self.adapters[counters["adapter"]].parse(path, lambda: self.checkpoint(jid))
        counters["timings"]["parse_seconds"] = round(perf_counter() - started, 3)
        counters.update(
            statistics=result.statistics,
            issues=result.issues,
            price_date=result.price_date.isoformat(),
            parser_version=result.version,
        )
        if result.statistics["errors"]:
            raise SourceFormatError("Прайс содержит ошибочные строки или конфликтующие ЕНС")
        self.progress(jid, rid, 3, counters, "Прайс разобран, проверены группы и повторы ЕНС")
        if baseline:
            started = perf_counter()
            counters["completeness"] = self.compare(baseline, result)
            counters["timings"]["comparison_seconds"] = round(perf_counter() - started, 3)
        if counters["mode"] == "check":
            with self.store.transaction() as unit:
                fresh = unit.get("ingest_jobs", jid, lock=True)
                if fresh["cancel_requested"]:
                    raise SourceCanceled
                self.finish(unit, fresh, run, "completed", {**counters, "result": "checked"})
            return
        if counters["mode"] == "update" and baseline and result.price_date < baseline["price_date"]:
            raise SourceFormatError("Получена выгрузка старше действующего прайса")
        comparison = counters.get("completeness", {})
        approval = counters.get("confirmation") or {}
        if comparison.get("reasons") and (
            approval.get("baseline_id") != comparison["baseline_id"]
            or approval.get("sha256") != counters["sha256"]
        ):
            self.hold(job, run, counters, path)
            return
        self.accept(
            job,
            run,
            source,
            counters,
            path,
            {
                "content_sha256": counters["sha256"],
                "file_size": counters["bytes"],
                "downloaded_at": datetime.fromisoformat(counters["received_at"]),
                "publication_url": counters["publication_url"],
                "download_url": counters.get("download_url"),
                "acquisition": counters.get("acquisition", "automatic"),
                "validator_url": counters.get("download_url"),
                "etag": counters.get("etag"),
                "last_modified": counters.get("last_modified"),
            },
            result,
        )

    def hold(self, job, run, counters, path: Path) -> None:
        """Удерживает подозрительный файл на общем томе до подтверждения."""
        if path != self.staged_path(run["id"]):
            with path.open("rb") as stream:
                _, checksum = self.stage(run["id"], stream)
            if checksum != counters["sha256"]:
                raise SourceFormatError("Прайс изменился до сохранения на проверку")
        with self.store.transaction() as unit:
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            self.finish(
                unit,
                fresh,
                run,
                "completed_with_issues",
                {
                    **counters,
                    "result": "confirmation_required",
                    "reason": "Прайс требует подтверждения полноты",
                },
            )

    def accept(self, job, run, source, counters, path, metadata, result) -> None:
        """Публикует полную версию атомарно по SQL, затем освобождает старые файлы."""
        start = perf_counter()
        with self.store.transaction() as unit:
            file = self.file_destination(
                source["source_key"], result.price_date, metadata["content_sha256"]
            )
            snapshot = self.repository.save(
                unit, source, run, {**metadata, "file_name": file.name}, result
            )
            # При записи строк остаются доступны сигнал worker и остановка задания.
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            self.keep_file(path, file, metadata["content_sha256"])
            counters["timings"]["save_seconds"] = round(perf_counter() - start, 3)
            counters.update(result="accepted", snapshot_id=str(snapshot["id"]), file_name=file.name)
            if counters["mode"] == "update":
                self.ready_for_publication(unit, fresh, run, counters, snapshot)
            else:
                self.finish(unit, fresh, run, "completed", counters)
        self.rotate(source)

    @staticmethod
    def ready_for_publication(unit, job, run, counters, snapshot) -> None:
        """Сохраняет контрольную точку между получением и размещением прайса."""
        counters["publication_snapshot_id"] = str(snapshot["id"])
        unit.update(
            "source_runs",
            run["id"],
            status="running",
            counters=counters,
            input_sha256=snapshot["content_sha256"],
        )
        unit.event(job["id"], "source.snapshot_accepted", "Снимок принят, начинается публикация")

    def file_destination(self, key, price_date, sha: str) -> Path:
        """Различает разные версии прайса с одинаковой датой."""
        folder = self.root / key
        prefix = f"catalog_{price_date:%Y%m%d}"
        dest = folder / f"{prefix}.xlsx"
        if dest.exists() and digest(dest) != sha:
            dest = folder / f"{prefix}_{sha}.xlsx"
        return dest

    def keep_file(self, original: Path, dest: Path, sha: str) -> None:
        """Атомарно публикует проверенный Excel после записи строк в транзакции."""
        if dest.exists():
            if digest(dest) == sha:
                return
            raise SourceFormatError("Имя сохранения уже занято другой версией")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False) as target:
            temporary = Path(target.name)
            try:
                with original.open("rb") as source:
                    shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
                target.close()
                temporary.replace(dest)
            finally:
                target.close()
                temporary.unlink(missing_ok=True)

    def cleanup(self) -> int:
        """Обслуживает просроченные загрузки, оставляя очередь и файлы рабочих задач."""
        cutoff = datetime.now(UTC) - timedelta(seconds=self.ttl)
        removed = 0
        for path in self.staging.glob("*"):
            try:
                if datetime.fromtimestamp(path.stat().st_mtime, UTC) >= cutoff:
                    continue
            except FileNotFoundError:
                continue
            if path.suffix == ".xlsx":
                try:
                    run_id = UUID(path.stem)
                except ValueError:
                    continue
                with self.store.transaction() as unit:
                    jobs = [
                        unit.get("ingest_jobs", row["id"], lock=True)
                        for row in unit.all("ingest_jobs", supplier_run_id=run_id)
                    ]
                    if any(
                        job["status"] in {"queued", "running", "cancel_requested"} for job in jobs
                    ):
                        continue
                    path.unlink(missing_ok=True)
                    removed += 1
            elif path.suffix == ".part":
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def rotate(self, source: dict) -> None:
        """Удаляет только известные SQL старые Excel, не затрагивая историю и локальные файлы."""
        try:
            with self.store.transaction() as unit:
                rows = self.repository.snapshots(unit, source["id"], files_only=True, limit=100)
                for row in rows[2:]:
                    (self.root / source["source_key"] / row["file_name"]).unlink(missing_ok=True)
                    unit.update("source_catalog_snapshots", row["id"], file_name=None)
        except OSError:
            logging.getLogger(__name__).warning(
                "Отложена ротация файлов источника %s", source["source_key"]
            )


def noop() -> None:
    """Проверка локального файла не связана с отменяемым заданием."""


@timed("source_parse")
def parse_local(path: Path, adapter) -> dict:
    """Проверяет локальный полный XLSX без SQL и сети."""
    start = perf_counter()
    result = adapter.parse(path, noop)
    return json_value(
        {
            "price_date": result.price_date,
            "sha256": digest(path),
            "bytes": path.stat().st_size,
            "statistics": result.statistics,
            "issues": result.issues,
            "parser_version": result.version,
            "parse_seconds": round(perf_counter() - start, 3),
        }
    )
