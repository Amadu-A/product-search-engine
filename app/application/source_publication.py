# app/application/source_publication.py
"""Публикует принятый снимок поставщика порциями с сохранением прогресса."""

from collections import Counter
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from app.application.source_groups import BATCH, category_names
from app.domain.catalog import ConflictError, json_value, normalized_key
from app.domain.product_identity import (
    claim_value,
    identity_key,
    identity_profile,
    identity_retrieval_keys,
    searchable_mpn,
)
from app.domain.source_publication import (
    SUPPLIER_POLICY,
    next_source_run,
    price_values,
    record_changes,
    reused_code,
    source_group_key,
    source_title,
)


class SourcePublication:
    """Обновляет основной каталог, предложения и цены через единое задание."""

    def __init__(self, store, repository, groups):
        """Получает SQL-адаптер публикации и общий подбор категорий."""
        self.store, self.repository, self.groups = store, repository, groups

    def run(self, snapshot, source, counters, checkpoint, advance, finish) -> None:
        """Курсор, данные страницы и агрегированные показатели фиксируются одним коммитом."""
        mode = counters["mode"]
        if counters.get("publication_policy") != SUPPLIER_POLICY:
            for key in ("group_plan", "publication", "publication_cursor", "publication_phase"):
                counters.pop(key, None)
            counters["publication_policy"] = SUPPLIER_POLICY
        if not counters.get("group_plan"):
            started = perf_counter()
            plan = self.groups.prepare(snapshot, checkpoint=checkpoint)
            counters.update(group_plan=plan, groups_seconds=round(perf_counter() - started, 3))
            with self.store.transaction() as unit:
                advance(unit, counters, 0, "Подготовлены соответствия групп поставщика")
        if mode == "analyze":
            with self.store.transaction() as unit:
                finish(unit, {"result": "groups_analyzed"})
            return
        with self.store.readonly() as unit:
            baseline = counters.get("baseline_id") or source["published_snapshot_id"]
            mappings = self.repository.mappings(unit, source["id"])
        counters["baseline_id"] = str(baseline) if baseline else None
        stats = Counter(counters.get("publication", {}))
        cursor = counters.get("publication_cursor", "")
        taxonomy_revision, available = None, {}
        while counters.get("publication_phase") != "missing":
            checkpoint()
            with self.store.transaction() as unit:
                records = self.repository.records(unit, snapshot["id"], after=cursor, limit=BATCH)
                if not records:
                    counters.update(publication_phase="missing", publication_cursor="")
                    advance(
                        unit, counters, stats["processed"], "Проверяется доступность предложений"
                    )
                    break
                unit.freeze_taxonomy()
                revision, tree = self.store.index_snapshot()
                if taxonomy_revision != revision:
                    taxonomy_revision = revision
                    _, available = category_names(tree)
                delta = self.apply_page(
                    unit, snapshot, source, baseline, records, mappings, available
                )
                stats.update(delta)
                cursor = records[-1]["ens_number"]
                counters.update(
                    publication=dict(stats), publication_cursor=cursor, publication_phase="offers"
                )
                advance(unit, counters, stats["processed"], None)
        self.finalize(snapshot, source, stats, counters, checkpoint, advance, finish)

    def finalize(self, snapshot, source, stats, counters, checkpoint, advance, finish) -> None:
        """Отмечает исчезнувшие ЕНС только после обработки принятого полного снимка."""
        cursor = counters.get("publication_cursor", "")
        moment = snapshot["downloaded_at"]
        while True:
            checkpoint()
            with self.store.transaction() as unit:
                rows = self.repository.missing(unit, source["id"], snapshot["id"], after=cursor)
                if rows:
                    self.repository.mark_missing(unit, rows, moment)
                    stats["disappeared"] += len(rows)
                    cursor = rows[-1]["source_offer_key"]
                    counters.update(publication=dict(stats), publication_cursor=cursor)
                    advance(unit, counters, stats["processed"], None)
                    continue
                state = self.repository.publication_summary(unit, snapshot["id"], source["id"])
                for field, total in state.items():
                    stats[field] = total
                stats["unchanged_prices"] = max(0, stats["published"] - stats["price_events"])
                stats["policy_version"] = SUPPLIER_POLICY if not stats["unallocated"] else 0
                stats["on_request"] = snapshot["statistics"].get("on_request", 0)
                now = datetime.now(UTC)
                config = {**source, "published_snapshot_id": snapshot["id"]}
                unit.update(
                    "sources",
                    source["id"],
                    published_snapshot_id=snapshot["id"],
                    published_at=now,
                    publication_summary=dict(stats),
                    schedule_next_at=source["schedule_next_at"] or next_source_run(config, now),
                )
                finish(
                    unit,
                    {
                        "result": "published",
                        "publication": dict(stats),
                        "publication_phase": "done",
                    },
                )
                return

    def apply_page(self, unit, snapshot, source, baseline, records, mappings, available) -> Counter:
        """Ограничивает размер выборок, обновлений, доказательств и блокировок."""
        keys = [row["ens_number"] for row in records]
        previous = {
            row["ens_number"]: row
            for row in self.repository.records(unit, baseline, keys=keys, limit=len(keys))
        }
        existing = self.repository.offers(unit, source["id"], keys)
        replaced_codes = self.repository.replaced_jde(
            unit,
            source["id"],
            snapshot["id"],
            {
                row["fields"]["jde_number"]
                for row in records
                if row["ens_number"] not in existing and row["fields"].get("jde_number")
            },
        )
        repair = source["publication_summary"].get("policy_version") != SUPPLIER_POLICY
        needs_lookup = {
            row["article_key"]
            for row in records
            if row["article_key"]
            and not existing.get(row["ens_number"], {}).get("supplier_separate")
            and not (
                (old_key := existing.get(row["ens_number"], {}).get("article_key"))
                and old_key != row["article_key"]
            )
            and (
                repair
                or row["ens_number"] not in existing
                or row["article_key"] != existing[row["ens_number"]]["article_key"]
            )
        }
        matching = self.repository.article_products(unit, needs_lookup)
        identifiers = {pid for bucket in matching.values() for pid in bucket}
        identifiers.update(
            offer["product_id"] for offer in existing.values() if offer["product_id"]
        )
        cards = self.repository.products(unit, identifiers)
        linked = self.repository.linked_articles(unit, identifiers) if needs_lookup else {}
        changes = {
            "snapshot_id": snapshot["id"],
            "products": [],
            "product_identity_keys": [],
            "product_identifiers": [],
            "offers": [],
            "prices": [],
            "closed_offers": {},
            "categories": {},
            "issues": [],
            "resolved": [],
        }
        stats = Counter()
        redirects = {}
        chosen = {}
        for article, candidates in sorted(matching.items()):
            active = [
                cards[pid]
                for pid in candidates
                if pid in cards
                and pid not in redirects
                and cards[pid]["status"] != "retired"
                and not (linked[pid] - {article})
            ]
            if not active:
                continue
            if len(active) > 1:
                target = self.merge_article(unit, article, active, redirects, stats)
            else:
                target = active[0]
            chosen[article] = target
        for row in records:
            ens = row["ens_number"]
            before, offer = previous.get(ens), existing.get(ens)
            stats["processed"] += 1
            self.compare(stats, row, before)
            article = row["article_key"]
            target = chosen.get(article)
            if offer:
                pid = offer["product_id"]
                while pid in redirects:
                    pid = redirects[pid]
                product = cards.get(pid)
                if (
                    not offer["supplier_separate"]
                    and offer["article_key"] in {None, article}
                    and article in needs_lookup
                ):
                    if target:
                        product = target
                    elif product and linked[pid] - {article}:
                        product = self.make_product(row, identity_profile(row["fields"]), changes)
                        chosen[article] = product
                        stats["new_products"] += 1
                    stats["matched_products"] += bool(
                        target and target["id"] != offer["product_id"]
                    )
                self.update_offer(
                    row, offer, product, snapshot, source, mappings, available, changes, stats
                )
                continue
            jde = row["fields"].get("jde_number")
            if jde in replaced_codes and any(
                reused_code(old, row["fields"]) for old in replaced_codes[jde]
            ):
                self.issue(
                    changes, stats, row, "conflict", "JDE связан с другим исполнением", jde=jde
                )
                continue
            if not source_title(row["fields"]):
                self.issue(changes, stats, row, "error", "Нет названия товарной позиции")
                continue
            if target:
                product = target
                stats["matched_products"] += 1
                stats["article_differences"] += normalized_key(
                    product["canonical_name"]
                ) != normalized_key(row["fields"]["name"])
            else:
                product = self.make_product(row, identity_profile(row["fields"]), changes)
                if article:
                    chosen[article] = product
                stats["new_products"] += 1
            self.assign(row, product, mappings, available, changes, stats)
            self.offer_values(row, product, None, snapshot, source, changes)
            stats["new_offers"] += 1
            stats["price_events"] += 1
            self.price_event(row, changes["offers"][-1]["id"], snapshot, changes)
        self.resolve_directories(unit, changes["products"])
        self.repository.write(unit, changes)
        return stats

    @staticmethod
    def merge_article(unit, article, cards, redirects, stats) -> dict:
        """Консолидирует карточки по точному ключу, отдавая приоритет ручной категории."""
        cards = [card for card in cards if card["id"] not in redirects]
        if not cards:
            raise ConflictError("Связи артикулов изменились одновременно с публикацией")
        target, *duplicates = sorted(
            cards,
            key=lambda card: (
                not unit.has_manual_product_category(card) if card["category_id"] else True,
                card["status"] != "identified",
                card["category_id"] is None,
                card["created_at"],
                card["id"],
            ),
        )
        if duplicates:
            unit.merge_products(
                {
                    "survivor": str(target["id"]),
                    "duplicates": [str(card["id"]) for card in duplicates],
                    "key": "supplier-article:" + article,
                    "proofs": {
                        "policy": SUPPLIER_POLICY,
                        "article": article,
                        "differences": [
                            field
                            for field in (
                                "canonical_name",
                                "brand_id",
                                "manufacturer_id",
                                "category_id",
                            )
                            if any(card[field] != target[field] for card in duplicates)
                        ],
                    },
                }
            )
            redirects.update({card["id"]: target["id"] for card in duplicates})
            stats["merged_products"] += len(duplicates)
        return target

    @staticmethod
    def resolve_directories(unit, products: list[dict]) -> None:
        """Во всех пакетах блокирует справочники в одном порядке независимо от ЕНС."""
        for role, directory in (("brand", "brands"), ("manufacturer", "manufacturers")):
            names = [claim_value(row["attributes"]["identity_profile"], role) for row in products]
            ordered = sorted(set(filter(None, names)), key=lambda value: (value.lower(), value))
            entries = {name: unit.directory_candidate(directory, name) for name in ordered}
            for product, name in zip(products, names, strict=True):
                product[role + "_id"] = entries.get(name)

    def separate_offer(self, offer_id) -> dict:
        """Переносит выбранное предложение в собственную карточку, сохраняя интервалы цены."""
        with self.store.readonly() as unit:
            previous = unit.get("offers", offer_id)
        with (
            self.store.record_lock(f"source:{previous['source_id']}"),
            self.store.transaction() as unit,
        ):
            offer = unit.get("offers", offer_id, lock=True)
            if offer["supplier_separate"]:
                return json_value(offer)
            if (
                not offer["supplier_normalized_id"]
                or not offer["product_id"]
                or offer["status"] == "retired"
            ):
                raise ConflictError("Для разделения выберите действующее предложение поставщика")
            norm = unit.get("normalized_records", offer["supplier_normalized_id"])
            fields = norm["attributes"]["fields"]
            original = unit.get("products", offer["product_id"], lock=True)
            product = unit.add(
                "products",
                canonical_name=fields["name"],
                category_id=original["category_id"],
                unit_code=fields.get("unit"),
                attributes={
                    "identity_profile": identity_profile(fields),
                    "supplier_manual_split": {
                        "offer_id": str(offer_id),
                        "from": str(original["id"]),
                    },
                },
            )
            unit.update("offers", offer["id"], product_id=product["id"], supplier_separate=True)
            return json_value(unit.get("offers", offer_id))

    @staticmethod
    def compare(stats, row, before) -> None:
        """Считает реальную разницу ЕНС и независимо учитывает типы изменений."""
        if not before:
            stats["added"] += 1
            return
        price, goods, group = record_changes(before, row)
        stats["unchanged"] += not (price or goods or group)
        stats["changed_prices"] += price
        stats["changed_goods"] += goods
        stats["changed_groups"] += group
        stats["price_only"] += price and not (goods or group)

    @staticmethod
    def make_product(row, profile, changes) -> dict:
        """Создаёт собственный UUID и регистрирует только допустимые поисковые доказательства."""
        fields = row["fields"]
        product_id = uuid4()
        attributes = {"identity_profile": profile}
        product = {
            "id": product_id,
            "canonical_name": source_title(fields),
            "status": "provisional",
            "category_id": None,
            "attributes": attributes,
            "unit_code": fields.get("unit") or None,
            "mpn": claim_value(profile, "mpn"),
            "normalized_mpn": searchable_mpn(profile),
            "model": claim_value(profile, "model"),
        }
        changes["products"].append(product)
        changes["product_identity_keys"].extend(
            {"identity_key": key, "product_id": product_id}
            for key in identity_retrieval_keys(profile)
        )
        mpn = claim_value(profile, "mpn")
        issuer = claim_value(profile, "brand") or claim_value(profile, "manufacturer")
        if mpn and issuer and identity_key(profile):
            changes["product_identifiers"].append(
                {
                    "id": uuid4(),
                    "product_id": product_id,
                    "identifier_type": "MPN",
                    "issuer": normalized_key(issuer),
                    "raw_value": mpn,
                    "normalized_value": normalized_key(mpn),
                    "status": "confirmed",
                    "evidence": {"normalized_record_id": str(row["normalized_id"]), "field": "mpn"},
                }
            )
        return product

    def assign(self, row, product, mappings, available, changes, stats) -> None:
        """Назначает категорию источника карточке без действующей категории."""
        if not product["category_id"] and product["id"] not in changes["categories"]:
            key = source_group_key(row["category_path"])
            mapping = mappings.get(key)
            category = available.get(mapping["category_id"]) if mapping else None
            if not category:
                self.issue(
                    changes,
                    stats,
                    row,
                    "error",
                    "Сохранённое соответствие группы недоступно",
                    group_key=key,
                )
                return
            changes["categories"][product["id"]] = category["id"]
        stats["positions_with_category"] += 1
        stats["published"] += 1
        changes["resolved"].append(row["ens_number"])

    def update_offer(
        self, row, offer, product, snapshot, source, mappings, available, changes, stats
    ):
        """Сохраняет исходную связь и блокирует обновление конфликтующего исполнения."""
        fields, old = row["fields"], offer["previous_fields"]
        if offer["status"] == "retired" or not product or product["status"] == "retired" or not old:
            self.issue(changes, stats, row, "conflict", "Связь предложения с карточкой недоступна")
            return
        different = offer["supplier_normalized_id"] != row["normalized_id"]
        same_article = row["article_key"] and row["article_key"] == offer["article_key"]
        conflicts = reused_code(old, fields) if different and not same_article else []
        if not row["article_key"] or not offer["article_key"]:
            conflicts = [field for field in conflicts if field != "article"]
        if conflicts:
            self.issue(
                changes,
                stats,
                row,
                "conflict",
                "Код позиции может относиться к другому изделию",
                fields=conflicts,
                product_id=str(product["id"]),
            )
            return
        restored = offer["status"] == "unavailable"
        self.assign(row, product, mappings, available, changes, stats)
        stats["restored"] += restored
        if different or restored or product["id"] != offer["product_id"]:
            self.offer_values(row, product, offer, snapshot, source, changes)
            stats["updated_offers"] += 1
        if (
            restored
            or price_values(old) != price_values(fields)
            or old.get("price_flags") != fields.get("price_flags")
        ):
            self.price_event(row, offer["id"], snapshot, changes)
            stats["price_events"] += 1

    @staticmethod
    def offer_values(row, product, offer, snapshot, source, changes) -> None:
        """Хранит артикул источника и ссылку продавца отдельно от Product."""
        fields = row["fields"]
        moment = snapshot["downloaded_at"]
        changes["offers"].append(
            {
                "id": offer["id"] if offer else uuid4(),
                "product_id": product["id"],
                "source_id": source["id"],
                "seller_id": source["seller_id"],
                "source_offer_key": row["ens_number"],
                "origin_url": fields.get("info_url"),
                "sale_unit": fields.get("unit") or None,
                "status": "active",
                "last_seen_at": moment,
                "supplier_snapshot_id": snapshot["id"],
                "supplier_normalized_id": row["normalized_id"],
                "supplier_jde": fields.get("jde_number"),
                "supplier_article": fields.get("article"),
                "supplier_sku": fields.get("sku"),
                "updated_at": datetime.now(UTC),
            }
        )

    @staticmethod
    def price_event(row, offer_id, snapshot, changes) -> None:
        """Привязывает изменение к снимку и дословным данным, не создавая нулевой цены."""
        fields = row["fields"]
        values = price_values(fields)
        moment = snapshot["downloaded_at"]
        changes["closed_offers"][offer_id] = moment
        changes["prices"].append(
            {
                "id": uuid4(),
                "offer_id": offer_id,
                "raw_record_id": row["raw_record_id"],
                **values,
                "source_reported_date": snapshot["price_date"],
                "observed_at": moment,
                "quality_status": "unverified",
                "price_type": "other",
                "raw_price": "По запросу" if values["price_status"] == "on_request" else None,
                "supplier_snapshot_id": snapshot["id"],
                "issues": [],
            }
        )

    @staticmethod
    def issue(changes, stats, row, status, reason, **evidence) -> None:
        """Сохраняет объяснение остановки конкретной позиции."""
        stats[status] += 1
        changes["issues"].append(
            {
                "snapshot_id": changes["snapshot_id"],
                "ens_number": row["ens_number"],
                "status": status,
                "evidence": {"reason": reason, **evidence},
            }
        )
