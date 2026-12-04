# app/domain/source_publication.py
"""Детерминированные признаки публикации и расписание прайсов."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain.catalog import fingerprint, normalize_text
from app.domain.product_identity import identity_conflicts, identity_profile, text_key

WORDS = re.compile(r"[а-яё]+", re.I)
PLURAL_ENDING = re.compile(
    r"(овыми|евыми|ыми|ими|ого|его|ому|ему|ый|ий|ая|ое|ые|ие|ой|ей|ов|ев|ы|и|а|я|ь)$"
)
COMMERCIAL = {"акция", "остаток", "остатки", "распродажа", "скидка", "спецпредложение", "уценка"}
PRICE_FIELDS = {"price_with_vat", "price_without_vat", "price_flags", "currency", "unit"}
SUPPLIER_POLICY = 1


def source_group_key(path: list[str]) -> str:
    """Адресует исходную группу независимо от названий, реквизитов и цен товаров."""
    return fingerprint(path)


def next_source_run(source: dict, after: datetime) -> datetime | None:
    """Выбирает ближайший будущий запуск относительно UTC, без исторического цикла."""
    if not (source["enabled"] and source["schedule_enabled"] and source["published_snapshot_id"]):
        return None
    hour, minute = divmod(source["schedule_minute_utc"], 60)
    after = after.astimezone(UTC)
    run = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if source["schedule_period"] == "daily":
        return run if run > after else run + timedelta(days=1)
    run += timedelta(days=(source["schedule_weekday"] - run.weekday()) % 7)
    return run if run > after else run + timedelta(days=7)


def group_words(value: str, brand: str | None = None) -> list[str]:
    """Убирает буквенно-цифровые серии и известный бренд, сохраняя назначение."""
    value = value.casefold()
    if brand:
        value = re.sub(r"(?<!\w)" + re.escape(brand.casefold()) + r"(?!\w)", " ", value)
    return [word for word in WORDS.findall(value) if len(word) > 2 and word not in COMMERCIAL]


def group_terms(words: list[str]) -> tuple[str, ...]:
    """Сопоставляет распространённые формы существительных и прилагательных."""
    return tuple(
        sorted(
            {
                PLURAL_ENDING.sub("", word.replace("ё", "е"), count=1) if len(word) >= 5 else word
                for word in words
            }
        )
    )


def group_signature(record: dict) -> tuple[str, str, bool]:
    """Разделяет смешанные группы по наблюдаемому назначению каждой первичной строки."""
    fields, path = record["fields"], record["category_path"]
    words = group_words(fields["name"], fields.get("brand"))
    terms = set(group_terms(words))
    group = next(
        (tokens for part in reversed(path) if (tokens := group_words(part, fields.get("brand")))),
        [],
    )
    coherent = bool(group) and set(group_terms(group)) <= terms
    label = " ".join(group if coherent else words[:3])
    signature = group_terms(group if coherent else words[:3])
    return fingerprint([path, signature]), label, coherent


def price_values(fields: dict) -> dict:
    """Хранит Decimal и фактический статус обеих цен поставщика."""
    vat, net = (fields.get(name) for name in ("price_with_vat", "price_without_vat"))
    amount_with_vat = Decimal(vat) if vat is not None else None
    amount_without_vat = Decimal(net) if net is not None else None
    amount = amount_with_vat if amount_with_vat is not None else amount_without_vat
    flags = fields.get("price_flags", {})
    return {
        "amount": amount,
        "amount_with_vat": amount_with_vat,
        "amount_without_vat": amount_without_vat,
        "currency": fields.get("currency"),
        "sale_unit": fields.get("unit") or None,
        "vat_status": "included"
        if vat is not None
        else "excluded"
        if net is not None
        else "unknown",
        "price_status": "numeric"
        if amount is not None
        else "on_request"
        if "on_request" in flags.values()
        else "missing",
    }


def record_changes(before: dict, current: dict) -> tuple[bool, bool, bool]:
    """Сравнивает цены, товарные сведения и исходное размещение независимо."""
    old, new = before["fields"], current["fields"]
    ignore = PRICE_FIELDS | {"price_date", "source"}
    old_facts, new_facts = (
        {k: v for k, v in fields.items() if k not in ignore and v is not None}
        for fields in (old, new)
    )
    return (
        (price_values(old), old.get("price_flags")) != (price_values(new), new.get("price_flags")),
        old_facts != new_facts,
        before["category_path"] != current["category_path"],
    )


def reused_code(before: dict, current: dict) -> list[str]:
    """Останавливает обновление цены при противоречии исполнения или реквизитов."""
    conflicts = identity_conflicts(identity_profile(before), identity_profile(current))
    for field in ("jde_number", "article", "sku", "unit"):
        old, new = (text_key(row.get(field)) for row in (before, current))
        if old and new and old != new:
            conflicts.append(field)
    old, new = (
        set(group_terms(group_words(row["name"], row.get("brand")))) for row in (before, current)
    )
    if old and new and old.isdisjoint(new):
        conflicts.append("product_type")
    return sorted(set(conflicts))


def source_title(fields: dict) -> str | None:
    """Требует описания конкретной позиции, сохраняя первое корректное название."""
    title = normalize_text(fields.get("name"))
    return title if title and re.search(r"[^\W\d_]{2,}", title) else None
