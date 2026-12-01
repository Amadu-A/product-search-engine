# app/application/category_selection.py
"""Политика выбора категории и ограниченный обход дерева из PostgreSQL."""

from collections import defaultdict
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
    strategy: str = "hybrid"
    reason: str = "Подходящая категория не найдена"
    unresolved: bool = False
    technical_failure: bool = False
    candidates: list[dict] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    ksr: dict | None = None
    proposal: dict | None = None


class HierarchicalCategorySelector:
    """На каждом уровне передаёт полный набор допустимых непосредственных детей."""

    def __init__(self, inference: Understanding, max_depth: int):
        """Получает готовый клиент и настроенное ограничение глубины."""
        self.inference = inference
        self.max_depth = max_depth

    def select(
        self, rows: list[dict], fields: dict, answer: dict, emit: Event, anchor: dict | None = None
    ) -> CategorySelection:
        """Выбирает потомка или текущий узел; допускает один возврат к родителю."""
        output = CategorySelection(strategy="hierarchical", evidence={"hierarchical_steps": []})
        children = defaultdict(list)
        roots = {str(row["id"]) for row in rows if row["parent_id"] is None}
        available = {
            str(row["id"])
            for row in rows
            if row["is_active"] and row["review_status"] != "deprecated"
        }
        for row in rows:
            path = row["path_ids"]
            if (
                row["is_active"]
                and row["ancestors_active"]
                and row["review_status"] != "deprecated"
                and 0 < len(path) <= self.max_depth
                and len(set(path)) == len(path)
                and str(path[0]) in roots
                and set(map(str, path)) <= available
            ):
                children[str(row["parent_id"]) if row["parent_id"] else None].append(
                    candidate_view(row)
                )
        for siblings in children.values():
            siblings.sort(key=lambda row: (row["name"].casefold(), row["category_id"]))
        current = anchor
        stack = []
        excluded = set()
        backtracked = False
        while True:
            options = [
                child
                for child in children[current["category_id"] if current else None]
                if child["category_id"] not in excluded
                and not approved_category_exclusion(fields["name"], child)
            ]
            if not options and not (current and current["is_assignable"]):
                output.reason = "На уровне нет доступных категорий"
            else:
                try:
                    result = self.inference.answer(
                        3,
                        {
                            "normalized_record_json": {"name": fields["name"]},
                            "answer_1_json": answer,
                            "current_category_json": current,
                            "child_categories_json": options,
                        },
                    )
                except (InvalidModelOutput, DependencyUnavailable) as error:
                    output.unresolved = True
                    output.technical_failure = True
                    output.reason = str(error)
                    output.evidence["inference_issues"] = getattr(error, "attempts", [])
                    break
                reply = result["answer_json"]
                output.provenance = result
                path = current["path_names"] if current else []
                output.evidence["hierarchical_steps"].append(
                    {
                        "path": path,
                        "allowed_ids": [option["category_id"] for option in options],
                        "answer_3": reply,
                        "attempts": result.get("attempts", []),
                        "prompt_sha256": result["prompt_sha256"],
                        "model_revision": result["model_revision"],
                    }
                )
                output.reason = reply["reason"]
                if reply["action"] == "select_current":
                    if (
                        not current
                        or not current["is_assignable"]
                        or current["category_id"] != reply["category_id"]
                    ):
                        output.reason = "Текущая категория недоступна для назначения"
                        output.unresolved = True
                        return output
                    output.category = current
                    output.selection_type = "broader" if options else "exact"
                    output.candidates = [current]
                    emit("classification.level", "Подходит текущая категория", {"path": path})
                    return output
                if reply["action"] == "select_child":
                    selected = next(
                        (c for c in options if c["category_id"] == reply["category_id"]), None
                    )
                    if selected is None:
                        output.reason = "UUID модели вне допустимых потомков"
                        output.unresolved = True
                        return output
                    stack.append(current)
                    current = selected
                    emit("classification.level", "Выбрана ветка", {"path": current["path_names"]})
                    continue
            if not stack or backtracked:
                break
            excluded.add(current["category_id"])
            current = stack.pop()
            backtracked = True
            emit(
                "classification.backtrack",
                "Ветка не подошла, проверяю альтернативу",
                {"path": current["path_names"] if current else []},
            )
        return output


class CategoryClassifier:
    """Общий выбор для импорта, повторной классификации и сравнительного прогона."""

    def __init__(
        self,
        store: CatalogStore,
        index: CategorySearch,
        inference: Understanding,
        depth: int,
        ksr=None,
    ):
        """Получает готовые адаптеры SQL, гибридного поиска и VLM."""
        self.store, self.index, self.inference = store, index, inference
        self.ksr = ksr
        self.hierarchy = HierarchicalCategorySelector(inference, depth)

    def select(self, fields, answer, emit: Event, strategy="combined") -> CategorySelection:
        """Проверяет гибридный результат и применяет обход только при отсутствии назначения."""
        if strategy == "hierarchical":
            return self.run_hierarchy(fields, answer, emit)
        context = self.ksr.candidates(fields, answer) if self.ksr else {}
        roots = self.store.category_roots() if self.ksr else []
        hybrid = self.hybrid(answer, emit, ksr=context, fields=fields, roots=roots)
        self.check_exclusions(hybrid, fields)
        if strategy == "hybrid":
            return hybrid
        if hybrid.category is not None:
            return hybrid
        fallback = self.run_hierarchy(fields, answer, emit)
        fallback.evidence = {
            "hybrid": {"reason": hybrid.reason, "candidates": hybrid.candidates, **hybrid.evidence},
            **fallback.evidence,
        }
        fallback.ksr = hybrid.ksr
        if not fallback.category and hybrid.technical_failure:
            fallback.technical_failure = fallback.unresolved = True
            fallback.reason = hybrid.reason
        if (
            fallback.category
            and hybrid.proposal
            and hybrid.proposal["parent_id"] == fallback.category["category_id"]
        ):
            fallback.selection_type = "broader"
            fallback.proposal = hybrid.proposal
        elif not fallback.category and not fallback.technical_failure and not fallback.unresolved:
            fallback.proposal = hybrid.proposal
        return fallback

    def check_exclusions(self, result: CategorySelection, fields: dict) -> None:
        """Отклоняет выбранный UUID по утверждённому исключению из SQL."""
        if result.category and (
            phrase := approved_category_exclusion(fields["name"], result.category)
        ):
            self.reject_selection(result, f"Утверждённое исключение категории: {phrase}")

    def reject_selection(self, result: CategorySelection, reason: str) -> None:
        """Сохраняет отклонённый вариант для объяснения fallback."""
        result.evidence["purpose_conflict"] = {
            "rejected_category": result.category,
            "reason": reason,
        }
        result.category = None
        result.selection_type = "none"
        result.reason = reason
        result.unresolved = True

    def run_hierarchy(self, fields, answer, emit: Event) -> CategorySelection:
        """Снимает согласованный SQL-снимок перед сетевыми вызовами."""
        emit("classification.fallback", "Поиск по дереву PostgreSQL", {})
        _, rows = self.store.index_snapshot()
        result = self.hierarchy.select(rows, fields, answer, emit)
        self.check_exclusions(result, fields)
        return result

    def hybrid(self, answer, emit: Event, *, ksr=None, fields=None, roots=()) -> CategorySelection:
        """Требует решения VLM по свежему candidate-set, включая широкие категории."""
        candidates, warnings = self.index.candidates(answer)
        result = CategorySelection(candidates=candidates, evidence={"warnings": warnings})
        emit(
            "classification.candidates",
            f"Гибридный поиск: {len(candidates)} кандидатов",
            {"paths": [c["path_names"] for c in candidates], "warnings": warnings},
        )
        if not candidates and not ksr and not roots:
            result.reason = "Индекс недоступен или отстаёт" if warnings else result.reason
            result.unresolved = bool(warnings)
            return result
        try:
            result.provenance = self.inference.answer(
                2,
                {
                    "answer_1_json": {
                        **answer,
                        "ksr_candidates": ksr or {},
                        "source_product_name": (fields or {}).get("name"),
                        "existing_roots": roots,
                    },
                    "category_candidates_json": candidates,
                },
            )
        except (InvalidModelOutput, DependencyUnavailable) as error:
            result.unresolved = True
            result.technical_failure = True
            result.reason = str(error)
            result.evidence["inference_issues"] = getattr(error, "attempts", [])
            return result
        reply = result.provenance["answer_json"]
        result.ksr = resolve_ksr(ksr or {}, reply, fields or {}, answer)
        proposal = reply.get("category_proposal")
        allowed = {str(row["category_id"]) for row in (*candidates, *roots)}
        if (
            proposal
            and (
                proposal["parent_id"] in allowed
                or (proposal["parent_id"] is None and reply["status"] == "no_suitable_category")
            )
            and reply["status"] != "needs_review"
        ):
            result.proposal = proposal
        result.evidence.update(
            answer_2=reply, inference_issues=result.provenance.get("attempts", [])
        )
        result.reason = reply["reason"]
        result.unresolved = reply["status"] == "needs_review"
        if reply["status"] == "selected":
            result.category = next(
                (c for c in candidates if c["category_id"] == reply["category_id"]), None
            )
            if result.category is None:
                result.reason = "UUID модели вне candidate-set"
                result.unresolved = True
                return result
            result.selection_type = reply["selection_type"]
        return result
