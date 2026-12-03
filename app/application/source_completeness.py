# app/application/source_completeness.py
"""Сравнивает новый прайс с принятым снимком, сохраняя основания для ручной проверки."""

from app.application.source_ports import SourcePriceList

MAX_DROP = 0.20
MAX_GROUP_DROP = 0.25
MAX_PRICE_COVERAGE_LOSS = 0.10


def completeness(result: SourcePriceList, baseline: dict, old_ens: set, old_jde: set) -> dict:
    """Возвращает изменения состава и причины, по которым версию следует проверить."""
    previous, current = baseline["statistics"], result.statistics
    ens = {row["values"]["ens_number"] for row in result.rows}
    jde = {row["values"]["jde_number"] for row in result.rows} - {None, ""}
    removed, new = old_ens - ens, ens - old_ens
    dropped_jde = old_jde - jde
    old_groups = {(row["kind"], tuple(row["path"])) for row in baseline["groups"]}
    groups = {(row["kind"], tuple(row["path"])) for row in result.groups}
    missing_groups = old_groups - groups
    reasons = []
    if result.price_date < baseline["price_date"]:
        reasons.append("Дата прайса старше действующего снимка")
    for key, label in (("product_rows", "товарных строк"), ("unique_ens", "уникальных ЕНС")):
        if current[key] < previous[key] * (1 - MAX_DROP):
            reasons.append(f"Существенно сократилось количество {label}")
    if len(removed) > len(old_ens) * MAX_DROP:
        reasons.append("Отсутствует значительная доля ЕНС действующего снимка")
    if len(dropped_jde) > len(old_jde) * MAX_DROP:
        reasons.append("Отсутствует значительная доля JDE действующего снимка")
    if len(missing_groups) > len(old_groups) * MAX_GROUP_DROP:
        reasons.append("Пропала значительная доля исходных групп")
    old_coverage = previous["priced_rows"] / previous["product_rows"]
    coverage = current["priced_rows"] / current["product_rows"]
    if old_coverage - coverage > MAX_PRICE_COVERAGE_LOSS:
        reasons.append("Существенно снизилась доля строк с числовой ценой")
    return {
        "baseline_id": str(baseline["id"]),
        "baseline_price_date": baseline["price_date"].isoformat(),
        "reasons": reasons,
        "previous_rows": previous["product_rows"],
        "current_rows": current["product_rows"],
        "previous_ens": len(old_ens),
        "current_ens": len(ens),
        "missing_ens": len(removed),
        "new_ens": len(new),
        "missing_ens_examples": sorted(removed)[:10],
        "previous_jde": len(old_jde),
        "current_jde": len(jde),
        "missing_jde": len(dropped_jde),
        "missing_groups": len(missing_groups),
        "new_groups": len(groups - old_groups),
        "previous_price_coverage": round(old_coverage, 6),
        "price_coverage": round(coverage, 6),
        "invalid_rows": current["errors"],
    }
