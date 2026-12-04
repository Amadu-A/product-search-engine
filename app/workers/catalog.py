# app/workers/catalog.py
"""Checkpoint worker; закрытие браузера не останавливает обработку."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.catalog_bootstrap import build_catalog
from app.domain.catalog import DependencyUnavailable
from app.settings import Settings


def sync_index(service) -> None:
    """Локализует сбой векторной проекции и оставляет доступными задания PostgreSQL."""
    try:
        service.index.sync()
    except Exception as error:
        logging.warning("Синхронизация индекса отложена (%s)", type(error).__name__)


def run(settings: Settings | None = None, once=False) -> dict:
    """Ограничивает concurrency, восстанавливает lease и выполняет startup reconciliation."""
    settings = settings or Settings()
    service = build_catalog(settings)
    last_sync = last_delivery = last_cleanup = last_schedule = float("-inf")
    index_task = None
    futures = set()
    with (
        ThreadPoolExecutor(max_workers=settings.worker_concurrency) as pool,
        ThreadPoolExecutor(max_workers=1) as index_pool,
    ):
        while True:
            Path(".tmp/reports/worker-heartbeat").touch()
            service.store.recover(settings.worker_lease_seconds)
            if time.monotonic() - last_schedule >= 15:
                service.source_import.schedule()
                last_schedule = time.monotonic()
            if time.monotonic() - last_cleanup >= 300:
                service.cleanup_uploads()
                last_cleanup = time.monotonic()
            if index_task is not None and index_task.done():
                index_task.result()
                index_task = None
                last_sync = time.monotonic()
            elapsed = time.monotonic() - last_sync
            if settings.taxonomy_index_worker_enabled and index_task is None and elapsed >= 5:
                if (
                    elapsed >= settings.taxonomy_reconcile_interval_seconds
                    or (service.index.status()["retryable_events"])
                ):
                    if once:
                        sync_index(service)
                    else:
                        index_task = index_pool.submit(sync_index, service)
            done = {future for future in futures if future.done()}
            for future in done:
                future.result()
            futures -= done
            if len(futures) < settings.worker_concurrency:
                if settings.job_transport == "rabbitmq":
                    try:
                        if time.monotonic() - last_delivery > 15:
                            for job_id in service.store.queued_job_ids(limit=10):
                                service.queue.publish(job_id)
                            last_delivery = time.monotonic()
                        message = service.queue.receive()
                        if message:
                            connection, (channel, tag), identifier = message
                            claimed = service.store.claim_job(identifier)
                            if claimed:
                                futures.add(pool.submit(service.process, claimed))
                            channel.basic_ack(tag)
                            connection.close()
                    except DependencyUnavailable:
                        logging.warning("Project RabbitMQ недоступен; queued jobs сохранены")
                else:
                    claimed = service.store.claim_job()
                    if claimed:
                        futures.add(pool.submit(service.process, claimed))
            if once:
                for future in futures:
                    future.result()
                return {"status": "worker_once_completed", "mode": settings.inference_mode}
            time.sleep(settings.worker_poll_seconds)
