# app/infrastructure/inference.py
"""OpenAI-совместимые shared-клиенты и явно маркированный изолированный mock."""

import hashlib
import json
import math
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from uuid import UUID

import httpx
from jsonschema import Draft202012Validator

from app.domain.catalog import DependencyUnavailable, InvalidModelOutput, fingerprint
from app.domain.product_identity import IDENTIFIERS, literal
from app.settings import Settings


class TransientInference(DependencyUnavailable):
    """Отмечает сбой связи, для которого допустима общая повторная попытка."""


class SharedInference:
    """Использует только логические shared-контракты; не запускает собственные модели."""

    def __init__(self, settings: Settings, vlm_slot=None):
        """Загружает неизменённые prompt/schema и ограниченные HTTP timeouts."""
        self.settings = settings
        self.vlm_slot = vlm_slot
        self.prompts, self.schemas = {}, {}
        for step, name in (
            (1, "product_understanding"),
            (2, "category_selection"),
        ):
            self.prompts[step] = Path(f"docs/prompts/answer_{step}_{name}.txt").read_text(
                encoding="utf-8"
            )
            self.schemas[step] = json.loads(
                Path(f"docs/contracts/answer_{step}.schema.json").read_text(encoding="utf-8")
            )
        self.client = httpx.Client(
            timeout=settings.inference_timeout_seconds, follow_redirects=False
        )
        self.mode = settings.inference_mode
        self.probe_times = {}
        self.revision_lock = threading.Lock()
        self.semaphore = threading.BoundedSemaphore(settings.inference_concurrency)
        self.usage = ContextVar("classification_vlm_usage", default=None)
        self.model_revision = (
            "mock-v1" if self.mode == "mock" else settings.shared_vlm_model_revision
        )
        self.embedding_revision = (
            "mock-hash-v1" if self.mode == "mock" else settings.shared_embedding_model_revision
        )
        self.dimensions = (
            settings.mock_embedding_dimensions
            if self.mode == "mock"
            else settings.embedding_dimensions
        )

    def check_availability(self) -> None:
        """Проверяет живые logical models с отдельным коротким readiness timeout."""
        if self.mode == "mock":
            return
        for base, logical in (
            (self.settings.shared_vlm_base_url, self.settings.shared_vlm_model),
            (self.settings.shared_embedding_base_url, self.settings.shared_embedding_model),
        ):
            try:
                response = self.client.get(
                    base.rstrip("/") + "/models", timeout=self.settings.readiness_timeout_seconds
                )
                response.raise_for_status()
                if not any(row["id"] == logical for row in response.json()["data"]):
                    raise ValueError("Logical model отсутствует")
            except (httpx.HTTPError, KeyError, ValueError) as error:
                raise DependencyUnavailable("Shared logical model не готов") from error

    def request(self, url: str, payload: dict) -> dict:
        """Ограничивает суммарное число одновременных shared inference запросов."""
        distributed = (
            self.vlm_slot(
                self.settings.inference_concurrency, self.settings.inference_timeout_seconds
            )
            if self.vlm_slot and url.endswith("/chat/completions")
            else nullcontext()
        )
        with self.semaphore, distributed:
            return self._request(url, payload)

    @contextmanager
    def budget(self):
        """Ограничивает все запросы завершения, включая повтор HTTP и исправление JSON."""
        usage = {"vlm_requests": 0, "vlm_retry_used": False}
        token = self.usage.set(usage)
        try:
            yield usage
        finally:
            self.usage.reset(token)

    def consume_request(self) -> None:
        """Считает только запросы VLM текущей позиции, отдельно от embedding."""
        usage = self.usage.get()
        if usage is not None:
            if usage["vlm_requests"] >= min(3, self.settings.classification_vlm_budget):
                raise DependencyUnavailable("Исчерпан бюджет VLM на позицию")
            usage["vlm_requests"] += 1

    def _request(self, url: str, payload: dict) -> dict:
        """Повторяет только timeout/429/5xx, ограниченно и без логирования payload."""
        chat = url.endswith("/chat/completions")
        retries = 0 if chat else self.settings.inference_retries
        for attempt in range(retries + 1):
            if chat:
                self.consume_request()
            try:
                response = self.client.post(url, json=payload)
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.TransportError("Временная недоступность inference")
                response.raise_for_status()
                return response.json()
            except (httpx.TransportError, httpx.TimeoutException) as error:
                if attempt == retries:
                    message = (
                        "Истёк таймаут shared inference"
                        if isinstance(error, httpx.TimeoutException)
                        else "shared inference временно недоступен"
                    )
                    raise TransientInference(message) from error
                time.sleep(min(2**attempt, 4))
            except (httpx.HTTPStatusError, ValueError) as error:
                raise DependencyUnavailable("shared inference отклонил контракт запроса") from error
        raise DependencyUnavailable("shared inference недоступен")

    def provenance(self, step: int, values: dict, resolve: bool = True) -> dict:
        """Вычисляет ключ cache по input/prompt/model без подмены неизвестной revision."""
        if resolve:
            self.ensure_revision()
        return {
            "input_sha256": fingerprint(values),
            "prompt_sha256": hashlib.sha256(self.prompts[step].encode()).hexdigest(),
            "model_logical_id": self.settings.shared_vlm_model,
            "model_revision": self.model_revision,
        }

    def ensure_revision(self, embedding: bool = False, *, refresh: bool = False) -> None:
        """Фиксирует наблюдаемую API revision, когда оператор не указал точную weights revision."""
        configured = (
            self.settings.shared_embedding_model_revision
            if embedding
            else self.settings.shared_vlm_model_revision
        )
        if self.mode == "mock" or configured != "unverified":
            return
        with self.revision_lock:
            self.probe_revision(embedding, refresh)

    def probe_revision(self, embedding: bool, refresh: bool) -> None:
        """Обновляет только наблюдаемую ревизию, сохраняя заданную оператором."""
        attribute = "embedding_revision" if embedding else "model_revision"
        revision = getattr(self, attribute)
        expired = (
            time.monotonic() - self.probe_times.get(attribute, float("-inf"))
            >= self.settings.taxonomy_reconcile_interval_seconds
        )
        if revision != "unverified" and not (
            revision.startswith("observed-api-") and (refresh or expired)
        ):
            return
        base = (
            self.settings.shared_embedding_base_url
            if embedding
            else self.settings.shared_vlm_base_url
        )
        logical = (
            self.settings.shared_embedding_model if embedding else self.settings.shared_vlm_model
        )
        processing = not embedding and not refresh
        attempts = 1 + int(processing and self.settings.inference_retries > 0)
        timeout = (
            self.settings.inference_timeout_seconds
            if processing
            else self.settings.readiness_timeout_seconds
        )
        for attempt in range(attempts):
            try:
                response = self.client.get(base.rstrip("/") + "/models", timeout=timeout)
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.TransportError("Временная недоступность /models")
                response.raise_for_status()
                model = next(row for row in response.json()["data"] if row["id"] == logical)
                revision = (
                    "observed-api-"
                    + fingerprint(
                        {k: model.get(k) for k in ("id", "root", "parent", "max_model_len")}
                    )[:24]
                )
                setattr(self, attribute, revision)
                self.probe_times[attribute] = time.monotonic()
                return
            except (httpx.HTTPError, ValueError, KeyError, TypeError, StopIteration) as error:
                if not isinstance(error, httpx.TransportError) or attempt + 1 == attempts:
                    raise DependencyUnavailable(
                        f"Не удалось проверить логическую модель {logical} через /models"
                    ) from error
                time.sleep(1)

    def answer(self, step: int, values: dict) -> dict:
        """Применяет один общий запасной запрос для распознавания и классификации."""
        with self.budget() if self.usage.get() is None else nullcontext():
            return self._answer(step, values, self.usage.get())

    def _answer(self, step: int, values: dict, usage: dict) -> dict:
        """Сохраняет диагностику, включая исчерпание общей попытки на другом шаге."""
        metadata = self.provenance(step, values)
        prompt = self.render_prompt(step, values)
        attempts = []
        for _ in range(2):
            discarded = []
            try:
                raw, finish = self.completion(step, values, prompt)
                answer = self.validate_answer(step, values, raw, finish, discarded=discarded)
            except InvalidModelOutput as error:
                attempts.append(error.diagnostic())
                if usage["vlm_retry_used"] or usage["vlm_requests"] >= 3 or self.mode == "mock":
                    error.attempts = attempts
                    raise
                usage["vlm_retry_used"] = True
                prompt += (
                    "\n\nПредыдущий ответ отклонён. Исправь следующую ошибку: "
                    + str(error)
                    + ". Верни только полный JSON согласно схеме и исходным ограничениям."
                )
            except TransientInference as error:
                attempts.append(
                    InvalidModelOutput(str(error), None, code="transport", step=step).diagnostic()
                )
                if usage["vlm_retry_used"] or not self.settings.inference_retries:
                    error.attempts = attempts
                    raise
                usage["vlm_retry_used"] = True
            except DependencyUnavailable as error:
                if attempts:
                    invalid = InvalidModelOutput(str(error), None, code="technical", step=step)
                    invalid.attempts = [*attempts, invalid.diagnostic()]
                    raise invalid from error
                raise
            else:
                return {
                    **metadata,
                    "answer_json": answer,
                    "raw_response_text": raw,
                    "finish_reason": finish,
                    "attempts": attempts,
                    "discarded_identifiers": discarded,
                    "mode": self.mode,
                }
        raise AssertionError("Не достигнут результат валидации")

    def completion(self, step: int, values: dict, prompt: str) -> tuple[object, str | None]:
        """Читает финальный content и finish_reason одного завершения."""
        if self.mode == "mock":
            self.consume_request()
            return json.dumps(self.mock_answer(step, values), ensure_ascii=False), "stop"
        result = self.request(
            self.settings.shared_vlm_base_url.rstrip("/") + "/chat/completions",
            {
                "model": self.settings.shared_vlm_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": min(700, self.settings.inference_max_tokens)
                if step == 2
                else self.settings.inference_max_tokens,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": f"answer_{step}", "schema": self.schemas[step]},
                },
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        try:
            choice = result["choices"][0]
            return choice["message"]["content"], choice.get("finish_reason")
        except (KeyError, IndexError, TypeError) as error:
            raise InvalidModelOutput(
                "Неверная структура ответа API", result, code="technical", step=step
            ) from error

    def validate_answer(
        self,
        step: int,
        values: dict,
        raw: object,
        finish: str | None,
        *,
        discarded: list[str] | None = None,
    ) -> dict:
        """Проверяет JSON, схему, UUID, evidence и согласованность полей."""

        def invalid(code: str, message: str) -> InvalidModelOutput:
            """Сохраняет исходный ответ, причину и этап."""
            return InvalidModelOutput(message, raw, code=code, step=step, finish_reason=finish)

        if finish == "length":
            raise invalid("truncated", "Генерация оборвалась по лимиту")
        if finish not in {None, "stop"}:
            raise invalid("technical", "API завершил генерацию без штатного ответа")
        try:
            answer = json.loads(raw)
        except (TypeError, ValueError) as error:
            raise invalid("json", "Модель не вернула корректный JSON") from error
        error = next(Draft202012Validator(self.schemas[step]).iter_errors(answer), None)
        if error:
            field = ".".join(map(str, error.absolute_path)) or "корень"
            suffix = (
                f" ({', '.join(sorted(set(error.validator_value) - answer.keys()))})"
                if (error.validator == "required" and isinstance(answer, dict))
                else ""
            )
            raise invalid("schema", f"Нарушена JSON Schema: {field}, {error.validator}{suffix}")
        if step == 2:
            try:
                self.validate_selection(values, answer["decision"])
            except ValueError as failure:
                raise invalid("candidate", str(failure)) from failure
            return answer
        if step == 1:
            sources = {
                e["evidence_id"]: e["text"] for e in values["evidence_bundle_json"]["evidence"]
            }
            allowed = set(sources)
            used = set(answer["evidence_ids"])
            for kind, claim in answer["identifiers"].items():
                if claim is None:
                    continue
                refs = set(claim["evidence_ids"])
                if not refs <= allowed:
                    raise invalid("evidence", "Недопустимые evidence IDs")
                if claim["origin"] == "inferred" and refs:
                    raise invalid("evidence", "Предположение не должно ссылаться на исходный факт")
                field = "seller_sku" if kind == "seller_code" else kind
                permitted = {"raw_name", f"raw_{field}", f"supplier_{field}"}
                if kind in {"brand", "model", "mark", "series"}:
                    permitted.add("supplier_title")
                if claim["origin"] == "source" and not any(
                    ref in permitted and literal(claim["value"], sources.get(ref, ""))
                    for ref in refs
                ):
                    answer["identifiers"][kind] = None
                    if discarded is not None:
                        discarded.append(kind)
                else:
                    used.update(refs)
            for attribute in answer["attributes"]:
                used.update(attribute["evidence_ids"])
            if answer["status"] == "recognized" and not used:
                raise invalid("evidence", "recognized без evidence")
            supplier_input = "supplier_page" in values["evidence_bundle_json"]
            if (
                supplier_input
                and (
                    answer["record_kind"] == "category_listing"
                    or answer["record_kind"] == "product_candidate"
                    and answer["status"] == "recognized"
                )
                and not any(ref.startswith("supplier_") for ref in answer["evidence_ids"])
            ):
                raise invalid(
                    "evidence", "Определение вида страницы требует ссылки на её содержимое"
                )
            technical_sources = {
                "raw_name",
                "raw_technical_characteristics",
                "supplier_title",
                "supplier_characteristics",
                "supplier_description",
                "supplier_page_text",
            }
            answer["attributes"] = [
                entry
                for entry in answer["attributes"]
                if any(
                    literal(value, sources.get(ref, ""))
                    for ref in technical_sources & set(entry["evidence_ids"])
                    for value in (
                        entry["value"],
                        entry["value"] + (entry["unit"] or ""),
                        entry["value"] + " " + (entry["unit"] or ""),
                    )
                )
            ]
            for kind in ("brand", "manufacturer", "mpn"):
                identity = answer["identifiers"][kind]
                answer[f"{kind}_candidate"] = (
                    identity["value"] if identity and identity["origin"] == "source" else None
                )
        if not used <= allowed:
            raise invalid("evidence", "Недопустимые evidence IDs")
        return answer

    @staticmethod
    def validate_selection(values: dict, decision: dict) -> None:
        """Различает доступные родители и назначаемые UUID в проверенном контексте."""
        action = decision["action"]
        if (action == "ksr_only") != bool(values["answer_1_json"].get("ksr_only")):
            raise ValueError("Выбранное действие недоступно в этом режиме")
        candidates = {str(row["category_id"]): row for row in values["category_candidates_json"]}
        parents = {
            str(row["category_id"]): row
            for row in values["answer_1_json"].get("category_parents", [])
        }
        for field in ("category_id", "fallback_id", "parent_id", "suggested_id"):
            identifier = decision.get(field)
            if identifier is None:
                continue
            try:
                key = str(UUID(identifier))
            except ValueError as error:
                raise ValueError("Некорректный UUID категории") from error
            category = (parents if field == "parent_id" else candidates).get(key)
            if (
                not category
                or not category.get("is_active", True)
                or (field != "parent_id" and not category.get("is_assignable", True))
            ):
                raise ValueError("UUID категории недоступен для указанного действия")
            decision[field] = key

    def render_prompt(self, step: int, values: dict) -> str:
        """Подставляет только placeholders исходного шаблона, не интерпретируя их внутри данных."""
        pattern = r"\{\{([a-zA-Z0-9_]+)\}\}"
        if set(re.findall(pattern, self.prompts[step])) != set(values):
            raise ValueError("Набор placeholders промпта не соответствует контракту")
        return re.sub(
            pattern,
            lambda match: json.dumps(values[match.group(1)], ensure_ascii=False),
            self.prompts[step],
        )

    def mock_answer(self, step: int, values: dict) -> dict:
        """Синтетическая детерминированная заглушка; результат всегда помечен MOCK."""
        if step == 2:
            selected = next(
                (c for c in values["category_candidates_json"] if c.get("is_assignable", True)),
                None,
            )
            if values["answer_1_json"].get("ksr_only"):
                decision = {"action": "ksr_only"}
            elif selected:
                decision = {"action": "assign_existing", "category_id": selected["category_id"]}
            else:
                decision = {"action": "needs_review", "cause": "no_category", "suggested_id": None}
            return {
                "decision": decision,
                "reason": "MOCK: синтетический выбор",
                "ksr": {"group_code": None, "short_code": None, "full_code": None, "reason": None},
            }
        bundle = values["evidence_bundle_json"]
        fields = bundle["normalized_fields"]
        name = fields.get("name") or ""
        listing = bool(re.search(r"каталог|цены от|купить.*недорого|коллекция", name, re.I))
        recognized = len(name.split()) >= 2 and not re.fullmatch(r"[\w-]{1,20}", name)
        return {
            "status": "recognized" if recognized else "insufficient_evidence",
            "record_kind": "category_listing"
            if listing
            else "product_candidate"
            if recognized
            else "unknown",
            "product_type": name.split()[0] if recognized else None,
            "generic_type": None,
            "purpose": None,
            "applications": [],
            "brand_candidate": fields.get("brand"),
            "manufacturer_candidate": fields.get("manufacturer"),
            "mpn_candidate": fields.get("mpn"),
            "identifiers": {
                key: {"value": fields[key], "origin": "source", "evidence_ids": [f"raw_{key}"]}
                if fields.get(key)
                else None
                for key in (*IDENTIFIERS, "seller_code")
            },
            "attributes": [],
            "evidence_ids": [e["evidence_id"] for e in bundle["evidence"]],
            "reason": "MOCK: только тестовый ответ, не проверка модели",
        }

    def embed(self, documents: list[str]) -> list[list[float]]:
        """Проверяет фактическую размерность и конечность всех координат."""
        self.ensure_revision(embedding=True)
        if self.mode == "mock":
            vectors = []
            for document in documents:
                vector = [0.0] * self.dimensions
                for token in re.findall(r"\w+", document.casefold()):
                    digest = hashlib.sha256(token.encode()).digest()
                    vector[int.from_bytes(digest[:4]) % self.dimensions] += (
                        1 if digest[4] % 2 else -1
                    )
                norm = math.sqrt(sum(v * v for v in vector)) or 1
                vectors.append([v / norm for v in vector])
        else:
            if self.embedding_revision == "unverified":
                raise DependencyUnavailable(
                    "SHARED_EMBEDDING_MODEL_REVISION не проверена оператором"
                )
            result = self.request(
                self.settings.shared_embedding_base_url.rstrip("/") + "/embeddings",
                {
                    "model": self.settings.shared_embedding_model,
                    "input": documents,
                },
            )
            try:
                vectors = [
                    row["embedding"] for row in sorted(result["data"], key=lambda row: row["index"])
                ]
            except (KeyError, TypeError) as error:
                raise DependencyUnavailable("Embedding вернул неверный контракт") from error
        if len(vectors) != len(documents) or any(
            len(v) != self.dimensions
            or not all(isinstance(n, (float, int)) and math.isfinite(n) for n in v)
            for v in vectors
        ):
            raise DependencyUnavailable(
                "Фактическая размерность/числа embedding не соответствуют конфигурации"
            )
        return vectors
