# app/application/supplier_enrichment.py
"""Проверяет совместимость сведений поставщика и готовит контекст для импорта."""

import json
import re
from ipaddress import ip_address
from urllib.parse import urlsplit, urlunsplit

from app.domain.product_identity import (
    IDENTIFIERS,
    identity_conflicts,
    identity_key,
    identity_profile,
    literal,
    source_codes,
    text_key,
)

SUPPLIER_EVIDENCE_VERSION = 2
CLAIM_FIELDS = {"seller_code": "seller_sku", **{key: key for key in IDENTIFIERS}}
DNS_NAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


def supplier_url(value: str) -> str | None:
    """Нормализует HTTPS-адрес без учётных данных, фрагмента и произвольного порта."""
    if (
        len(value) > 2000
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.port not in {None, 443}
            or parts.username is not None
        ):
            return None
        host = parts.hostname.encode("idna").decode("ascii").rstrip(".").lower()
        if "%" in host:
            return None
        try:
            address = ip_address(host)
        except ValueError:
            if len(host) > 253 or not DNS_NAME.fullmatch(host):
                return None
        else:
            host = f"[{address}]" if address.version == 6 else str(address)
        return urlunsplit(("https", host, parts.path or "/", parts.query, ""))
    except (UnicodeError, ValueError):
        return None


def supplier_bundle(bundle: dict, observation: dict, max_chars: int) -> dict:
    """Передаёт ограниченные факты страницы с ключом, зависящим от документа и парсера."""
    facts = observation["facts"]
    result = {
        **bundle,
        "supplier_page": {
            "sha256": observation["content_sha256"],
            "version": SUPPLIER_EVIDENCE_VERSION,
            "status": observation["status"],
            "method": observation["method"],
            "structure": facts.get("structure", {}),
        },
        "evidence": list(bundle["evidence"]),
    }
    for field in (
        "title",
        "brand",
        "manufacturer",
        "mpn",
        "model",
        "seller_sku",
        "product_type",
        "purpose",
        "site_category",
        "breadcrumbs",
        "characteristics",
        "description",
        "page_text",
    ):
        if not (value := facts.get(field)):
            continue
        if field == "characteristics":
            value = "; ".join(
                f"{row['name']}: {row['value']} {row['unit'] or ''}".strip() for row in value
            )
        elif isinstance(value, list):
            value = " → ".join(value)
        result["evidence"].append(
            {"evidence_id": f"supplier_{field}", "source_kind": "supplier_page", "text": value}
        )
        if len(json.dumps(result, ensure_ascii=False)) > max_chars:
            result["evidence"].pop()
    return result


def proven_source_product(fields: dict, previous: dict | None) -> bool:
    """Проверяет самостоятельное доказательство конкретного исполнения из исходной строки."""
    return identity_key(identity_profile(fields, previous)) is not None


def supplier_identifiers(facts: dict, answer: dict | None) -> dict:
    """Берёт только определённые реквизиты страницы и дословные доказательства answer_1."""
    identifiers = dict((answer or {}).get("identifiers", {}))
    for kind, field in CLAIM_FIELDS.items():
        if value := facts.get(field):
            identifiers[kind] = {
                "value": value,
                "origin": "source",
                "evidence_ids": [f"supplier_{field}"],
            }
        else:
            identifiers.setdefault(kind, None)
    return identifiers


def supplier_context(
    fields: dict, observation: dict, understood: dict | None = None
) -> tuple[dict, dict, dict] | None:
    """Сверяет исходные идентификаторы и формирует контекст из подтверждённых фактов."""
    facts = observation["facts"]
    title = facts.get("title") or fields["name"]
    identifiers = supplier_identifiers(facts, understood)
    document_claims = {
        key: claim["value"]
        for key, claim in identifiers.items()
        if claim
        and claim["origin"] == "source"
        and any(ref.startswith("supplier_") for ref in claim["evidence_ids"])
    }
    codes = set(source_codes(fields["name"]))
    found = {text_key(document_claims.get(key)) for key in (*IDENTIFIERS, "seller_code")} - {""}
    compatible_code = codes & found if found else any(literal(code, title) for code in codes)
    if codes and not compatible_code:
        return None
    if not codes and not (
        set(re.findall(r"[^\W\d_]{3,}", fields["name"].casefold()))
        & set(re.findall(r"[^\W\d_]{3,}", title.casefold()))
    ):
        return None
    original = identity_profile(fields, understood)
    attributes = [
        {**row, "evidence_ids": ["supplier_characteristics"]}
        for row in facts.get("characteristics", [])
    ]
    attributes.extend((understood or {}).get("attributes", []))
    technical = "; ".join(
        f"{row['name']}: {row['value']} {row['unit'] or ''}".strip() for row in attributes
    )
    derived = {
        **fields,
        "name": title,
        "technical_characteristics": "; ".join(
            filter(None, (fields.get("technical_characteristics"), technical))
        ),
        **{key: document_claims[key] for key in IDENTIFIERS if key in document_claims},
    }
    profile = identity_profile(derived, understood)
    if identity_conflicts(original, profile):
        return None
    for key in IDENTIFIERS:
        if key in document_claims:
            profile["claims"][key].update(
                evidence="verified_document", reference=observation["source_url"]
            )
    path = list(
        dict.fromkeys([*facts.get("breadcrumbs", []), *filter(None, [facts.get("site_category")])])
    )
    answer = {
        "generic_type": None,
        "applications": [],
        "reason": "Извлечено из карточки поставщика",
        **(understood or {}),
        "status": "recognized",
        "record_kind": "product_candidate",
        "product_type": (understood or {}).get("product_type")
        or facts.get("product_type")
        or title,
        "purpose": (understood or {}).get("purpose")
        or facts.get("purpose")
        or " → ".join(path)
        or None,
        "supplier_category_path": path,
        "original_source_product_name": fields["name"],
        "identifiers": identifiers,
        "attributes": attributes,
        "evidence_ids": sorted(
            set((understood or {}).get("evidence_ids", [])) | {"supplier_title"}
        ),
        **{
            f"{key}_candidate": document_claims.get(key) for key in ("brand", "manufacturer", "mpn")
        },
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
