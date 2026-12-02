# app/infrastructure/sources/registry.py
"""Подключает только реализованные адаптеры опубликованных прайсов."""

from app.infrastructure.sources.santech import SantechAdapter


def source_adapters(http, settings) -> dict:
    """Возвращает реестр для валидации конфигурации и выбора адаптера."""
    return {"santech": SantechAdapter(http, settings)}
