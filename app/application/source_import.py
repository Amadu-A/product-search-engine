# app/application/source_import.py
"""Управляет источниками и принимает прайсы через общую долговременную очередь."""

import hashlib
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.domain.catalog import (
    CatalogError,
    ConflictError,
    DependencyUnavailable,
    json_value,
    normalize_text,
)
from app.observability import timed


class SourceCanceled(Exception):
    """Завершает текущий запрос в безопасной точке до публикации версии."""


def digest(path: Path) -> str:
    """Вычисляет SHA-256 без загрузки всего файла в память."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class SourceImport:
    """Координирует конфигурацию, получение файла и транзакцию снимка."""

    def __init__(self, store, repository, adapters, queue, root: Path = Path("data/sources")):
        """Получает существующее хранилище, очередь и реестр адаптеров."""
        self.store, self.repository, self.adapters, self.queue = store, repository, adapters, queue
        self.root = root

    def configuration(self, values: dict) -> dict:
        """Проверяет адреса, тип и доступный адаптер до записи в SQL."""
        adapter = self.adapters.get(values["adapter_key"])
        if not adapter or adapter.kind != values["kind"]:
            raise CatalogError("Выберите реализованный адаптер для этого типа источника")
        name = normalize_text(values["name"])
        home, publication = (supplier_url(values[key]) for key in ("base_url", "publication_url"))
        if not name or not home or not publication:
            raise CatalogError("Укажите название и два корректных публичных HTTPS-адреса")
        return {**values, "name": name, "base_url": home, "publication_url": publication}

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

    def submit(self, source_id, mode: str) -> dict:
        """Размещает ручную проверку или принятие в общей очереди."""
        with self.store.transaction() as unit:
            source = self.read_source(unit, source_id, lock=True)
            if not source["enabled"] or source["access_policy"] == "blocked":
                raise ConflictError("Источник отключён")
            job = self.repository.queue(unit, source, mode)
        try:
            self.queue.publish(str(job["id"]))
        except DependencyUnavailable:
            logging.getLogger(__name__).warning(
                "Задание поставщика сохранено для повторной доставки"
            )
        return self.report(job["id"])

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
            if job["status"] == "queued":
                run = unit.get("source_runs", job["supplier_run_id"])
                self.finish(unit, job, run, "canceled", {**run["counters"], "result": "canceled"})
            elif job["status"] == "running":
                unit.update("ingest_jobs", job_id, status="cancel_requested", cancel_requested=True)
                unit.event(job["id"], "source.stopping", "Запрошена остановка получения прайса")
        return self.report(job_id)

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
            if unit.get("ingest_jobs", job_id)["cancel_requested"]:
                raise SourceCanceled

    def finish(self, unit, job: dict, run: dict, status: str, counters: dict) -> None:
        """Фиксирует результат задания и журнала поставщика в одном коммите."""
        now = datetime.now(UTC)
        run_status = "cancelled" if status == "canceled" else status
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
            processed_count=4 if status == "completed" else job["processed_count"],
            error_count=int(status == "failed"),
        )
        unit.event(job["id"], "source." + status, reason or "Операция поставщика завершена")

    def draft_check(self, values: dict) -> dict:
        """Проверяет ещё не сохранённые настройки без принятия версии."""
        config = self.configuration(values)
        adapter = self.adapters[config["adapter_key"]]
        with TemporaryDirectory(dir=Path(".tmp/temp")) as folder:
            path = Path(folder) / "price.xlsx"
            url = adapter.download(config["publication_url"], path, lambda _: None)
            result = adapter.parse(path, noop)
            if result.statistics["errors"]:
                raise SourceFormatError("В прайсе есть ошибки строк или конфликтующие ЕНС")
            return json_value(
                {
                    "download_url": url,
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
        counters = {**run["counters"], "timings": {}}
        try:
            with TemporaryDirectory(dir=Path(".tmp/temp")) as folder:
                self.retrieve(job, run, source, counters, Path(folder) / "price.xlsx")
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
                self.finish(
                    unit,
                    fresh,
                    run,
                    "canceled" if canceled else "failed",
                    {
                        **counters,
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
                    self.finish(
                        unit,
                        fresh,
                        run,
                        "failed",
                        {
                            **counters,
                            "result": "storage_error",
                            "reason": "Не удалось сохранить результат прайса",
                        },
                    )

    def retrieve(self, job, run, source, counters, path) -> None:
        """Получает, разбирает и при ручном запуске принимает проверенную версию."""
        jid, rid = job["id"], run["id"]
        adapter = self.adapters[counters["adapter"]]
        self.progress(jid, rid, 0, counters, "Получаю страницу публикации")

        def found(url: str) -> None:
            """Сохраняет URL, в том числе если отдельный Excel будет недоступен."""
            counters["download_url"] = url
            self.progress(jid, rid, 1, counters, "Найдена ссылка на Excel")

        started = perf_counter()
        try:
            url = adapter.download(counters["publication_url"], path, found)
        finally:
            counters["timings"]["download_seconds"] = round(perf_counter() - started, 3)
        size, sha = path.stat().st_size, digest(path)
        downloaded = datetime.now(UTC)
        counters.update(
            download_url=url, downloaded_at=downloaded.isoformat(), bytes=size, sha256=sha
        )
        self.progress(jid, rid, 2, counters, "Excel получен, проверяю формат и содержимое")
        with self.store.transaction() as unit:
            old = unit.all("source_catalog_snapshots", source_id=source["id"], content_sha256=sha)
            if old:
                row = old[0]
                counters.update(
                    result="unchanged",
                    snapshot_id=str(row["id"]),
                    statistics=row["statistics"],
                    price_date=row["price_date"].isoformat(),
                )
                fresh = unit.get("ingest_jobs", jid, lock=True)
                if fresh["cancel_requested"]:
                    raise SourceCanceled
                self.finish(unit, fresh, run, "completed", counters)
                return
        started = perf_counter()
        result = adapter.parse(path, lambda: self.checkpoint(jid))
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
        metadata = {
            "content_sha256": sha,
            "file_size": size,
            "downloaded_at": downloaded,
            "publication_url": counters["publication_url"],
            "download_url": url,
        }
        if counters["mode"] == "check":
            with self.store.transaction() as unit:
                fresh = unit.get("ingest_jobs", jid, lock=True)
                if fresh["cancel_requested"]:
                    raise SourceCanceled
                self.finish(unit, fresh, run, "completed", {**counters, "result": "checked"})
        else:
            self.accept(job, run, source, counters, path, metadata, result)

    def accept(self, job, run, source, counters, path, metadata, result) -> None:
        """Публикует полную версию атомарно по SQL, затем освобождает старые файлы."""
        start = perf_counter()
        with self.store.transaction() as unit:
            fresh = unit.get("ingest_jobs", job["id"], lock=True)
            if fresh["cancel_requested"]:
                raise SourceCanceled
            file = self.keep_file(
                source["source_key"], path, result.price_date, metadata["content_sha256"]
            )
            snapshot = self.repository.save(
                unit, source, run, {**metadata, "file_name": file.name}, result
            )
            counters["timings"]["save_seconds"] = round(perf_counter() - start, 3)
            self.finish(
                unit,
                fresh,
                run,
                "completed",
                {
                    **counters,
                    "result": "accepted",
                    "snapshot_id": str(snapshot["id"]),
                    "file_name": file.name,
                },
            )
        self.rotate(source)

    def keep_file(self, key, original: Path, price_date, sha) -> Path:
        """Сохраняет исходный Excel, защищая разные версии с одной датой."""
        folder = self.root / key
        folder.mkdir(parents=True, exist_ok=True)
        prefix = f"catalog_{price_date:%Y%m%d}"
        dest = folder / f"{prefix}.xlsx"
        if dest.exists() and digest(dest) != sha:
            dest = folder / f"{prefix}_{sha}.xlsx"
        if dest.exists():
            if digest(dest) == sha:
                return dest
            raise SourceFormatError("Имя сохранения уже занято другой версией")
        created = False
        try:
            with original.open("rb") as source, dest.open("xb") as target:
                created = True
                shutil.copyfileobj(source, target)
        except OSError:
            if created:
                dest.unlink()
            raise
        return dest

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
