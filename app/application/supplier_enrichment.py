# app/application/supplier_enrichment.py
"""Проверяет совместимость сведений поставщика и готовит контекст для импорта."""

import re

from app.domain.product_identity import identity_conflicts, identity_profile, source_codes, text_key


def supplier_context(fields: dict, observation: dict) -> tuple[dict, dict, dict] | None:
    """Использует документ только при совместимости исходных и новых сведений."""
    facts = observation["facts"]
    codes = set(source_codes(fields["name"]))
    found = {text_key(facts.get(key)) for key in ("mpn", "seller_sku")} - {""}
    if codes and not codes & found:
        return None
    if not codes:
        raw_words = set(re.findall(r"[^\W\d_]{3,}", fields["name"].casefold()))
        if not raw_words.intersection(re.findall(r"[^\W\d_]{3,}", facts["title"].casefold())):
            return None
    original = identity_profile(fields)
    attributes = [{**row, "evidence_ids": ["supplier_page"]} for row in facts["characteristics"]]
    technical = "; ".join(
        f"{row['name']}: {row['value']} {row['unit'] or ''}".strip() for row in attributes
    )
    derived = {
        **fields,
        "name": facts["title"],
        "technical_characteristics": "; ".join(
            filter(None, (fields.get("technical_characteristics"), technical))
        ),
        **{key: facts[key] for key in ("brand", "manufacturer", "mpn") if facts.get(key)},
    }
    profile = identity_profile(derived)
    if identity_conflicts(original, profile):
        return None
    for key in ("brand", "manufacturer", "mpn"):
        if facts.get(key):
            profile["claims"][key].update(
                evidence="verified_document", reference=observation["source_url"]
            )
    path = list(dict.fromkeys([*facts["breadcrumbs"], *filter(None, [facts["site_category"]])]))
    answer = {
        "status": "recognized",
        "record_kind": "product_candidate",
        "product_type": facts["title"],
        "generic_type": None,
        "purpose": " → ".join(path) or None,
        "supplier_category_path": path,
        "original_source_product_name": fields["name"],
        "applications": [],
        "attributes": attributes,
        "evidence_ids": ["supplier_page"],
        "reason": "Извлечено из карточки поставщика",
    }
    # Оригинальное наименование, реквизиты предложения и цена остаются исходными.
    return (
        {
            **fields,
            "supplier_title": facts["title"],
            "technical_characteristics": derived["technical_characteristics"],
        },
        answer,
        profile,
    )
