# app/application/source_groups.py
"""Сопоставляет однородные группы прайса с основным деревом."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.application.category_selection import CategoryClassifier
from app.domain.catalog import (
    CatalogError,
    DependencyUnavailable,
    approved_category_exclusion,
    json_value,
)
from app.domain.product_identity import literal, source_features
from app.domain.source_publication import group_signature, group_terms, group_words

GROUP_RULES = "4"
BATCH = 500
ADJECTIVE_ENDING = re.compile(r"(ный|ной|ная|ное|ные|овый|овая|овое|овые|ческий|ческие|ческая)$")
TITLE_QUALIFIER = re.compile(r"\b(?:для|с|со|без|под|по|на)\b", re.I)
GENERIC_HEADS = frozenset(
    group_terms(
        group_words(
            "комплект комплекты комплектующие набор наборы товары изделия аксессуары прочее"
        )
    )
)
GENERIC_SCOPE = frozenset(
    group_terms(
        group_words(
            "система системы оборудование материалы устройство устройства инженерный инженерные "
            "товар товары продукция технический технические принадлежности комплектующие"
        )
    )
)


@dataclass
class Group:
    """Сводка по всем первичным строкам группы и компактные примеры."""

    title: str
    path: list[str]
    coherent: bool
    count: int = 0
    examples: list[str] = field(default_factory=list)
    variant_keys: set[tuple] = field(default_factory=set)
    brands: Counter = field(default_factory=Counter)
    excluded: set = field(default_factory=set)
    matches: Counter = field(default_factory=Counter)

    def add(self, fields: dict, coherent: bool, candidates: list[dict], match) -> None:
        """Подтверждает применимость правила и исключения на каждой строке группы."""
        self.count += 1
        self.coherent = self.coherent and coherent
        if match:
            self.matches[match] += 1
        if fields.get("brand"):
            self.brands[fields["brand"]] += 1
        name = fields["name"]
        phrase = group_terms(group_words(name, fields.get("brand"))[:6])
        if len(self.examples) < 4 and phrase not in self.variant_keys:
            self.variant_keys.add(phrase)
            self.examples.append(name[:180])
        for category in candidates:
            if approved_category_exclusion(name, category):
                self.excluded.add(category["id"])


def category_terms(name: str) -> set[tuple[str, ...]]:
    """Индексирует полное имя и виды, перечисленные в названии категории."""
    full = group_terms(group_words(name))
    terms = {full} if full else set()
    if TITLE_QUALIFIER.search(name):
        return terms
    for part in re.split(r"\s+и\s+|,\s*", name, flags=re.I):
        fragment = group_terms(group_words(part))
        if fragment and set(fragment) - GENERIC_HEADS:
            terms.add(fragment)
    return terms


def category_names(categories: list[dict]) -> tuple[dict, dict]:
    """Индексирует имена и утверждённые алиасы всего доступного дерева."""
    names, available = defaultdict(dict), {}
    for row in categories:
        if (
            not row["is_active"]
            or not row["is_assignable"]
            or not row["ancestors_active"]
            or row["review_status"] not in {"approved", "provisional"}
        ):
            continue
        category = {
            **row,
            "exclusions": row["semantic_exclusions"]
            if row["review_status"] == "approved"
            else None,
        }
        available[row["id"]] = category
        for name in (row["name"], *row["aliases"]):
            for terms in category_terms(name):
                names[terms][row["id"]] = category
    return names, available


class SourceGroups:
    """Готовит план групп, переиспользуя индекс и единственный штатный answer_2."""

    def __init__(self, store, repository, index, inference, settings):
        """Использует общий SQL-снимок дерева, правила и существующий классификатор."""
        self.store = store
        self.repository = repository
        self.classifier = CategoryClassifier(index, inference)
        self.settings = settings

    def collect(self, snapshot, names, checkpoint) -> dict[str, Group]:
        """Группирует один полный снимок, читая исходные строки порциями."""
        groups = {}
        after = ""
        while True:
            checkpoint()
            with self.store.readonly() as unit:
                page = self.repository.records(unit, snapshot["id"], after=after, limit=BATCH)
            if not page:
                return groups
            for row in page:
                key, title, coherent = group_signature(row)
                group = groups.setdefault(key, Group(title, row["category_path"], coherent))
                terms = group_terms(group_words(title))
                matched = self.match_row(row, names)
                group.add(row["fields"], coherent, list(names.get(terms, {}).values()), matched)
            after = page[-1]["ens_number"]

    @staticmethod
    def match_row(row: dict, names: dict):
        """Сверяет назначение изделия с названием, соседними словами и путём поставщика."""
        fields = row["fields"]
        words = group_words(fields["name"], fields.get("brand"))
        if not words:
            return None
        subject = words[: words.index("для")] if "для" in words else words
        head = set(group_terms(subject[:2]))
        paths = [group_words(part, fields.get("brand")) for part in row["category_path"]]
        branch = {term for group in paths[:2] for term in group}
        branch = set(group_terms(list(branch))) - GENERIC_SCOPE
        actual_descriptors = set(
            group_terms([word for word in subject[:6] if ADJECTIVE_ENDING.search(word)])
        )
        ranked = {}
        for depth, heading in enumerate(paths):
            phrase = group_terms(heading)
            nouns = set(
                group_terms([word for word in heading if not ADJECTIVE_ENDING.search(word)])
            )
            descriptors = set(phrase) - nouns
            if nouns & head and not (
                descriptors and actual_descriptors and descriptors.isdisjoint(actual_descriptors)
            ):
                for cid, category in names.get(phrase, {}).items():
                    ranked[cid] = 55 + depth + 5 * len(phrase), len(phrase), category
        # Используем только начало предметного имени. Дополнения «для насоса»
        # сами по себе не превращают деталь или крепёж в насос.
        for end in range(1, min(len(words), 6) + 1):
            phrase = group_terms(words[:end])
            for cid, category in names.get(phrase, {}).items():
                score = 59 + 5 * len(phrase)
                if cid not in ranked or score > ranked[cid][0]:
                    ranked[cid] = score, len(phrase), category
        scores = {}
        for cid, (base, words_count, category) in ranked.items():
            if approved_category_exclusion(fields["name"], category):
                continue
            ancestors = set(group_terms(group_words(" ".join(category["path_names"][:-1]))))
            scope = len(branch & ancestors)
            # Одно общее слово не подтверждает назначение ветки, если источник
            # относит изделие к другой предметной области.
            if words_count > 1 or scope:
                scores[cid] = (base, scope)
        if not scores:
            return None
        best = max(scores.values())
        candidates = [id_ for id_, score in scores.items() if score == best]
        return candidates[0] if len(candidates) == 1 else None

    def prepare(self, snapshot: dict, *, ai: bool, checkpoint) -> dict:
        """Сохраняет правила и диагностируемые предложения отдельным этапом."""
        revision, category_rows = self.store.index_snapshot()
        names, available = category_names(category_rows)
        groups = self.collect(snapshot, names, checkpoint)
        with self.store.readonly() as unit:
            previous = self.repository.mappings(unit, snapshot["source_id"])
        summaries = Counter(
            groups=len(groups), source_paths=len({tuple(g.path) for g in groups.values()})
        )
        saved, ai_cache = [], {}
        categories, created_categories = set(), set()
        for key, group in sorted(groups.items(), key=lambda item: (-item[1].count, item[0])):
            old = previous.get(key)
            if old and old["approved_by"] not in {None, "source_rules"}:
                if old["status"] == "approved" and old["category_id"] in available:
                    summaries["mapped_positions"] += group.count
                    summaries["mapped_groups"] += 1
                    categories.add(str(old["category_id"]))
                    created_categories.update(old["evidence"].get("created_categories", ()))
                    continue
                if old["status"] == "rejected":
                    summaries["ambiguous_groups"] += 1
                    continue
            updates = self.decide(group, old, revision, names, ai_cache, summaries, ai, checkpoint)
            if updates["status"] == "approved":
                summaries["mapped_positions"] += group.count
                summaries["mapped_groups"] += 1
                categories.add(str(updates["category_id"]))
            else:
                summaries["ambiguous_groups"] += 1
            summaries["proposed_categories"] += bool(updates["evidence"].get("proposal"))
            if old and all(old[k] == updates[k] for k in updates):
                continue
            saved.append(
                {
                    "id": uuid4(),
                    "source_id": snapshot["source_id"],
                    "external_category_key": key,
                    **updates,
                    "updated_at": datetime.now(UTC),
                }
            )
            if len(saved) == BATCH:
                self.persist(saved, checkpoint)
                saved = []
        self.persist(saved, checkpoint)
        summaries["mapped_categories"] = len(categories)
        summaries["new_categories"] = len(created_categories)
        summaries["reused_categories"] = len(categories - created_categories)
        return dict(summaries)

    def persist(self, rows: list[dict], checkpoint) -> None:
        """Записывает порцию плана между проверками остановки."""
        if rows:
            checkpoint()
            with self.store.transaction() as unit:
                self.repository.save_mappings(unit, rows)

    def decide(self, group, old, revision, names, cache, counts, ai, checkpoint) -> dict:
        """Утверждает точное соответствие или сохраняет проверяемую гипотезу."""
        terms = group_terms(group_words(group.title))
        existing = names.get(terms, {})
        candidates = [row for cid, row in existing.items() if cid not in group.excluded]
        details = {
            "rule_version": GROUP_RULES,
            "taxonomy_revision": revision,
            "source_path": group.path,
            "goods_type": group.title,
            "coherent": group.coherent,
            "positions": group.count,
            "examples": group.examples,
            "brands": group.brands.most_common(8),
            "candidate_ids": [str(row["id"]) for row in candidates],
        }
        previous = old["evidence"] if old else {}
        if len(group.matches) == 1:
            cid, positions = next(iter(group.matches.items()))
            if positions == group.count:
                details["candidate_ids"] = [str(cid)]
                details["rule"] = "product_subject_and_source_path"
                return self.decision(details, cid, approved=True)
        if len(terms) > 1 and len(candidates) == 1 and group.coherent and len(existing) == 1:
            details["rule"] = "exact_group_name"
            return self.decision(details, candidates[0]["id"], approved=True)
        if (
            previous.get("rule_version") == GROUP_RULES
            and previous.get("taxonomy_revision") == revision
        ):
            for key in ("proposal", "inference", "suggested_id"):
                if previous.get(key):
                    details[key] = previous[key]
        # Функция в контексте направления отделяет, например, разные виды клапанов.
        context = terms, tuple(group_terms(group_words(part)) for part in group.path[:2])
        if (
            ai
            and group.coherent
            and group.title
            and "inference" not in details
            and (context in cache or counts["search_calls"] < self.settings.source_group_vlm_limit)
        ):
            checkpoint()
            if context not in cache:
                cache[context] = self.analyze(group, counts)
            details.update(cache[context])
        return self.decision(details)

    @staticmethod
    def decision(evidence: dict, category=None, *, approved=False) -> dict:
        """Использует общий контракт подтверждённых и спорных соответствий."""
        return {
            "category_id": category,
            "status": "approved" if approved else "ambiguous",
            "approved_by": "source_rules" if approved else None,
            "evidence": json_value(evidence),
        }

    def analyze(self, group: Group, counts: Counter) -> dict:
        """Использует уже утверждённый prompt, а вывод сохраняет для проверки человеком."""
        fields = {"name": group.title, "technical_characteristics": "\n".join(group.examples)}
        facts = {
            "product_type": group.title,
            "generic_type": group.title,
            "purpose": " → ".join(group.path[:2]),
            "source_group_samples": group.examples,
        }
        counts["search_calls"] += 1
        try:
            result = self.classifier.select(fields, facts, ignore_group_event)
        except DependencyUnavailable as error:
            return {"inference": {"technical_failure": True, "reason": str(error)}}
        counts["vlm_requests"] += 1
        choice = result.category["category_id"] if result.category else result.suggested_id
        return {
            "inference": {
                "reason": result.reason,
                "technical_failure": result.technical_failure,
                "candidates": [row["category_id"] for row in result.candidates],
                "model_revision": result.provenance.get("model_revision"),
            },
            "suggested_id": choice,
            "proposal": result.proposal,
        }

    def approve(self, unit, mapping: dict, category_id, *, create=False) -> dict:
        """Проверяет доступность выбранной категории и безопасно применяет предложение."""
        evidence = mapping["evidence"]
        if create:
            if not self.settings.taxonomy_auto_branch_enabled:
                raise CatalogError("Создание ветвей отключено в настройках")
            unit.lock_taxonomy_change()
            proposal = evidence.get("proposal")
            if not proposal or not evidence.get("coherent"):
                raise CatalogError("Нет обоснованного предложения новой категории")
            for name in proposal["path"]:
                if any(literal(brand, name) for brand, _ in evidence["brands"]) or (
                    source_features(name, {}).keys() - {"family"}
                ):
                    raise CatalogError("Название категории содержит бренд или параметры исполнения")
            categories = unit.all("categories")
            latest_terms = group_terms(group_words(proposal["path"][-1]))
            aliases = unit.all("category_aliases", status="approved")
            duplicates = [
                row
                for row in categories
                if row["is_active"] and latest_terms in category_terms(row["name"])
            ]
            duplicate_aliases = [
                row for row in aliases if latest_terms in category_terms(row["alias"])
            ]
            if duplicates or duplicate_aliases:
                raise CatalogError("Найден глобальный аналог. Выберите существующую категорию.")
            fields = {"name": evidence["goods_type"]}
            row, reason = unit.automatic_category_path(
                proposal,
                fields,
                {"product_type": evidence["goods_type"]},
                None,
                evidence.get("inference", {}).get("model_revision"),
                self.settings.taxonomy_auto_branch_daily_limit,
            )
            if not row:
                raise CatalogError(reason)
            category_id = row["id"]
            existing = {str(category["id"]) for category in categories}
            evidence = {
                **evidence,
                "created_categories": [cid for cid in row["path_ids"] if cid not in existing],
            }
        else:
            unit.freeze_taxonomy()
        category_id = UUID(str(category_id)) if category_id else None
        row = unit.assignable_path(category_id)
        if not row:
            raise CatalogError("Категория недоступна для назначения")
        unit.update(
            "category_source_mappings",
            mapping["id"],
            category_id=category_id,
            status="approved",
            approved_by="operator",
            evidence=evidence,
        )
        return {"category_id": category_id, "path": row["path_names"]}


def ignore_group_event(_event, _message, _data) -> None:
    """Оставляет агрегированную диагностику группы вместо дублирования этапов в ленте."""
