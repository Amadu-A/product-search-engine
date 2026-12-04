# app/infrastructure/sources/publication.py
"""Пакетные выборки и запись принятого прайса в существующий каталог."""

from collections import defaultdict
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from app.domain.catalog import normalized_key
from app.domain.product_identity import (
    accumulate_profile,
    claim_value,
    identity_conflicts,
    identity_profile,
    text_key,
)
from app.infrastructure.catalog_store import IDENTITY_LIMIT


class PublicationStore:
    """Хранит SQL публикации отдельно от решений об идентичности и категориях."""

    def records(self, unit, snapshot, *, after="", limit=500, keys=None) -> list[dict]:
        """Читает первичные размещения через индекс снимка и ЕНС."""
        if not snapshot or keys == []:
            return []
        rows, norm = (unit.table(n) for n in ("source_catalog_rows", "normalized_records"))
        alternatives = rows.alias("alternative_placement")
        placement = (
            sa.select(alternatives.c.category_path)
            .where(
                alternatives.c.snapshot_id == rows.c.snapshot_id,
                alternatives.c.ens_number == rows.c.ens_number,
            )
            .order_by(alternatives.c.category_path)
            .limit(1)
            .correlate(rows)
            .scalar_subquery()
        )
        query = (
            sa.select(
                rows.c.ens_number,
                placement.label("category_path"),
                rows.c.normalized_id,
                norm.c.raw_record_id,
                norm.c.attributes["fields"].label("fields"),
            )
            .join(norm, norm.c.id == rows.c.normalized_id)
            .where(rows.c.snapshot_id == snapshot, rows.c.is_primary, rows.c.ens_number > after)
            .order_by(rows.c.ens_number)
            .limit(limit)
        )
        if keys is not None:
            query = query.where(rows.c.ens_number.in_(keys))
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def mappings(self, unit, source_id) -> dict:
        """Читает сохранённые решения для одного источника одним запросом."""
        return {
            row["external_category_key"]: row
            for row in unit.all("category_source_mappings", source_id=source_id)
        }

    def save_mappings(self, unit, rows: list[dict]) -> None:
        """Обновляет предложения, сохраняя ранее принятые оператором решения."""
        if not rows:
            return
        table = unit.table("category_source_mappings")
        statement = insert(table).values(rows)
        unit.connection.execute(
            statement.on_conflict_do_update(
                index_elements=[table.c.source_id, table.c.external_category_key],
                set_={
                    name: statement.excluded[name]
                    for name in ("status", "category_id", "evidence", "approved_by", "updated_at")
                },
                where=sa.or_(table.c.approved_by.is_(None), table.c.approved_by == "source_rules"),
            )
        )

    def offers(self, unit, source_id, keys) -> dict:
        """Читает предложения и факты последнего принятого размещения."""
        offers, norm = (unit.table(name) for name in ("offers", "normalized_records"))
        query = (
            sa.select(offers, norm.c.attributes["fields"].label("previous_fields"))
            .outerjoin(norm, norm.c.id == offers.c.supplier_normalized_id)
            .where(offers.c.source_id == source_id, offers.c.source_offer_key.in_(keys))
        )
        return {
            row["source_offer_key"]: dict(row) for row in unit.connection.execute(query).mappings()
        }

    def replaced_jde(self, unit, source_id, snapshot_id, codes) -> dict:
        """Читает прежние позиции дополнительного кода, отсутствующие в новом снимке."""
        if not codes:
            return {}
        query = sa.text("""SELECT scope.code, prior.fields FROM
            unnest(CAST(:codes AS text[])) AS scope(code) CROSS JOIN LATERAL (
                SELECT n.attributes->'fields' AS fields
                FROM offers o JOIN normalized_records n ON n.id=o.supplier_normalized_id
                WHERE o.source_id=:source_id AND o.supplier_jde=scope.code
                AND o.status <> 'retired' AND NOT EXISTS (
                    SELECT 1 FROM source_catalog_rows c WHERE c.snapshot_id=:snapshot_id
                    AND c.ens_number=o.source_offer_key AND c.is_primary)
                ORDER BY o.source_offer_key LIMIT :limit
            ) prior""")
        candidates = defaultdict(list)
        for key, fields in unit.connection.execute(
            query,
            {
                "codes": sorted(codes),
                "source_id": source_id,
                "snapshot_id": snapshot_id,
                "limit": IDENTITY_LIMIT + 1,
            },
        ):
            candidates[key].append(fields)
        return candidates

    def identity_candidates(
        self, unit, keys: list[str], identifiers: set[str]
    ) -> tuple[dict, dict]:
        """Блокирует те же ключи, что АИТИМ, затем читает ограниченные индексные выборки."""
        unit.lock_identity_keys(keys)
        products = unit.table("products")
        key_rows = (
            unit.connection.execute(
                sa.text("""SELECT scope.key, found.product_id
                FROM unnest(CAST(:keys AS text[])) AS scope(key)
                CROSS JOIN LATERAL (
                    SELECT k.product_id FROM product_identity_keys k
                    JOIN products p ON p.id=k.product_id AND p.status <> 'retired'
                    WHERE k.identity_key=scope.key ORDER BY k.product_id LIMIT :limit
                ) AS found"""),
                {"keys": keys, "limit": IDENTITY_LIMIT + 1},
            ).all()
            if keys
            else []
        )
        confirmed_rows = (
            unit.connection.execute(
                sa.text("""SELECT scope.code, found.*
                FROM unnest(CAST(:codes AS text[])) scope(code)
                CROSS JOIN LATERAL (
                    SELECT i.product_id, i.raw_value, i.issuer FROM product_identifiers i
                    JOIN products p ON p.id=i.product_id AND p.status='identified'
                    WHERE i.identifier_type='MPN' AND i.normalized_value=scope.code
                    AND i.status='confirmed' AND i.issuer IS NOT NULL
                    ORDER BY i.product_id LIMIT :limit
                ) found"""),
                {"codes": sorted(identifiers), "limit": IDENTITY_LIMIT + 1},
            ).all()
            if identifiers
            else []
        )
        ids = {row.product_id for row in [*key_rows, *confirmed_rows]}
        cards = {}
        for row in (
            unit.connection.execute(
                sa.select(products).where(products.c.id.in_(ids), products.c.status != "retired")
            ).mappings()
            if ids
            else ()
        ):
            product = dict(row)
            cards[product["id"]] = product, unit.product_profile(product)
        by_key, by_code = defaultdict(dict), defaultdict(dict)
        for key, pid in key_rows:
            if pid in cards:
                by_key[key][pid] = cards[pid]
        for code, pid, value, issuer in confirmed_rows:
            if pid not in cards:
                continue
            product, profile = cards[pid]
            role = (
                "manufacturer"
                if claim_value(profile, "manufacturer") and not (claim_value(profile, "brand"))
                else "brand"
            )
            proven_issuer = claim_value(profile, role)
            # issuer может быть нормализованным ключом, а название содержать пробелы.
            if proven_issuer and normalized_key(proven_issuer) != issuer:
                continue
            anchor = identity_profile(
                {"name": product["canonical_name"], role: proven_issuer or issuer, "mpn": value}
            )
            if not identity_conflicts(profile, anchor) and text_key(value):
                by_code[code][pid] = product, accumulate_profile(profile, anchor)
        return by_key, by_code

    def products(self, unit, ids) -> dict:
        """Защищает карточки от параллельного удаления и назначения категории."""
        products = unit.table("products")
        query = (
            sa.select(products)
            .where(products.c.id.in_(ids))
            .order_by(products.c.id)
            .with_for_update()
        )
        return (
            {row["id"]: dict(row) for row in unit.connection.execute(query).mappings()}
            if ids
            else {}
        )

    def write(self, unit, changes: dict) -> None:
        """Фиксирует одну порцию карточек, предложений, цен и исходных решений."""
        for name in ("products", "product_identity_keys", "product_identifiers"):
            rows = changes[name]
            if rows:
                unit.connection.execute(unit.table(name).insert(), rows)
        values = changes["categories"]
        if values:
            products = unit.table("products")
            assignments = sa.values(
                sa.column("id", products.c.id.type),
                sa.column("category_id", products.c.category_id.type),
                name="assignments",
            ).data(list(values.items()))
            unit.connection.execute(
                products.update()
                .where(products.c.id == assignments.c.id, products.c.category_id.is_(None))
                .values(category_id=assignments.c.category_id, updated_at=sa.func.now())
            )
        self.write_offers(unit, changes["offers"])
        self.write_prices(unit, changes["prices"], changes["closed_offers"])
        self.write_issues(unit, changes)

    def write_offers(self, unit, rows: list[dict]) -> None:
        """Сохраняет устойчивую связь позиции и отдельно её последнее размещение."""
        if not rows:
            return
        table = unit.table("offers")
        statement = insert(table).values(rows)
        immutable = {"id", "product_id", "source_id", "source_offer_key"}
        unit.connection.execute(
            statement.on_conflict_do_update(
                index_elements=[table.c.source_id, table.c.source_offer_key],
                set_={key: statement.excluded[key] for key in rows[0] if key not in immutable},
            )
        )

    def write_prices(self, unit, rows: list[dict], closed: dict) -> None:
        """Закрывает действующие интервалы и записывает только изменения цены."""
        history, observations = (
            unit.table(name) for name in ("price_history", "price_observations")
        )
        if closed:
            limits = sa.values(
                sa.column("offer_id", history.c.offer_id.type),
                sa.column("closed_at", history.c.valid_from.type),
                name="limits",
            ).data(list(closed.items()))
            unit.connection.execute(
                history.update()
                .where(history.c.offer_id == limits.c.offer_id, history.c.valid_to.is_(None))
                .values(
                    valid_to=sa.func.greatest(
                        limits.c.closed_at,
                        history.c.valid_from + sa.text("interval '1 microsecond'"),
                    )
                )
            )
        if not rows:
            return
        unit.connection.execute(observations.insert(), rows)
        intervals = [
            {
                "id": uuid4(),
                "offer_id": row["offer_id"],
                "price_observation_id": row["id"],
                **{
                    key: row[key]
                    for key in ("amount", "currency", "sale_unit", "price_type", "vat_status")
                },
                "valid_from": row["observed_at"],
                "verified_by": "supplier_price_list",
            }
            for row in rows
            if row["amount"] is not None
        ]
        if intervals:
            unit.connection.execute(history.insert(), intervals)

    def write_issues(self, unit, changes: dict) -> None:
        """Хранит индивидуальную диагностику, удаляя только разрешённые строки очереди проверки."""
        table = unit.table("source_publication_issues")
        if changes["resolved"]:
            unit.connection.execute(
                table.delete().where(
                    table.c.snapshot_id == changes["snapshot_id"],
                    table.c.ens_number.in_(changes["resolved"]),
                )
            )
        rows = changes["issues"]
        if rows:
            statement = insert(table).values(rows)
            unit.connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.snapshot_id, table.c.ens_number],
                    set_={key: statement.excluded[key] for key in ("status", "evidence")},
                    where=sa.or_(
                        table.c.status != statement.excluded.status,
                        table.c.evidence.is_distinct_from(statement.excluded.evidence),
                    ),
                )
            )

    def missing(self, unit, source_id, snapshot_id, *, after="", limit=500) -> list[dict]:
        """Ищет отсутствующие предложения без сравнения каждой пары строк."""
        offers, rows = (unit.table(name) for name in ("offers", "source_catalog_rows"))
        exists = sa.exists().where(
            rows.c.snapshot_id == snapshot_id,
            rows.c.ens_number == offers.c.source_offer_key,
            rows.c.is_primary,
        )
        query = (
            sa.select(offers.c.id, offers.c.source_offer_key)
            .where(
                offers.c.source_id == source_id,
                offers.c.supplier_normalized_id.is_not(None),
                offers.c.source_offer_key > after,
                offers.c.status == "active",
                ~exists,
            )
            .order_by(offers.c.source_offer_key)
            .limit(limit)
        )
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def mark_missing(self, unit, rows: list[dict], moment: datetime) -> None:
        """Закрывает доступность и цену без изменения карточек либо исходных данных."""
        table = unit.table("offers")
        identifiers = {row["id"]: moment for row in rows}
        unit.connection.execute(
            table.update()
            .where(table.c.id.in_(identifiers))
            .values(status="unavailable", updated_at=datetime.now(UTC))
        )
        self.write_prices(unit, [], identifiers)

    def issues(self, unit, snapshot_id, *, after="", limit=100) -> list[dict]:
        """Возвращает страницу доказательств спорных и ошибочных позиций."""
        table = unit.table("source_publication_issues")
        rows, norm = (unit.table(n) for n in ("source_catalog_rows", "normalized_records"))
        query = (
            sa.select(table, norm.c.normalized_name.label("name"))
            .join(
                rows,
                (rows.c.snapshot_id == table.c.snapshot_id)
                & (rows.c.ens_number == table.c.ens_number)
                & rows.c.is_primary,
            )
            .join(norm, norm.c.id == rows.c.normalized_id)
            .where(table.c.snapshot_id == snapshot_id, table.c.ens_number > after)
            .order_by(table.c.ens_number)
            .limit(limit)
        )
        return [dict(row) for row in unit.connection.execute(query).mappings()]

    def group_page(self, unit, source_id, *, after="", limit=100) -> list[dict]:
        """Показывает спорные соответствия с постраничным доступом."""
        table = unit.table("category_source_mappings")
        query = (
            sa.select(table)
            .where(
                table.c.source_id == source_id,
                table.c.external_category_key > after,
                table.c.status.in_(("ambiguous", "candidate")),
            )
            .order_by(table.c.external_category_key)
            .limit(limit)
        )
        return [dict(row) for row in unit.connection.execute(query).mappings()]
