"""Bounded retrieval and rank fusion for the RAG branch."""

import asyncio
import math
import re
from collections import defaultdict
from functools import lru_cache
from time import perf_counter
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field
from yaml import safe_load

from app.agent.olist_catalog import CONFIG_DIR, METRICS
from app.core.log import logger
from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo
from app.entities.value_info import ValueInfo
from app.repositories.es.value_aliases import aliases_for


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keyword_limit: int = Field(default=4, ge=1, le=8)
    bm25_limit: int = Field(default=20, ge=1, le=100)
    vector_limit: int = Field(default=20, ge=1, le=100)
    fusion_limit: int = Field(default=15, ge=1, le=100)
    rerank_limit: int = Field(default=15, ge=1, le=100)
    column_limit: int = Field(default=15, ge=1, le=100)
    metric_limit: int = Field(default=8, ge=1, le=100)
    value_limit: int = Field(default=12, ge=1, le=100)
    rrf_k: int = Field(default=60, ge=1, le=1000)
    timeout: float = Field(default=5.0, gt=0, le=30)
    rerank_timeout: float = Field(default=2.0, gt=0, le=10)
    vector_threshold: float = Field(default=0.6, ge=-1, le=1)
    enable_rule_rerank: bool = True
    enable_reranker: bool = False


class RetrievalResult(BaseModel):
    columns: list[ColumnInfo]
    metrics: list[MetricInfo]
    values: list[ValueInfo]
    trace: dict[str, Any]
    embedding: list[float] | None = Field(default=None, exclude=True)


Entity = TypeVar("Entity", ColumnInfo, MetricInfo, ValueInfo)


def unique(items: list[Entity]) -> list[Entity]:
    by_id = {}
    for item in items:
        by_id.setdefault(item.id, item)
    return list(by_id.values())


def rrf(channels: list[list[Entity]], k: int = 60) -> list[tuple[Entity, float]]:
    """Fuse per-channel entity ranks, without overweighting duplicate vectors."""
    scores = defaultdict(float)
    entities = {}
    for channel in channels:
        for rank, entity in enumerate(unique(channel), 1):
            entities.setdefault(entity.id, entity)
            scores[entity.id] += 1 / (k + rank)
    return [
        (entities[key], scores[key])
        for key in sorted(scores, key=lambda key: (-scores[key], key))
    ]


def contains(text: str, term: str) -> bool:
    term = term.strip()
    if not term:
        return False
    if term.isascii():
        return bool(
            re.search(
                r"(?<![\w.])" + re.escape(term) + r"(?![\w.])", text, re.I | re.ASCII
            )
        )
    return term in text


def _terms(entity: ColumnInfo | MetricInfo | ValueInfo) -> list[str]:
    if isinstance(entity, ValueInfo):
        return [str(entity.value), *aliases_for(entity.column_id, str(entity.value))]
    return [entity.id, entity.name, *entity.alias]


def _text(entity: ColumnInfo | MetricInfo | ValueInfo) -> str:
    if isinstance(entity, ValueInfo):
        return f"{entity.column_id} {entity.value}"
    return " ".join([*_terms(entity), entity.description])


@lru_cache(maxsize=1)
def _definitions() -> dict:
    with (CONFIG_DIR / "olist_meta_config.yaml").open(encoding="utf-8") as file:
        return safe_load(file)


def _requested_metrics(plan: dict) -> set[str]:
    keys = set(plan.get("metrics") or [])
    if plan.get("sort"):
        keys.add(plan["sort"]["metric"])
    return {METRICS[key].metadata for key in keys if key in METRICS}


class HybridRetriever:
    def __init__(self, context: dict, config: RetrievalConfig | None = None):
        self.context = context
        self.config = config or RetrievalConfig()

    async def retrieve(
        self,
        question: str,
        *,
        plan: dict | None = None,
        keywords: list[str] | None = None,
    ) -> RetrievalResult:
        started = perf_counter()
        shared_embedding = None
        config = self.config
        plan = plan or {}
        trace: dict[str, Any] = {
            "channels": {},
            "degraded": [],
            "scores": {},
            "fused": {},
        }
        query_terms = [
            question,
            *sorted(
                set(keywords or []) - {question}, key=lambda term: (-len(term), term)
            ),
        ]
        query_terms = query_terms[: config.keyword_limit]
        requested = _requested_metrics(plan)
        catalog = _definitions()
        allowed_columns = {
            f"{table['name']}.{column['name']}"
            for table in catalog["tables"]
            for column in table["columns"]
        }
        allowed_value_columns = {
            f"{table['name']}.{column['name']}"
            for table in catalog["tables"]
            for column in table["columns"]
            if column.get("sync")
        }
        allowed_metrics = {item["name"] for item in catalog["metrics"]}
        dimension_fields = {
            "customer_state": "customers.customer_state",
            "seller_state": "sellers.seller_state",
            "customer_city": "customers.customer_city",
            "seller_city": "sellers.seller_city",
            "seller_id": "order_items.seller_id",
            "product_category": "products.category_en",
            "payment_type": "order_payments.payment_type",
        }
        protected_columns = {
            dimension_fields[dimension]
            for dimension in (*plan.get("group_by", []), plan.get("dynamic_dimension"))
            if dimension in dimension_fields
        }
        for metric in _definitions()["metrics"]:
            if metric["name"] in requested:
                protected_columns.update(metric.get("relevant_columns", []))
        if plan.get("period"):
            protected_columns.add("orders.order_purchase_timestamp")
        protected_values = set()
        state_column = (
            "sellers.seller_state"
            if plan.get("state_role") == "seller"
            else "customers.customer_state"
        )
        for column_id, key in (
            (state_column, "customer_states"),
            ("order_payments.payment_type", "payment_types"),
            ("orders.order_status", "order_statuses"),
            ("products.category_en", "product_categories"),
        ):
            if plan.get(key):
                protected_columns.add(column_id)
                protected_values.update(f"{column_id}.{value}" for value in plan[key])

        def remaining():
            return max(0.001, config.timeout - (perf_counter() - started))

        async def attempt(label, operation):
            start = perf_counter()
            try:
                async with asyncio.timeout(remaining()):
                    result = await operation()
                trace["channels"][label] = {
                    "duration_ms": round((perf_counter() - start) * 1000),
                    "ids": [item.id for item in result],
                }
                return unique(result)
            except Exception as error:
                trace["degraded"].append(label)
                logger.warning(
                    "Hybrid retrieval channel={} failed type={}",
                    label,
                    type(error).__name__,
                )
                return []

        async def exact_metrics():
            entries = [
                MetricInfo(
                    item["name"],
                    item["name"],
                    item["description"],
                    item.get("relevant_columns", []),
                    item.get("alias", []),
                )
                for item in _definitions()["metrics"]
                if item["name"] in requested
                or any(
                    contains(question, term)
                    for term in [item["name"], *item.get("alias", [])]
                )
            ]
            return entries[: config.metric_limit]

        async def exact_columns():
            repository = self.context.get("meta_mysql_repository")
            if repository is None:
                return []
            matches = sorted(protected_columns)
            for table in _definitions()["tables"]:
                for column in table["columns"]:
                    column_id = f"{table['name']}.{column['name']}"
                    aliases = [column_id, column["name"], *column.get("alias", [])]
                    if column_id not in protected_columns and any(
                        contains(question, term) for term in aliases
                    ):
                        matches.append(column_id)
            # AsyncSession is shared; do not run MySQL lookups concurrently.
            result = []
            for column_id in matches[: config.column_limit]:
                entity = await repository.get_column_info_by_id(column_id)
                if entity is not None:
                    result.append(entity)
            return result

        async def lexical(method):
            # Treat all terms as one lexical channel, with deterministic term order.
            result = await asyncio.gather(
                *[method(query, limit=config.bm25_limit) for query in query_terms]
            )
            return [entry for entry, _ in rrf(result, config.rrf_k)][
                : config.bm25_limit
            ]

        async def vector():
            nonlocal shared_embedding
            embedding_client = self.context.get("embedding_client")
            if embedding_client is None:
                return [], []
            try:
                async with asyncio.timeout(remaining()):
                    # A single question vector is shared between both repositories.
                    vector = await embedding_client.aembed_query(question)
                    shared_embedding = vector
            except Exception as error:
                trace["degraded"].append("embedding")
                logger.warning("Hybrid embedding failed type={}", type(error).__name__)
                return [], []
            columns = self.context.get("column_qdrant_repository")
            metrics = self.context.get("metric_qdrant_repository")

            async def search(repository):
                return (
                    await repository.search(
                        vector,
                        score_threshold=config.vector_threshold,
                        limit=config.vector_limit,
                    )
                    if repository
                    else []
                )

            return await asyncio.gather(
                attempt("column_vector", lambda: search(columns)),
                attempt("metric_vector", lambda: search(metrics)),
            )

        metadata = self.context.get("metadata_es_repository")
        values = self.context.get("value_es_repository")

        async def no_results():
            return []

        (
            exact_c,
            exact_m,
            lexical_c,
            lexical_m,
            lexical_v,
            vectors,
        ) = await asyncio.gather(
            attempt("column_exact", exact_columns),
            attempt("metric_exact", exact_metrics),
            attempt("column_bm25", lambda: lexical(metadata.search_columns))
            if metadata
            else no_results(),
            attempt("metric_bm25", lambda: lexical(metadata.search_metrics))
            if metadata
            else no_results(),
            attempt("value_bm25", lambda: lexical(values.search))
            if values
            else no_results(),
            vector(),
        )

        async def rank(kind, channels, limit, protected=None):
            protected = protected or set()
            # A stale index cannot introduce entities removed from the authoritative catalogue.
            if kind == "columns":
                channels = [
                    [item for item in channel if item.id in allowed_columns]
                    for channel in channels
                ]
            elif kind == "metrics":
                channels = [
                    [item for item in channel if item.id in allowed_metrics]
                    for channel in channels
                ]
            else:
                channels = [
                    [
                        item
                        for item in channel
                        if item.column_id in allowed_value_columns
                    ]
                    for channel in channels
                ]
            fused = rrf(channels, config.rrf_k)
            trace["fused"][kind] = [
                {"id": item.id, "rrf": score}
                for item, score in fused[: config.fusion_limit]
            ]

            # Keep confirmed metrics and direct names above model-derived similarity.
            def key(pair):
                entity, score = pair
                exact = max(
                    (len(term) for term in _terms(entity) if contains(question, term)),
                    default=0,
                )
                return (
                    -int(entity.id in protected),
                    -int(config.enable_rule_rerank and exact > 0),
                    -score,
                    -exact if config.enable_rule_rerank else 0,
                    entity.id,
                )

            ordered = sorted(fused, key=key)[: config.fusion_limit]
            reranker = self.context.get("reranker")
            if config.enable_reranker and reranker and ordered:
                candidates = ordered[: config.rerank_limit]
                try:
                    async with asyncio.timeout(config.rerank_timeout):
                        scores = await reranker(
                            question, [_text(entity) for entity, _ in candidates]
                        )
                    if len(scores) != len(candidates) or not all(
                        math.isfinite(float(score)) for score in scores
                    ):
                        raise ValueError("invalid reranker scores")
                    order = sorted(
                        zip(candidates, scores, strict=True),
                        key=lambda item: (
                            key(item[0])[:2],
                            -float(item[1]),
                            key(item[0]),
                        ),
                    )
                    ordered = [pair for pair, _ in order] + ordered[len(candidates) :]
                except Exception as error:
                    trace["degraded"].append(f"{kind}_reranker")
                    logger.warning(
                        "Hybrid reranker kind={} failed type={}",
                        kind,
                        type(error).__name__,
                    )
            result = ordered[:limit]
            trace["scores"][kind] = [
                {"id": item.id, "rrf": score} for item, score in result
            ]
            return [item for item, _ in result]

        columns, metrics, values = await asyncio.gather(
            rank(
                "columns",
                [exact_c, lexical_c, vectors[0]],
                config.column_limit,
                protected_columns,
            ),
            rank(
                "metrics",
                [exact_m, lexical_m, vectors[1]],
                config.metric_limit,
                requested,
            ),
            rank("values", [lexical_v], config.value_limit, protected_values),
        )
        trace["duration_ms"] = round((perf_counter() - started) * 1000)
        logger.info("Hybrid retrieval {}", trace)
        return RetrievalResult(
            columns=columns,
            metrics=metrics,
            values=values,
            trace=trace,
            embedding=shared_embedding,
        )
