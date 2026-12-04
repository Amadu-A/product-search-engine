# app/application/source_publication.py
"""Публикует принятый снимок поставщика порциями с сохранением прогресса."""

from collections import Counter
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from app.application.source_groups import BATCH, category_names
from app.domain.catalog import approved_category_exclusion, normalized_key
from app.domain.product_identity import (
    canonical_brand,
    claim_value,
    decide_identity,
    identity_conflicts,
    identity_key,
    identity_profile,
    identity_retrieval_keys,
    searchable_mpn,
)
from app.domain.source_publication import (
    group_signature,
    next_source_run,
    price_values,
    record_changes,
    reused_code,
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
        if not counters.get("group_plan"):
            started = perf_counter()
            plan = self.groups.prepare(snapshot, ai=mode == "analyze", checkpoint=checkpoint)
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
                _, tree = self.store.index_snapshot()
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
        profiles = {
            row["ens_number"]: identity_profile(row["fields"])
            for row in records
            if row["ens_number"] not in existing
        }
        lookups = {ens: identity_retrieval_keys(profile) for ens, profile in profiles.items()}
        codes = {
            ens: {
                normalized_key(value)
                for value in [*profile["codes"], claim_value(profile, "mpn")]
                if value
            }
            for ens, profile in profiles.items()
        }
        by_key, by_code = self.repository.identity_candidates(
            unit,
            sorted({key for values in lookups.values() for key in values}),
            {code for values in codes.values() for code in values},
        )
        terms = {claim_value(profile, "brand") for profile in profiles.values()}
        for bucket in (*by_key.values(), *by_code.values()):
            terms.update(claim_value(profile, "brand") for _, profile in bucket.values())
        aliases = unit.approved_brand_aliases(terms)
        all_ids = {pid for bucket in (*by_key.values(), *by_code.values()) for pid in bucket} | {
            row["product_id"] for row in existing.values() if row["product_id"]
        }
        cards = self.repository.products(unit, all_ids)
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
        for row in records:
            ens = row["ens_number"]
            before, offer = previous.get(ens), existing.get(ens)
            stats["processed"] += 1
            self.compare(stats, row, before)
            if offer:
                self.update_offer(
                    row,
                    offer,
                    cards.get(offer["product_id"]),
                    snapshot,
                    source,
                    mappings,
                    available,
                    changes,
                    stats,
                )
                continue
            jde = row["fields"].get("jde_number")
            if jde in replaced_codes and any(
                reused_code(old, row["fields"]) for old in replaced_codes[jde]
            ):
                self.issue(
                    changes,
                    stats,
                    row,
                    "conflict",
                    "JDE связан с другим исполнением",
                    jde=jde,
                )
                continue
            candidates = self.candidates(lookups[ens], codes[ens], by_key, by_code, cards)
            profile = profiles[ens]
            decision = decide_identity(
                canonical_brand(profile, aliases),
                [(pid, canonical_brand(facts, aliases)) for pid, (_, facts) in candidates.items()],
                overflow=len(candidates) > 24,
            )
            product = cards.get(decision["product_id"])
            if not product:
                if not source_title(row["fields"]):
                    self.issue(changes, stats, row, "review", "Недостаточно сведений об изделии")
                    continue
                product = self.make_product(row, profile, decision, changes)
                cards[product["id"]] = product
                if not product["attributes"].get("identity_deferred"):
                    for key in lookups[ens]:
                        by_key[key][product["id"]] = product, profile
                stats["new_products"] += 1
            else:
                stats["matched_products"] += 1
            pending = decision["decision"] == "uncertain"
            self.assign(row, product, mappings, available, changes, stats, pending=pending)
            if pending:
                stats["identity_reviews"] += 1
                self.issue(
                    changes,
                    stats,
                    row,
                    "review",
                    "Совпадение требует проверки",
                    candidates=decision["candidates"][:24],
                )
            self.offer_values(row, product, None, snapshot, source, changes)
            stats["new_offers"] += 1
            stats["price_events"] += 1
            self.price_event(row, changes["offers"][-1]["id"], snapshot, changes)
        self.resolve_directories(unit, changes["products"])
        self.repository.write(unit, changes)
        return stats

    @staticmethod
    def resolve_directories(unit, products: list[dict]) -> None:
        """Во всех пакетах блокирует справочники в одном порядке независимо от ЕНС."""
        for role, directory in (("brand", "brands"), ("manufacturer", "manufacturers")):
            names = [claim_value(row["attributes"]["identity_profile"], role) for row in products]
            ordered = sorted(set(filter(None, names)), key=lambda value: (value.lower(), value))
            entries = {name: unit.directory_candidate(directory, name) for name in ordered}
            for product, name in zip(products, names, strict=True):
                product[role + "_id"] = entries.get(name)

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
    def candidates(keys, codes, by_key, by_code, cards) -> dict:
        """Объединяет только ограниченные индексные выборки, прекращая переполнение."""
        found = {}
        for key, buckets in [
            *((key, by_key) for key in keys),
            *((code, by_code) for code in codes),
        ]:
            for pid, facts in buckets[key].items():
                if pid in cards and cards[pid]["status"] != "retired":
                    found[pid] = facts
                if len(found) > 24:
                    return found
        return found

    @staticmethod
    def make_product(row, profile, decision, changes) -> dict:
        """Создаёт собственный UUID и регистрирует только допустимые поисковые доказательства."""
        fields = row["fields"]
        product_id = uuid4()
        deferred = decision["decision"] == "uncertain"
        attributes = {"identity_profile": profile, "identity_deferred": deferred}
        if deferred:
            attributes["identity_candidates"] = decision["candidates"][:24]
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
        if not deferred:
            changes["product_identity_keys"].extend(
                {"identity_key": key, "product_id": product_id}
                for key in identity_retrieval_keys(profile)
            )
        mpn = claim_value(profile, "mpn")
        issuer = claim_value(profile, "brand") or claim_value(profile, "manufacturer")
        if mpn and issuer and identity_key(profile) and not deferred:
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

    def assign(self, row, product, mappings, available, changes, stats, *, pending=False) -> None:
        """Заполняет пустую категорию только действующим применимым соответствием."""
        if product["category_id"] or product["id"] in changes["categories"]:
            stats["positions_with_category"] += 1
            stats["published"] += not pending
            if not pending:
                changes["resolved"].append(row["ens_number"])
            return
        key, _, _ = group_signature(row)
        mapping = mappings.get(key)
        category = (
            available.get(mapping["category_id"])
            if mapping and mapping["status"] == "approved"
            else None
        )
        if category and not approved_category_exclusion(row["fields"]["name"], category):
            changes["categories"][product["id"]] = category["id"]
            stats["positions_with_category"] += 1
            stats["published"] += not pending
            if not pending:
                changes["resolved"].append(row["ens_number"])
        elif not pending:
            self.issue(
                changes,
                stats,
                row,
                "review",
                "Нет подтверждённого соответствия группы",
                group_key=key,
            )

    def update_offer(
        self, row, offer, product, snapshot, source, mappings, available, changes, stats
    ):
        """Сохраняет исходную связь и блокирует обновление конфликтующего исполнения."""
        fields, old = row["fields"], offer["previous_fields"]
        if offer["status"] == "retired" or not product or product["status"] == "retired" or not old:
            self.issue(changes, stats, row, "conflict", "Связь предложения с карточкой недоступна")
            return
        different = offer["supplier_normalized_id"] != row["normalized_id"]
        conflicts = reused_code(old, fields) if different else []
        if different and not conflicts:
            conflicts = identity_conflicts(unit_profile(product), identity_profile(fields))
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
        pending = product["status"] != "identified" and product["attributes"].get(
            "identity_deferred"
        )
        self.assign(row, product, mappings, available, changes, stats, pending=pending)
        if pending:
            stats["identity_reviews"] += 1
            self.issue(
                changes,
                stats,
                row,
                "review",
                "Совпадение требует проверки",
                candidates=product["attributes"].get("identity_candidates", []),
            )
        stats["restored"] += restored
        if different or restored:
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


def unit_profile(product: dict) -> dict:
    """Проверяет ранее подтверждённые факты и сохраняет совместимость с прежними карточками."""
    attributes = product["attributes"]
    return attributes.get("identity_profile") or identity_profile(
        {"name": product["canonical_name"]}, attributes.get("understanding")
    )
