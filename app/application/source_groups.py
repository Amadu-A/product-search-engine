# app/application/source_groups.py
"""Сопоставляет однородные группы прайса с основным деревом."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.domain.catalog import (
    CatalogError,
    approved_category_exclusion,
    json_value,
    normalize_text,
    normalized_key,
)
from app.domain.product_identity import literal, source_features
from app.domain.source_publication import group_terms, group_words, source_group_key

GROUP_RULES = "5"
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
    """Сопоставляет группы поставщиков по сохранённым SQL-правилам и пути."""

    def __init__(self, store, repository, settings):
        """Использует общий SQL-снимок дерева и существующую таблицу сопоставлений."""
        self.store = store
        self.repository = repository
        self.settings = settings

    def collect(self, snapshot, checkpoint) -> dict[str, Group]:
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
                path = row["category_path"]
                key = source_group_key(path)
                group = groups.setdefault(
                    key, Group(path[-1] if path else "Прочие товары", path, bool(path))
                )
                group.add(row["fields"], bool(path), [], None)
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
        return min(scores, key=lambda cid: (-scores[cid][0], -scores[cid][1], str(cid)))

    def prepare(self, snapshot: dict, *, checkpoint) -> dict:
        """Переиспользует принятые соответствия и завершает разбор каждой исходной группы."""
        groups = self.collect(snapshot, checkpoint)
        summaries = Counter(groups=len(groups), source_paths=len(groups), vlm_requests=0)
        categories, created_categories = set(), set()
        ordered = sorted(groups.items(), key=lambda item: (-item[1].count, item[0]))
        for offset in range(0, len(ordered), BATCH):
            checkpoint()
            with self.store.transaction() as unit:
                unit.lock_taxonomy_change()
                _, tree = self.store.index_snapshot()
                names, available = category_names(tree)
                siblings = {
                    (row["parent_id"], normalized_key(row["name"])): row
                    for row in tree
                    if row["is_active"]
                    and row["ancestors_active"]
                    and row["review_status"] != "deprecated"
                }
                next_order = defaultdict(int)
                for row in tree:
                    parent = row["parent_id"]
                    next_order[parent] = max(next_order[parent], row["sort_order"] + 1)
                previous = self.repository.mappings(unit, snapshot["source_id"])
                manual = defaultdict(set)
                for saved in previous.values():
                    if (
                        saved["approved_by"] not in {None, "source_rules"}
                        and saved["status"] == "approved"
                        and saved["category_id"] in available
                        and "source_path" in saved["evidence"]
                    ):
                        manual[source_group_key(saved["evidence"]["source_path"])].add(
                            saved["category_id"]
                        )
                source = unit.get("sources", snapshot["source_id"])
                rows = []
                for key, group in ordered[offset : offset + BATCH]:
                    old = previous.get(key)
                    if old and old["status"] == "approved" and old["category_id"] in available:
                        category_id = old["category_id"]
                    else:
                        category_id, rule = self.find_category(group, names, available, manual[key])
                        created = []
                        if category_id is None:
                            category_id, created = self.create_path(
                                unit, source, group, siblings, next_order
                            )
                            rule = "source_path"
                        created_categories.update(created)
                        rows.append(
                            {
                                "id": uuid4(),
                                "source_id": source["id"],
                                "external_category_key": key,
                                "category_id": category_id,
                                "status": "approved",
                                "approved_by": "source_rules",
                                "evidence": json_value(
                                    {
                                        "rule_version": GROUP_RULES,
                                        "rule": rule,
                                        "source_path": group.path,
                                        "goods_type": group.title,
                                        "positions": group.count,
                                        "examples": group.examples,
                                        "coherent": group.coherent,
                                        "brands": group.brands.most_common(8),
                                        "candidate_ids": [category_id],
                                        "created_categories": created,
                                    }
                                ),
                                "updated_at": datetime.now(UTC),
                            }
                        )
                    categories.add(category_id)
                    summaries["mapped_positions"] += group.count
                    summaries["mapped_groups"] += 1
                self.repository.save_mappings(unit, rows)
        summaries["mapped_categories"] = len(categories)
        summaries["new_categories"] = len(created_categories)
        summaries["reused_categories"] = len(categories - created_categories)
        return dict(summaries)

    def find_category(self, group, names, available, manual) -> tuple[object, str]:
        """Ранжирует точный путь, синонимы и предметные названия с учётом ветки."""
        if len(manual) == 1:
            return next(iter(manual)), "operator_mapping"
        if not group.path:
            return None, "source_path"
        terms = group_terms(group_words(group.title))
        path_terms = set(group_terms(group_words(" ".join(group.path[:-1])))) - GENERIC_SCOPE
        matches = Counter(
            filter(
                None,
                (
                    self.match_row({"category_path": group.path, "fields": {"name": name}}, names)
                    for name in group.examples
                ),
            )
        )
        exact = names.get(terms, {}) if group.path else {}
        key = normalized_key(group.title)
        candidates = []
        for cid in set(exact) | set(matches):
            row = available[cid]
            if any(approved_category_exclusion(name, row) for name in group.examples):
                continue
            scope = len(
                path_terms & set(group_terms(group_words(" ".join(row["path_names"][:-1]))))
            )
            same_name = key in {normalized_key(name) for name in (row["name"], *row["aliases"])}
            if not scope and len(terms) <= 1 and not same_name and cid not in matches:
                continue
            candidates.append((-int(same_name), -scope, -matches[cid], str(cid), cid))
        return (min(candidates)[-1], "ranked_category") if candidates else (None, "source_path")

    @staticmethod
    def create_path(unit, source, group, siblings, next_order) -> tuple[UUID, list[UUID]]:
        """Дополняет иерархию под общей блокировкой дерева, сохраняя её глубину."""
        fallback = ["Каталоги поставщиков", source["name"], "Прочие товары"]
        path = [normalize_text(part) for part in group.path]
        path = list(filter(None, path)) or fallback
        if len(path) > 4:
            path = [*path[:3], " · ".join(path[3:])]
        created = []
        parent = None
        for level, name in enumerate(path, 1):
            key = parent, normalized_key(name)
            row = siblings.get(key)
            if row and level == len(path) and not row["is_assignable"]:
                if len(path) == 4:
                    raise CatalogError("Конечный узел исходной группы закрыт для назначения")
                path.append("Прочие товары")
            if not row:
                uuid = uuid4()
                row = unit.add(
                    "categories",
                    id=uuid,
                    name=name,
                    parent_id=parent,
                    slug="supplier-" + uuid.hex,
                    sort_order=next_order[parent],
                    source="custom",
                    is_assignable=True,
                    review_status="provisional",
                )
                unit.add(
                    "category_origins",
                    category_id=uuid,
                    origin="supplier",
                    reason="Исходная группа поставщика",
                    product_type=group.title,
                )
                siblings[key] = row
                next_order[parent] += 1
                created.append(uuid)
            parent = row["id"]
        return parent, created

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
