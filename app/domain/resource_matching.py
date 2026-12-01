# app/domain/resource_matching.py
"""Правила соответствия ресурсу без влияния на идентичность Product."""

from uuid import UUID

from app.domain.catalog import normalized_key
from app.domain.product_identity import source_features


def resolve_ksr(context: dict, reply: dict, fields: dict, answer: dict) -> dict | None:
    """Проверяет коды и отдельно оставляет группу при неподтверждённом исполнении."""
    if not context:
        return None
    group = next((g for g in context["groups"] if g["code"] == reply.get("ksr_group_code")), None)
    resource = next(
        (r for r in context["resources"] if r["code"] == reply.get("ksr_resource_code")), None
    )
    exact = bool(
        group
        and resource
        and resource["group_code"] == group["code"]
        and resource_agrees(fields, answer, resource)
    )
    return {
        "version_id": UUID(context["version_id"]),
        "group_code": group["code"] if group else None,
        "resource_code": resource["code"] if exact else None,
        "status": "matched" if group else "not_found",
        "reason": (
            "Подходящая группа КСР не найдена"
            if not group
            else "Группа установлена, точное исполнение ресурса не подтверждено"
            if not exact
            else reply.get("reason", "")[:240]
        ),
    }


def resource_agrees(fields: dict, answer: dict, resource: dict) -> bool:
    """Требует совпадения наименования, единицы и проверяемых признаков исполнения."""
    name = fields.get("name") or ""
    technical = fields.get("technical_characteristics") or ""
    actual = source_features(f"{name} {technical}", answer)
    expected = source_features(resource["name"], {})
    unit = normalized_key(resource["unit"])
    known_unit = normalized_key(fields.get("unit"))
    if unit != known_unit or not unit:
        return False
    if any(key not in actual or actual[key] != value for key, value in expected.items()):
        return False
    return normalized_key(name) == normalized_key(resource["name"])
