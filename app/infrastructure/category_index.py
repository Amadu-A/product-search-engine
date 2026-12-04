# app/infrastructure/category_index.py
"""Восстанавливаемая Qdrant-проекция PostgreSQL с outbox, hash reconciliation и RRF."""

import hashlib
import json
import logging
import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from app.application.category_selection import candidate_view
from app.domain.catalog import (
    CatalogError,
    ConflictError,
    DependencyUnavailable,
    fingerprint,
    json_value,
    query_attributes,
)

COLLECTION = re.compile(r"product_taxonomy_categories_v1_[a-f0-9]{12}_[a-f0-9]{12}")
VECTOR_FIELDS = ("document_sha256", "embedding_model_revision", "embedding_dimensions")
LOG = logging.getLogger(__name__)


class CategoryIndex:
    """Перестраивает только собственные коллекции; сохраняет предыдущий alias target."""

    def __init__(self, store, inference, settings):
        """Получает SQL truth, embedding и проверяемую версию шаблона."""
        self.store, self.inference, self.settings = store, inference, settings
        self.contract = json.loads(
            Path("docs/embedding/category_index_v1.json").read_text(encoding="utf-8")
        )
        self.client = httpx.Client(
            base_url=settings.qdrant_url.rstrip("/"),
            timeout=settings.qdrant_timeout_seconds,
            headers={"api-key": settings.qdrant_api_key.get_secret_value()}
            if settings.qdrant_api_key.get_secret_value()
            else {},
        )
        self.alias = settings.qdrant_collection_alias
        self.event_ids = []
        self.search_lock = Lock()
        self.search_tree = None
        if not re.fullmatch(r"product_taxonomy_categories_[a-zA-Z0-9_-]+", self.alias):
            raise ValueError(
                "Qdrant alias должен принадлежать namespace product_taxonomy_categories_"
            )

    def request(self, method: str, path: str, payload=None, missing=False):
        """Ограничивает HTTP; недоступность не маскируется состоянием ready."""
        try:
            response = self.client.request(method, path, json=payload)
            if missing and response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json().get("result")
        except (httpx.HTTPError, ValueError) as error:
            raise DependencyUnavailable("Qdrant недоступен или отклонил контракт") from error

    def projection(
        self, category: dict, revision: int, signature: tuple[str, int]
    ) -> tuple[str, dict]:
        """Сериализует template точно; непроверенные описания не входят в embedding."""
        reviewed = category["review_status"] == "approved"
        blank = self.contract["category_document"]["missing_text_placeholder"]
        document = self.contract["category_document"]["template"].format(
            category_name=category["name"],
            full_path=" > ".join(category["path_names"]),
            approved_aliases=", ".join(category["aliases"]) or blank,
            reviewed_description=(category["semantic_description"] if reviewed else None) or blank,
            reviewed_purpose=(category["semantic_purpose"] if reviewed else None) or blank,
            reviewed_exclusions=(category["semantic_exclusions"] if reviewed else None) or blank,
        )
        payload = {
            key: category[key]
            for key in (
                "parent_id",
                "path_ids",
                "path_names",
                "depth",
                "name",
                "source",
                "is_active",
                "is_assignable",
                "review_status",
            )
        }
        payload.update(
            category_id=str(category["id"]),
            document_sha256=hashlib.sha256(document.encode()).hexdigest(),
            taxonomy_revision=revision,
            aliases_version=fingerprint(category["aliases"]),
            document_version=self.contract["category_document"]["template_version"],
            embedding_model_revision=signature[0],
            embedding_dimensions=signature[1],
        )
        return document, json_value(payload)

    def scroll(self, collection: str) -> dict:
        """Сверяет реальные UUID/payload всех точек, не indexed_vectors_count."""
        points, offset = {}, None
        while True:
            payload = {"limit": 256, "with_payload": True, "with_vector": False}
            if offset is not None:
                payload["offset"] = offset
            result = self.request("POST", f"/collections/{collection}/points/scroll", payload)
            for point in result["points"]:
                points[str(point["id"])] = point["payload"]
            offset = result.get("next_page_offset")
            if offset is None:
                return points

    def status(self) -> dict:
        """Возвращает durable index state и outbox backlog независимо от UI."""
        with self.store.transaction() as unit:
            state = self.read_state(unit)
            table = unit.table("taxonomy_index_outbox")
            pending, retryable = unit.connection.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.count().filter(self.retryable(table)),
                )
                .select_from(table)
                .where(table.c.processed_at.is_(None))
            ).one()
        return json_value(
            {
                **state,
                "pending_events": pending,
                "retryable_events": retryable,
                "mode": self.inference.mode,
            }
        )

    @staticmethod
    def read_state(unit) -> dict:
        """Читает состояние действующей проекции без подсчёта очереди."""
        states = unit.all("taxonomy_index_state")
        return states[0] if states else {"status": "uninitialized"}

    def retryable(self, table):
        """Выбирает события с доступной повторной попыткой."""
        return sa.and_(
            table.c.attempts < self.settings.taxonomy_outbox_max_attempts,
            sa.or_(table.c.next_attempt_at.is_(None), table.c.next_attempt_at <= sa.func.now()),
        )

    @contextmanager
    def index_lock(self):
        """Сериализует сборку, переключение alias и операторскую очистку."""
        with self.store.engine.connect() as lock:
            acquired = lock.scalar(
                sa.text("SELECT pg_try_advisory_lock(hashtext('product_taxonomy_index_v1'))")
            )
            lock.commit()
            try:
                yield acquired
            finally:
                if acquired:
                    lock.execute(
                        sa.text("SELECT pg_advisory_unlock(hashtext('product_taxonomy_index_v1'))")
                    )
                    lock.commit()

    def sync(self, force: bool = False) -> dict:
        """Проверяет проекцию и подтверждает outbox после верификации."""
        with self.index_lock() as acquired:
            if not acquired:
                return {"status": "syncing", "reason": "Индекс уже обслуживается"}
            try:
                return self._sync(force)
            except Exception as error:
                if self.event_ids:
                    with self.store.transaction() as unit:
                        table = unit.table("taxonomy_index_outbox")
                        unit.connection.execute(
                            table.update()
                            .where(table.c.id.in_(self.event_ids))
                            .values(
                                last_error=f"{type(error).__name__}: Qdrant ACK не получен",
                                next_attempt_at=datetime.now(UTC) + timedelta(seconds=30),
                            )
                        )
                self.save_state(
                    status="error",
                    last_error=f"{type(error).__name__}: синхронизация не подтверждена",
                )
                raise

    def save_state(self, **values) -> None:
        """Сохраняет наблюдаемое состояние; готовность не выводится из count оптимизатора."""
        with self.store.transaction() as unit:
            self.write_state(unit, **values)

    def write_state(self, unit, **values) -> None:
        """Обновляет поколение и ACK в одной транзакции, если передан тот же UoW."""
        table = unit.table("taxonomy_index_state")
        row = {"collection_alias": self.alias, **values}
        unit.connection.execute(
            insert(table)
            .values(id=1, **{"embedding_dimensions": self.inference.dimensions, **row})
            .on_conflict_do_update(index_elements=[table.c.id], set_=row)
        )

    def aliases(self) -> dict[str, str]:
        """Читает все алиасы, чтобы защитить любой используемый target."""
        return {
            row["alias_name"]: row["collection_name"]
            for row in self.request("GET", "/aliases")["aliases"]
        }

    def compatible_prefix(self, signature: tuple[str, int]) -> str:
        """Сохраняет формат существующих совместимых поколений."""
        version = fingerprint(
            {
                "revision": signature[0],
                "dimensions": signature[1],
                "template": self.contract["category_document"],
            }
        )[:12]
        return f"product_taxonomy_categories_v1_{version}_"

    def embedding_signature(self, *, refresh: bool = False) -> tuple[str, int]:
        """Фиксирует пару ревизии и размерности для всего сетевого цикла."""
        self.inference.ensure_revision(embedding=True, refresh=refresh)
        return self.inference.embedding_revision, self.inference.dimensions

    def guarded_embedding(
        self, documents: list[str], signature: tuple[str, int], *, refresh: bool = False
    ) -> list[list[float]]:
        """Отклоняет пакет до записи, если во время запроса поменялась модель."""
        vectors = self.inference.embed(documents)
        if self.embedding_signature(refresh=refresh) != signature:
            raise DependencyUnavailable("Ревизия embedding изменилась во время запроса")
        return vectors

    def discard_collection(self, name: str, protected: set[str]) -> bool:
        """Удаляет версионированный target проекта после повторной проверки aliases."""
        if not COLLECTION.fullmatch(name) or name in protected or name in self.aliases().values():
            return False
        removed = self.request("DELETE", f"/collections/{name}", missing=True)
        if removed is False and self.request("GET", f"/collections/{name}", missing=True):
            raise DependencyUnavailable("Qdrant не подтвердил удаление поколения")
        return True

    def staged_target(self, state: dict, prefix: str, current: str | None) -> str:
        """Возобновляет совместимую сборку вместо выделения коллекции при каждом retry."""
        pending = state.get("building_collection_name")
        published = {current, state.get("collection_name"), state.get("previous_collection_name")}
        if pending and pending not in published and pending.startswith(prefix):
            if COLLECTION.fullmatch(pending) and pending not in self.aliases().values():
                return pending
        return prefix + uuid4().hex[:12]

    def retry_retirement(self, state: dict) -> None:
        """Повторяет только ранее зафиксированные удаления, защищая все действующие ссылки."""
        retired = state.get("retired_collections") or []
        if not retired:
            return
        protected = {
            state.get(key)
            for key in ("collection_name", "previous_collection_name", "building_collection_name")
        }
        protected.update(self.aliases().values())
        remaining = list(retired)
        for name in [name for name in retired if name not in protected][:25]:
            try:
                if self.discard_collection(name, protected):
                    remaining.remove(name)
            except DependencyUnavailable:
                LOG.warning("Удаление устаревшего поколения индекса отложено")
        if remaining != retired:
            self.save_state(retired_collections=remaining)

    def cleanup(self, *, apply: bool, expected_sha256: str | None, keep: list[str], limit: int):
        """Показывает ограниченный план и применяет его только по подтверждённому SHA-256."""
        if not 1 <= limit <= 100 or any(not COLLECTION.fullmatch(name) for name in keep):
            raise CatalogError("Укажите лимит от 1 до 100 и имена поколений собственного индекса")
        with self.index_lock() as acquired:
            if not acquired:
                raise ConflictError("Сейчас индекс синхронизируется. Повторите после завершения.")
            state = self.status()
            aliases = self.aliases()
            current = aliases.get(self.alias)
            if (
                not current
                or not COLLECTION.fullmatch(current)
                or current != state.get("collection_name")
                or state["status"] != "ready"
            ):
                raise ConflictError("Очистка доступна после подтверждённой синхронизации индекса")
            protected = set(aliases.values()) | set(keep)
            protected.update(
                state[key]
                for key in ("previous_collection_name", "building_collection_name")
                if state.get(key)
            )
            names = {row["name"] for row in self.request("GET", "/collections")["collections"]}
            candidates = sorted(name for name in names - protected if COLLECTION.fullmatch(name))
            plan = {
                "alias": self.alias,
                "active_collection": current,
                "protected_collections": sorted(protected),
                "eligible_collections": len(candidates),
                "collections": candidates[:limit],
            }
            checksum = fingerprint(plan)
            if not apply:
                return {"dry_run": True, "plan_sha256": checksum, **plan}
            if expected_sha256 != checksum:
                raise ConflictError("План изменился. Проверьте свежий preview и его SHA-256.")
            removed = []
            for name in plan["collections"]:
                if not self.discard_collection(name, protected):
                    raise ConflictError("У поколения появился alias; повторите preview.")
                removed.append(name)
            return {"dry_run": False, "plan_sha256": checksum, "removed": removed, **plan}

    def note_attempt(self, revision: int) -> dict:
        """Фиксирует попытку по видимым событиям, запоминая состояние поколений."""
        with self.store.transaction() as unit:
            state = self.read_state(unit)
            outbox = unit.table("taxonomy_index_outbox")
            self.event_ids = list(
                unit.connection.scalars(
                    sa.select(outbox.c.id)
                    .where(
                        outbox.c.processed_at.is_(None),
                        outbox.c.id <= revision,
                        self.retryable(outbox),
                    )
                    .order_by(outbox.c.id)
                    .with_for_update(skip_locked=True)
                    .limit(10000)
                )
            )
            if self.event_ids:
                unit.connection.execute(
                    outbox.update()
                    .where(outbox.c.id.in_(self.event_ids))
                    .values(attempts=outbox.c.attempts + 1)
                )
            return state

    def collection_info(self, name: str | None, prefix: str) -> dict | None:
        """Запрашивает параметры только у коллекции с совместимым именем."""
        if name and name.startswith(prefix) and COLLECTION.fullmatch(name):
            return self.request("GET", f"/collections/{name}", missing=True)
        return None

    def target_collection(
        self, state: dict, current: str | None, signature: tuple[str, int], force: bool
    ) -> str:
        """Использует совместимую коллекцию либо открывает сохранённую staging-сборку."""
        prefix = self.compatible_prefix(signature)
        candidate = current or state.get("collection_name")
        info = self.collection_info(candidate, prefix) if not force else None
        pending = state.get("building_collection_name")
        resume = pending and pending != candidate and pending.startswith(prefix)
        if self.compatible_vectors(info, signature[1]) and not resume:
            return candidate
        target = self.staged_target(state, prefix, current)
        retired = set(state.get("retired_collections") or [])
        if pending and pending != target and COLLECTION.fullmatch(pending):
            retired.add(pending)
        self.save_state(
            status="syncing",
            last_error=None,
            building_collection_name=target,
            retired_collections=sorted(retired),
        )
        info = self.collection_info(target, prefix)
        if info and not self.compatible_vectors(info, signature[1]):
            if not self.discard_collection(target, {current, state.get("collection_name")}):
                raise DependencyUnavailable("Нельзя заменить несовместимую staging-коллекцию")
            info = None
        if not info:
            self.request(
                "PUT",
                f"/collections/{target}",
                {"vectors": {"dense": {"size": signature[1], "distance": "Cosine"}}},
            )
        return target

    @staticmethod
    def compatible_vectors(info: dict | None, dimensions: int) -> bool:
        """Проверяет векторный контракт, допуская разные параметры хранения."""
        if not info:
            return False
        dense = info["config"]["params"]["vectors"].get("dense", {})
        return dense.get("size") == dimensions and dense.get("distance") == "Cosine"

    @staticmethod
    def matching_payload(left: dict, right: dict) -> bool:
        """Не требует переписывать точки только из-за номера ревизии таксономии."""
        return all(
            left.get(key) == value for key, value in right.items() if key != "taxonomy_revision"
        )

    def write_projection(
        self, target: str, signature: tuple[str, int], projections: dict
    ) -> tuple[int, int, int]:
        """Разделяет векторизацию, обновление метаданных и удаление отсутствующих точек."""
        actual = self.scroll(target)
        changed = [
            key
            for key, (_, payload) in projections.items()
            if not self.matching_payload(actual.get(key, {}), payload)
        ]
        vector_keys, payload_keys = [], []
        for key in changed:
            existing, expected = actual.get(key, {}), projections[key][1]
            keys = (
                vector_keys
                if any(existing.get(field) != expected[field] for field in VECTOR_FIELDS)
                else payload_keys
            )
            keys.append(key)
        deleted = sorted(set(actual) - set(projections))
        if not changed and not deleted:
            return 0, 0, 0
        self.save_state(status="syncing", last_error=None)
        batch_size = self.settings.embedding_batch_size
        for start in range(0, len(vector_keys), batch_size):
            keys = vector_keys[start : start + batch_size]
            vectors = self.guarded_embedding(
                [projections[key][0] for key in keys], signature, refresh=True
            )
            points = [
                {"id": key, "vector": {"dense": vector}, "payload": projections[key][1]}
                for key, vector in zip(keys, vectors, strict=True)
            ]
            self.request("PUT", f"/collections/{target}/points?wait=true", {"points": points})
        for start in range(0, len(payload_keys), 128):
            operations = [
                {"set_payload": {"points": [key], "payload": projections[key][1]}}
                for key in payload_keys[start : start + 128]
            ]
            self.request(
                "POST", f"/collections/{target}/points/batch?wait=true", {"operations": operations}
            )
        for start in range(0, len(deleted), 256):
            self.request(
                "POST",
                f"/collections/{target}/points/delete?wait=true",
                {"points": deleted[start : start + 256]},
            )
        verified = self.scroll(target)
        if set(verified) != set(projections) or any(
            not self.matching_payload(verified[key], payload)
            for key, (_, payload) in projections.items()
        ):
            raise DependencyUnavailable("Qdrant reconciliation: UUID/hash mismatch")
        return len(vector_keys), len(payload_keys), len(deleted)

    def switch_alias(self, current: str | None, target: str) -> None:
        """Переключает проверенное поколение атомарно и сверяет фактический alias."""
        actions = [{"delete_alias": {"alias_name": self.alias}}] if current else []
        actions.append({"create_alias": {"collection_name": target, "alias_name": self.alias}})
        self.request("POST", "/collections/aliases", {"actions": actions})
        if self.aliases().get(self.alias) != target:
            raise DependencyUnavailable("Qdrant не подтвердил переключение alias")

    def finish_snapshot(self, revision: int, **values) -> None:
        """Подтверждает SQL-снимок и метаданные поколения вместе."""
        now = datetime.now(UTC)
        with self.store.transaction() as unit:
            table = unit.table("taxonomy_index_outbox")
            unit.connection.execute(
                table.update()
                .where(table.c.id <= revision, table.c.processed_at.is_(None))
                .values(processed_at=now, last_error=None, next_attempt_at=None)
            )
            outdated = unit.taxonomy_revision() != revision
            self.write_state(
                unit,
                status="stale" if outdated else "ready",
                indexed_revision=revision,
                building_collection_name=None,
                last_successful_reconciliation=now,
                last_indexed_at=now,
                last_error=None,
                **values,
            )

    def _sync(self, force: bool) -> dict:
        """Исправляет совместимую проекцию или возобновляет подготовку нового поколения."""
        self.event_ids = []
        revision, snapshot = self.store.index_snapshot()
        state = self.note_attempt(revision)
        signature = self.embedding_signature()
        projections = {
            str(row["id"]): self.projection(row, revision, signature)
            for row in snapshot
            if row["is_active"] and row["ancestors_active"]
        }
        current = self.aliases().get(self.alias)
        if current and not COLLECTION.fullmatch(current):
            raise DependencyUnavailable("Alias указывает за пределы коллекций таксономии")
        target = self.target_collection(state, current, signature, force)
        vector_count, payload_count, deleted = self.write_projection(target, signature, projections)
        if self.embedding_signature(refresh=current != target) != signature:
            raise DependencyUnavailable("Ревизия embedding изменилась до публикации индекса")
        if current != target:
            self.switch_alias(current, target)
        previous = state.get("previous_collection_name")
        replaced = next(
            (name for name in (current, state.get("collection_name")) if name and name != target),
            None,
        )
        retired = set(state.get("retired_collections") or [])
        pending = state.get("building_collection_name")
        if pending and COLLECTION.fullmatch(pending):
            retired.add(pending)
        if replaced and previous and COLLECTION.fullmatch(previous):
            retired.add(previous)
        next_previous = replaced or previous
        retired.difference_update({target, next_previous})
        self.finish_snapshot(
            revision,
            collection_name=target,
            previous_collection_name=next_previous,
            retired_collections=sorted(retired),
            embedding_model_revision=signature[0],
            embedding_dimensions=signature[1],
            document_version=self.contract["category_document"]["template_version"],
            taxonomy_fingerprint=fingerprint(
                {key: value[1]["document_sha256"] for key, value in projections.items()}
            ),
        )
        state = self.status()
        self.retry_retirement(state)
        return {
            **self.status(),
            "points": len(projections),
            "upserted": vector_count + payload_count,
            "embedded": vector_count,
            "payload_updated": payload_count,
            "deleted": deleted,
            "previous_collection": current,
        }

    def search_projection(self) -> tuple[int, dict, dict]:
        """Привязывает карту узлов и непосредственных детей к текущей ревизии."""
        revision, rows = self.store.index_snapshot()
        with self.search_lock:
            if self.search_tree and self.search_tree[0] == revision:
                return self.search_tree
            by_id, children = {}, defaultdict(list)
            for row in rows:
                if not row["ancestors_active"] or row["review_status"] == "deprecated":
                    continue
                key = str(row["id"])
                by_id[key] = row
                children[str(row["parent_id"])].append(key)
            for siblings in children.values():
                siblings.sort(key=lambda key: (by_id[key]["sort_order"], key))
            if self.search_tree is None or revision >= self.search_tree[0]:
                self.search_tree = revision, by_id, children
            return revision, by_id, children

    def candidates(self, understanding: dict) -> tuple[list[dict], list[str]]:
        """Объединяет поиск с предками и ближайшими соседями из согласованного SQL-дерева."""
        revision, by_id, children = self.search_projection()
        tokens = set(
            re.findall(
                r"\w{3,}",
                " ".join(
                    str(understanding.get(key) or "")
                    for key in ("product_type", "generic_type", "purpose", "source_name")
                ).casefold(),
            )
        )
        lexical = [key for key in self.store.lexical_categories(tokens) if key in by_id]
        warnings, dense = [], []
        try:
            with self.store.transaction() as unit:
                state = self.read_state(unit)
            signature = self.embedding_signature()
            rebuilding = state.get("building_collection_name") not in {
                None,
                state.get("collection_name"),
            }
            if (
                (state["status"] != "ready" and not rebuilding)
                or state["indexed_revision"] != revision
                or (state["embedding_model_revision"], state["embedding_dimensions"]) != signature
                or not COLLECTION.fullmatch(state.get("collection_name") or "")
            ):
                raise DependencyUnavailable("Векторная проекция недоступна")
            blank = "не указано"
            query = self.contract["query_document"]["template"].format(
                product_type=understanding.get("product_type") or blank,
                generic_type=understanding.get("generic_type") or blank,
                purpose=understanding.get("purpose") or blank,
                applications=", ".join(understanding.get("applications", [])) or blank,
                type_disambiguating_attributes=query_attributes(understanding) or blank,
            )
            result = self.request(
                "POST",
                f"/collections/{state['collection_name']}/points/query",
                {
                    "query": self.guarded_embedding([query], signature)[0],
                    "using": "dense",
                    "limit": 20,
                    "with_payload": False,
                },
            )
            dense = [str(p["id"]) for p in result["points"] if str(p["id"]) in by_id]
        except DependencyUnavailable:
            warnings.append("vector_unavailable_or_stale")
        scores = {}
        for ranking in (dense, lexical):
            for rank, key in enumerate(ranking, 1):
                scores[key] = scores.get(key, 0) + 1 / (60 + rank)
        ordered = sorted(scores, key=lambda key: (-scores[key], key))
        selected = ordered[: self.settings.category_candidate_top_k]
        branch = dict.fromkeys(
            ancestor
            for key in selected[:4]
            for ancestor in reversed(by_id[key]["path_ids"])
            if ancestor in by_id
        )
        related = list(
            dict.fromkeys(
                [
                    *selected,
                    *branch,
                    *(child for parent in branch for child in children[parent][:3]),
                ]
            )
        )[:24]
        return [candidate_view(by_id[key]) for key in related], warnings

    def parent_candidates(self, candidates: list[dict]) -> list[dict]:
        """Собирает главные разделы и подходящих по глубине предков из SQL-проекции."""
        _, by_id, children = self.search_projection()
        identifiers = dict.fromkeys(
            [
                *children.get("None", ()),
                *(key for category in candidates for key in category["path_ids"]),
            ]
        )
        return [
            candidate_view(by_id[key])
            for key in identifiers
            if key in by_id
            and len(by_id[key]["path_ids"]) < 4
            and all(parent in by_id for parent in by_id[key]["path_ids"])
        ]
