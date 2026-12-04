# app/presentation/sources.py
"""HTTP-команды существующих экранов источников и обновления прайсов."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Query, UploadFile
from pydantic import BaseModel, Field


class SourceInput(BaseModel):
    """Проверяемые реквизиты управляемого источника."""

    name: str = Field(min_length=1, max_length=160)
    base_url: str = Field(min_length=1, max_length=2000)
    publication_url: str = Field(min_length=1, max_length=2000)
    kind: Literal["price_file"]
    adapter_key: str = Field(min_length=1, max_length=64)
    enabled: bool = True
    respect_robots_txt: bool = True
    schedule_enabled: bool = False
    schedule_period: Literal["daily", "weekly"] = "weekly"
    schedule_weekday: int = Field(default=3, ge=0, le=6)
    schedule_minute_utc: int = Field(default=300, ge=0, le=1439)


class GroupApproval(BaseModel):
    """Подтверждает категорию существующей группы или обоснованное предложение."""

    category_id: UUID | None = None
    create: bool = False


class SourceConfirmation(BaseModel):
    """Точная контрольная сумма подтверждаемого оператором файла."""

    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def source_routes(service) -> APIRouter:
    """Привязывает UI и Swagger к одному use-case и общей очереди."""
    router = APIRouter(prefix="/api/v1", tags=["Прайсы поставщиков"])

    @router.get("/supplier-sources")
    def sources():
        """Показывает зарегистрированные источники и доступные адаптеры."""
        return service.list_sources()

    @router.post("/supplier-sources", status_code=201)
    def create(values: SourceInput):
        """Добавляет новый управляемый источник."""
        return service.save(values.model_dump())

    @router.put("/supplier-sources/{source_id}")
    def update(source_id: UUID, values: SourceInput):
        """Обновляет реквизиты и признак активности."""
        return service.save(values.model_dump(), source_id)

    @router.post("/supplier-sources/check")
    def check(values: SourceInput):
        """Проверяет ссылку и формат до сохранения настроек."""
        return service.draft_check(values.model_dump())

    @router.post("/supplier-sources/{source_id}/jobs", status_code=202)
    def start(
        source_id: UUID, mode: Literal["check", "import", "analyze", "publish", "update"] = "import"
    ):
        """Отправляет проверку или получение прайса существующему worker."""
        return service.submit(source_id, mode)

    @router.post("/supplier-sources/{source_id}/upload", status_code=202)
    def upload(source_id: UUID, file: Annotated[UploadFile, File()]):
        """Выбирает тот же сценарий приёма с входом из ручной загрузки."""
        try:
            return service.submit(
                source_id, "import", stream=file.file, filename=file.filename or ""
            )
        finally:
            file.file.close()

    @router.get("/supplier-jobs/{job_id}")
    def report(job_id: UUID):
        """Показывает результат и события, сохранённые вне браузера."""
        return service.report(job_id)

    @router.post("/supplier-jobs/{job_id}/cancel")
    def stop(job_id: UUID):
        """Запрашивает остановку операции поставщика."""
        return service.stop(job_id)

    @router.post("/supplier-jobs/{job_id}/resume", status_code=202)
    def resume(job_id: UUID):
        """Продолжает остановленную операцию с её последней контрольной точки."""
        return service.resume(job_id)

    @router.get("/supplier-sources/{source_id}/groups")
    def groups(
        source_id: UUID,
        after: Annotated[str, Query(max_length=64)] = "",
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ):
        """Показывает сохранённые соответствия групп поставщика."""
        return service.groups(source_id, after, limit)

    @router.post("/supplier-offers/{offer_id}/separate")
    def separate(offer_id: UUID):
        """Создаёт отдельную карточку для предложения и защищает ручное решение."""
        return service.publication.separate_offer(offer_id)

    @router.post("/supplier-sources/{source_id}/groups/{mapping_id}/approve")
    def approve_group(source_id: UUID, mapping_id: UUID, value: GroupApproval):
        """Сохраняет подтверждённое соответствие после проверки дерева."""
        return service.group_approval(source_id, mapping_id, value.category_id, value.create)

    @router.get("/supplier-snapshots/{snapshot_id}/issues")
    def issues(
        snapshot_id: UUID,
        after: Annotated[str, Query(max_length=200)] = "",
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ):
        """Показывает причины, по которым отдельные ЕНС не опубликованы полностью."""
        return service.issues(snapshot_id, after, limit)

    @router.post("/supplier-jobs/{job_id}/confirm", status_code=202)
    def confirm(job_id: UUID, value: SourceConfirmation):
        """Возвращает проверенную оператором версию в общую очередь."""
        return service.confirm(job_id, value.sha256)

    @router.get("/supplier-sources/{source_id}/snapshots")
    def versions(source_id: UUID):
        """Перечисляет принятые версии источника."""
        return service.versions(source_id)

    @router.get("/supplier-snapshots/{snapshot_id}")
    def snapshot(
        snapshot_id: UUID,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        ens: Annotated[str | None, Query(max_length=200)] = None,
        jde: Annotated[str | None, Query(max_length=200)] = None,
    ):
        """Возвращает дерево и часть неизменяемого состава с точным фильтром ЕНС или JDE."""
        return service.snapshot(snapshot_id, offset, limit, ens, jde)

    return router
