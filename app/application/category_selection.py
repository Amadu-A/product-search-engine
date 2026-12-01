# app/application/category_selection.py
"""Одношаговый выбор категории и чтение исторических предложений."""

from collections.abc import Callable
from dataclasses import dataclass, field

from app.application.catalog_ports import CatalogStore, CategorySearch, Understanding
from app.domain.catalog import (
    DependencyUnavailable,
    InvalidModelOutput,
    approved_category_exclusion,
    json_value,
)
from app.domain.resource_matching import resolve_ksr

Event = Callable[[str, str, dict], None]


def candidate_view(row: dict) -> dict:
    """Передаёт актуальный путь и только утверждённую семантику."""
    return json_value(
        {
            "category_id": row["id"],
            **{
                key: row[key]
                for key in (
                    "name",
                    "path_ids",
                    "path_names",
                    "is_active",
                    "is_assignable",
                    "review_status",
                )
            },
            "ancestor_exclusions": row.get("ancestor_exclusions", []),
            "aliases": row.get("aliases", []),
            "review_status_allowed": row["review_status"] in {"approved", "provisional"},
            **{
                key: row.get("semantic_" + key) if row["review_status"] == "approved" else None
                for key in ("description", "purpose", "exclusions")
            },
        }
    )


def suggested_category_ids(decision: dict) -> list[str]:
    """Извлекает только UUID, которые VLM выбрала или сравнила, и учитывает прямые отказы."""
    evidence = decision["evidence"]
    if evidence.get("strategy") == "answer_2_v2":
        suggested = evidence.get("suggested_id")
        return [suggested] if suggested else []
    hybrid = evidence.get("hybrid", evidence)
    ranked: list[str] = []
    rejected = set(evidence.get("semantic_check_declined_ids", []))
    if decision["status"] == "proposed" and decision["category_id"]:
        ranked.append(str(decision["category_id"]))
    for reply, candidates in (
        (hybrid.get("answer_2", {}), hybrid.get("candidates", decision["candidates"])),
        (evidence.get("semantic_check", {}), evidence.get("semantic_check_candidates", [])),
    ):
        allowed = {c["category_id"] for c in candidates}
        if reply.get("status") == "selected" and reply["category_id"] in allowed:
            ranked.append(reply["category_id"])
        elif reply.get("status") == "needs_review":
            ranked.extend(key for key in reply.get("compared_candidate_ids", []) if key in allowed)
        elif reply.get("status") == "no_suitable_category":
            rejected.update(allowed)
    steps = evidence.get("hierarchical_steps", [])
    if steps:
        step = steps[-1]
        reply = step["answer_3"]
        selected = reply.get("category_id")
        if reply["action"] == "select_child" and selected in step["allowed_ids"]:
            ranked.insert(0, selected)
        if reply["action"] == "select_current" and any(
            selected in arrival["allowed_ids"] and selected == arrival["answer_3"]["category_id"]
            for arrival in steps[:-1]
        ):
            ranked.insert(0, selected)
    if evidence.get("semantic_check", {}).get("status") == "no_suitable_category":
        conflict = evidence.get("purpose_conflict", {}).get("rejected_category")
        if conflict:
            rejected.add(conflict["category_id"])
    return [key for key in dict.fromkeys(ranked) if key not in rejected]


@dataclass
class CategorySelection:
    """Итог выбора и журнал, который сохраняется вместе с SQL-решением."""

    category: dict | None = None
    selection_type: str = "none"
    strategy: str = "answer_2_v2"
    reason: str = "Подходящая категория не найдена"
    unresolved: bool = False
    technical_failure: bool = False
    candidates: list[dict] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    ksr: dict | None = None
    proposal: dict | None = None
    suggested_id: str | None = None


class CategoryClassifier:
    """Принимает одно окончательное решение по каталогу и КСР."""

    def __init__(
        self, store: CatalogStore, index: CategorySearch, inference: Understanding, ksr=None
    ):
        """Переиспользует существующие адаптеры SQL, поиска и модели."""
        self.store, self.index, self.inference, self.ksr = store, index, inference, ksr

    def select(self, fields: dict, answer: dict, emit: Event) -> CategorySelection:
        """Передаёт компактный контекст модели и проверяет решение без смыслового повтора."""
        candidates, warnings = self.index.candidates({**answer, "source_name": fields["name"]})
        candidates = [c for c in candidates if not approved_category_exclusion(fields["name"], c)]
        context = self.ksr.candidates(fields, answer) if self.ksr else {}
        roots = self.store.category_roots()
        result = CategorySelection(candidates=candidates, evidence={"warnings": warnings})
        emit(
            "classification.candidates",
            f"Подобрано категорий: {len(candidates)}",
            {
                "paths": [c["path_names"] for c in candidates],
                "warnings": warnings,
            },
        )
        values = {
            "answer_1_json": {
                **answer,
                "source_product_name": fields["name"],
                "source_characteristics": fields.get("technical_characteristics"),
                "source_unit": fields.get("unit"),
                "ksr_candidates": context,
                "existing_roots": roots,
            },
            "category_candidates_json": candidates,
        }
        try:
            result.provenance = self.inference.provenance(2, values, resolve=False)
            result.provenance = self.inference.answer(2, values)
        except (InvalidModelOutput, DependencyUnavailable) as error:
            result.unresolved = result.technical_failure = True
            result.reason = str(error)
            result.evidence["inference_issues"] = getattr(error, "attempts", [])
            return result
        reply = result.provenance["answer_json"]
        decision = reply["decision"]
        action = decision["action"]
        result.reason = reply["reason"]
        result.ksr = resolve_ksr(context, reply, fields, answer)
        result.evidence.update(
            action=action, ksr=reply["ksr"], inference_issues=result.provenance.get("attempts", [])
        )
        if action == "needs_review":
            result.unresolved = decision["cause"] == "uncertain"
            result.suggested_id = decision["suggested_id"]
            return result
        category_id = decision.get("category_id") or decision.get("fallback_id")
        result.category = next((c for c in candidates if c["category_id"] == category_id), None)
        if result.category:
            result.selection_type = "broader"
        if action in {"create_root", "create_subcategory"}:
            result.proposal = {
                "path": decision["path"],
                "parent_id": decision.get("parent_id"),
                "reason": result.reason,
            }
        return result
