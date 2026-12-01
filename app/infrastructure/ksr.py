# app/infrastructure/ksr.py
"""Версионированное хранение КСР и разделённый поиск по структуре и ресурсам."""

import re
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid4, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from app.domain.catalog import CatalogError, DependencyUnavailable, fingerprint, json_value
from app.infrastructure.ksr_xlsx import read_ksr, read_snapshot


class KsrDirectory:
    """Публикует только успешно проиндексированную версию и проверяет кандидатов в SQL."""

    def __init__(self, store, index, inference, settings):
        """Переиспользует пул PostgreSQL, транспорт Qdrant и общую модель embedding."""
        self.store, self.index, self.inference, self.settings = store, index, inference, settings

    @staticmethod
    def save(unit, product_id, selection):
        """Сохраняет соответствие в транзакции записи позиции."""
        return save_match(unit, product_id, selection)

    def import_file(self, path, apply=False):
        """Разбирает файл целиком до записи, сохраняет все строки атомарно и идемпотентно."""
        data = read_snapshot(path, self.settings.snapshot_max_bytes)
        digest = sha256(data).hexdigest()
        nodes, resources, counts, exported = read_ksr(data)
        result = {
            "sha256": digest,
            "exported_at": exported,
            "nodes": len(nodes),
            "resources": len(resources),
            "counts": counts,
        }
        if not apply:
            return json_value(result)
        with self.store.transaction() as unit:
            unit.command("ksr_file", digest, {})
            existing = unit.all("ksr_versions", sha256=digest)
            if existing:
                return json_value({**result, "version_id": existing[0]["id"], "reused": True})
            version = unit.add(
                "ksr_versions",
                sha256=digest,
                filename=path.name,
                exported_at=exported,
                counts=counts,
            )["id"]
            for table, rows in (("ksr_nodes", nodes), ("ksr_resources", resources)):
                for start in range(0, len(rows), 2000):
                    unit.connection.execute(
                        unit.table(table).insert(),
                        [{"version_id": version, **row} for row in rows[start : start + 2000]],
                    )
            return json_value({**result, "version_id": version, "reused": False})

    def publish(self, digest):
        """Синхронизирует отдельную коллекцию и переключает чтение после проверки числа точек."""
        with self.store.record_lock("ksr:index"):
            return self._publish(digest)

    def _publish(self, digest):
        """Векторизует структуру, используя стабильные идентификаторы для безопасных повторов."""
        with self.store.readonly() as unit:
            versions = unit.all("ksr_versions", sha256=digest)
            if not versions:
                raise CatalogError("Сначала импортируйте версию КСР")
            version = versions[0]
            rows = sorted(unit.all("ksr_nodes", version_id=version["id"]), key=lambda r: r["code"])
        self.inference.ensure_revision(embedding=True)
        revision = self.inference.embedding_revision
        name = "product_ksr_" + fingerprint([digest, revision, self.inference.dimensions, 1])[:24]
        endpoint = f"/collections/{name}"
        existing = self.index.request("GET", endpoint, missing=True)
        if not existing:
            self.index.request(
                "PUT",
                endpoint,
                {"vectors": {"dense": {"size": self.inference.dimensions, "distance": "Cosine"}}},
            )
        count = self.index.request("POST", endpoint + "/points/count", {"exact": True})["count"]
        if count != len(rows):
            size = self.settings.embedding_batch_size
            for start in range(0, len(rows), size):
                batch = rows[start : start + size]
                vectors = self.inference.embed([f"{row['code']} {row['path']}" for row in batch])
                points = [
                    {
                        "id": str(uuid5(NAMESPACE_URL, f"{name}:{row['code']}")),
                        "vector": {"dense": vector},
                        "payload": {"code": row["code"], "kind": row["kind"]},
                    }
                    for row, vector in zip(batch, vectors, strict=True)
                ]
                self.index.request("PUT", endpoint + "/points?wait=true", {"points": points})
        verified = self.index.request("POST", endpoint + "/points/count", {"exact": True})["count"]
        if verified != len(rows):
            raise DependencyUnavailable("Число точек в индексе КСР не соответствует PostgreSQL")
        with self.store.transaction() as unit:
            table = unit.table("ksr_versions")
            unit.connection.execute(table.update().where(table.c.active).values(active=False))
            unit.update(
                "ksr_versions",
                version["id"],
                active=True,
                collection=name,
                embedding_revision=revision,
            )
        return {
            "sha256": digest,
            "collection": name,
            "points": verified,
            "reused": count == verified,
        }

    def candidates(self, fields, answer):
        """Соединяет ограниченный семантический поиск групп с индексированным SQL-поиском."""
        with self.store.readonly() as unit:
            versions = unit.all("ksr_versions", active=True)
        if not versions:
            return {}
        version = versions[0]
        query = " ".join(
            str(value)
            for value in (answer.get("product_type"), answer.get("purpose"), fields.get("name"))
            if value
        )[:500]
        if not query:
            return {}
        vector_codes = []
        try:
            self.inference.ensure_revision(embedding=True)
            if version["embedding_revision"] == self.inference.embedding_revision:
                data = self.index.request(
                    "POST",
                    f"/collections/{version['collection']}/points/query",
                    {
                        "query": self.inference.embed([query])[0],
                        "using": "dense",
                        "limit": 8,
                        "with_payload": True,
                        "filter": {"must": [{"key": "kind", "match": {"value": "group"}}]},
                    },
                )
                vector_codes = [point["payload"]["code"] for point in data["points"]]
        except DependencyUnavailable:
            pass
        words = list(dict.fromkeys(re.findall(r"[^\W\d_]{4,}", query.casefold())))[:16]
        terms = " OR ".join(words)
        with self.store.readonly() as unit:
            groups, resources = self._search(unit, version["id"], terms, vector_codes)
        return {"version_id": str(version["id"]), "groups": groups, "resources": resources}

    def search(self, query: str) -> dict:
        """Ищет точный код либо ограниченный набор текстовых совпадений в активной версии."""
        with self.store.readonly() as unit:
            versions = unit.all("ksr_versions", active=True)
            if not versions:
                return {"nodes": [], "resources": []}
            version = versions[0]["id"]
            nodes, resources = (unit.table(name) for name in ("ksr_nodes", "ksr_resources"))
            data = {}
            for label, table, field in (
                ("nodes", nodes, nodes.c.path),
                ("resources", resources, resources.c.name),
            ):
                code = table.c.code == query
                if label == "resources":
                    code = code | (table.c.short_code == query)
                document = sa.func.to_tsvector(sa.literal_column("'russian'"), field)
                terms = sa.func.websearch_to_tsquery(sa.literal_column("'russian'"), query)
                statement = (
                    sa.select(table)
                    .where(table.c.version_id == version, code | document.op("@@")(terms))
                    .order_by(code.desc(), sa.func.ts_rank(document, terms).desc(), table.c.code)
                    .limit(20)
                )
                data[label] = [dict(row) for row in unit.connection.execute(statement).mappings()]
            return json_value({"version_id": version, **data})

    @staticmethod
    def _search(unit, version, terms, codes):
        """Возвращает небольшие группы и ресурсы с выбранными кодами и единицами."""
        ranked = sa.text("""SELECT code, name, path FROM ksr_nodes WHERE version_id=:version
            AND kind='group'
            AND to_tsvector('russian',path) @@ websearch_to_tsquery('russian',:terms)
            ORDER BY
            ts_rank(to_tsvector('russian',name),websearch_to_tsquery('russian',:terms)) DESC,
            code LIMIT 6""")
        params = {"version": version, "terms": terms}
        lexical = (
            [dict(row) for row in unit.connection.execute(ranked, params).mappings()]
            if terms
            else []
        )
        nodes = unit.table("ksr_nodes")
        wanted = list(
            dict.fromkeys(
                [
                    *(row["code"] for row in lexical[:4]),
                    *codes,
                    *(row["code"] for row in lexical[4:]),
                ]
            )
        )[:8]
        if not wanted:
            return [], []
        by_code = {
            row.code: dict(row)
            for row in unit.connection.execute(
                sa.select(
                    nodes.c.code,
                    nodes.c.name,
                    nodes.c.path,
                ).where(
                    nodes.c.version_id == version, nodes.c.kind == "group", nodes.c.code.in_(wanted)
                )
            ).mappings()
        }
        resources = unit.connection.execute(
            sa.text("""SELECT code,short_code,group_code,name,unit
            FROM ksr_resources WHERE version_id=:version AND group_code=ANY(:groups)
            AND to_tsvector('russian',name) @@ websearch_to_tsquery('russian',:terms)
            ORDER BY
            ts_rank(to_tsvector('russian',name),websearch_to_tsquery('russian',:terms)) DESC,
            (code<>short_code),code LIMIT 12"""),
            {**params, "groups": list(by_code)},
        ).mappings()
        return [by_code[code] for code in wanted if code in by_code], [
            dict(row) for row in resources
        ]


def save_match(unit, product_id, selection):
    """Пишет автоматическое решение только для активной версии с приоритетом ручного выбора."""
    version = selection["version_id"]
    versions = unit.table("ksr_versions")
    if not unit.connection.scalar(
        sa.select(versions.c.active).where(versions.c.id == version).with_for_update(read=True)
    ):
        return False
    matches = unit.table("product_resource_matches")
    row = insert(matches).values(
        id=uuid4(), product_id=product_id, directory_type="ksr", origin="automatic", **selection
    )
    unit.connection.execute(
        row.on_conflict_do_nothing(
            index_elements=[matches.c.product_id, matches.c.directory_type, matches.c.version_id]
        )
    )
    return True
