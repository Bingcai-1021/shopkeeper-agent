"""Reviewed SQL examples, static verification, and bounded retrieval."""

import asyncio
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlglot import exp, parse
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from yaml import safe_load

from app.agent.olist_catalog import CONFIG_DIR
from app.agent.query_context import OLIST_END, OLIST_START, DateRange, QueryContext
from app.agent.sql_governance import validate_sql_static
from app.core.log import logger
from app.datasets.olist import ORDER_FINANCIALS, metadata

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
CaseStatus = Literal["draft", "verified", "rejected", "invalidated"]
CaseSplit = Literal["train", "dev", "test", "eval", "evaluation"]
_HELD_OUT_SPLITS = frozenset({"dev", "test", "eval", "evaluation"})
_VIEW_COLUMNS = (
    "order_id",
    "merchandise_amount",
    "freight_amount",
    "paid_amount",
    "item_count",
    "payment_count",
)


class CaseDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question: Text = Field(max_length=2000)
    sql: Text = Field(max_length=12000)
    family: Text = Field(max_length=128)
    split: CaseSplit = "train"
    description: str = Field(default="", max_length=1000)
    context: QueryContext | None = None


class CaseEvidence(BaseModel):
    """Reviewer-supplied independent evidence of business correctness."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: Text = Field(max_length=1000)
    details: Text = Field(max_length=4000)
    expected: str | None = Field(default=None, max_length=3000)
    observed: str | None = Field(default=None, max_length=3000)

    @field_validator("reference")
    @classmethod
    def independent_reference(cls, value: str) -> str:
        normalized = normalize_question(value)
        if value.strip().casefold().startswith("explain") or normalized in {
            "执行成功",
            "sql执行成功",
            "查询成功",
            "语法正确",
            "sqlvalid",
            "querysucceeded",
        }:
            raise ValueError("仅校验或成功执行不能作为业务结果正确性的独立证据。")
        return value

    @model_validator(mode="after")
    def checked_results(self):
        if (self.expected is None) != (self.observed is None):
            raise ValueError("参考结果与实际结果必须同时提供。")
        if self.expected is not None:
            try:
                matches = json.loads(self.expected) == json.loads(self.observed)
            except ValueError, TypeError:
                matches = self.expected.strip() == self.observed.strip()
            if not matches:
                raise ValueError("参考结果与实际结果不一致，不能审核通过。")
        return self


class SQLCase(CaseDraft):
    id: UUID
    status: CaseStatus = "draft"
    revision: int = Field(ge=1)
    fingerprint: str | None = None
    reviewer: str | None = None
    evidence: CaseEvidence | None = None
    review_reason: str | None = None
    updated_at: datetime
    created_at: datetime

    @property
    def case_id(self) -> str:
        return str(self.id)

    def prompt_record(self) -> dict:
        """Only the reviewed example itself is sent to SQL generation."""
        record = {
            "case_id": str(self.id),
            "revision": self.revision,
            "question": self.question,
            "sql": normalize_sql(self.sql),
            "description": self.description,
        }
        if self.context is not None:
            record["metrics"] = list(self.context.metrics)
            record["dimensions"] = list(self.context.group_by)
            if self.context.dynamic_dimension:
                record["dynamic_dimension"] = self.context.dynamic_dimension
        return record


def normalize_question(text: str) -> str:
    normalized = "".join(
        char
        for char in unicodedata.normalize("NFKC", text).casefold()
        if char.isalnum()
    )
    return re.sub(r"^(?:(?:请|帮我|帮忙|麻烦你|给我|请问|我想))+", "", normalized)


def _similar_question(first: str, second: str) -> bool:
    if first == second:
        return True
    return (
        min(len(first), len(second)) >= 10
        and SequenceMatcher(None, first, second, autojunk=False).ratio() >= 0.92
    )


@lru_cache(maxsize=1)
def _evaluation_records() -> tuple[tuple[str, ...], frozenset[str]]:
    root = Path(__file__).resolve().parents[2] / "tests" / "evaluations"
    questions, families = [], set()
    for name in ("olist_multiturn.yaml", "rag_retrieval.yaml"):
        path = root / name
        if not path.is_file():
            continue
        fixture = safe_load(path.read_text(encoding="utf-8")) or {}
        for group in fixture.get("groups", []):
            families.add(str(group["id"]).casefold())
            families.add(str(group.get("family") or "").casefold())
            questions.extend(turn.get("ask", "") for turn in group.get("turns", []))
        for entry in fixture.get("queries", []):
            questions.append(entry.get("question", ""))
            families.add(str(entry.get("family") or entry.get("id", "")).casefold())
    return tuple(normalize_question(q) for q in questions if q), frozenset(
        families - {""}
    )


def is_evaluation_duplicate(question: str, family: str | None = None) -> bool:
    questions, families = _evaluation_records()
    candidate = normalize_question(question)
    return bool(family and family.casefold() in families) or any(
        _similar_question(candidate, held_out) for held_out in questions
    )


def assert_case_fixture_isolation(cases) -> None:
    """Guard the reverse direction: fixtures must not overlap train examples."""
    conflicts = [
        case.id
        for case in cases
        if case.status == "verified"
        and case.split == "train"
        and is_evaluation_duplicate(case.question, case.family)
    ]
    if conflicts:
        raise ValueError(
            "SQL 知识库训练案例与评测集重合，请先隔离问题家族："
            + ", ".join(str(case_id) for case_id in conflicts)
        )


def _schema() -> dict:
    return {
        **{
            name: {col.name: str(col.type) for col in table.columns}
            for name, table in metadata.tables.items()
        },
        "order_financials": {column: "VARCHAR" for column in _VIEW_COLUMNS},
    }


def schema_metric_fingerprint() -> str:
    """Changes in warehouse fields, join keys, views or metric definitions invalidate examples."""
    schema = {
        name: {
            "columns": [
                {
                    "name": col.name,
                    "type": str(col.type),
                    "nullable": col.nullable,
                    "primary": col.primary_key,
                    "foreign": sorted(
                        foreign.target_fullname for foreign in col.foreign_keys
                    ),
                }
                for col in table.columns
            ],
            "constraints": sorted(
                str(constraint.sqltext)
                for constraint in table.constraints
                if hasattr(constraint, "sqltext")
            ),
        }
        for name, table in metadata.tables.items()
    }
    inputs = {
        "schema": schema,
        "order_financials": ORDER_FINANCIALS,
        "meta": safe_load(
            (CONFIG_DIR / "olist_meta_config.yaml").read_text(encoding="utf-8")
        ),
        "catalog": safe_load(
            (CONFIG_DIR / "olist_query_catalog.yaml").read_text(encoding="utf-8")
        ),
        "guard": (
            CONFIG_DIR.parent / "app/repositories/mysql/dw/scoped_olist_query.py"
        ).read_text(encoding="utf-8"),
        "compiler": (
            CONFIG_DIR.parent / "app/repositories/mysql/dw/olist_query.py"
        ).read_text(encoding="utf-8"),
        "governance": (
            CONFIG_DIR.parent / "app/agent/sql_governance.py"
        ).read_text(encoding="utf-8"),
        "execution": (
            CONFIG_DIR.parent / "app/services/sql_execution_service.py"
        ).read_text(encoding="utf-8"),
    }
    return hashlib.sha256(
        json.dumps(inputs, sort_keys=True, ensure_ascii=False, default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def current_sql_case_fingerprint() -> str:
    return schema_metric_fingerprint()


def normalize_sql(sql: str) -> str:
    try:
        statements = parse(sql, read="mysql")
    except ParseError as error:
        raise ValueError("SQL 无法解析。") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("SQL 案例必须是单条 SELECT。")
    # Canonicalize case, formatting and alias references when possible.
    return statements[0].sql(dialect="mysql", normalize=True, comments=False)


def validate_case_sql(sql: str, context: QueryContext | None = None) -> None:
    if re.search(r"/\*[!+]", sql):
        raise ValueError("SQL 案例不能包含数据库执行注释或优化器提示。")
    canonical = normalize_sql(sql)
    try:
        # Existing RAG guard validates allowed tables/functions, joins, grain, and
        # prohibits modifying statements, variables, INTO and nested queries.
        from app.repositories.mysql.dw.scoped_olist_query import scope_query

        plan = context or QueryContext(
            period=DateRange(start=OLIST_START, end=OLIST_END)
        )
        if plan.period is None:
            plan = plan.model_copy(
                update={"period": DateRange(start=OLIST_START, end=OLIST_END)}
            )
        scope_query(canonical, plan)
        validate_sql_static(canonical, engine="rag", context=plan)
        qualify(
            parse(canonical, read="mysql")[0],
            dialect="mysql",
            schema=_schema(),
            validate_qualify_columns=True,
        )
    except (ParseError, OptimizeError, ValueError) as error:
        raise ValueError(f"SQL 案例未通过静态安全校验：{error}") from error


class SQLCaseRetriever:
    """Fuse bounded BM25/vector ranking, then recheck the authoritative MySQL record."""

    def __init__(
        self,
        repository,
        embedding_client,
        qdrant=None,
        es=None,
        *,
        fingerprint: str | None = None,
        timeout: float = 5.0,
        candidate_limit: int = 20,
    ):
        self.repository = repository
        self.embedding_client = embedding_client
        self.qdrant = qdrant
        self.es = es
        self.fingerprint = fingerprint or current_sql_case_fingerprint()
        self.timeout = timeout
        self.candidate_limit = max(1, min(candidate_limit, 100))

    async def search(
        self,
        question: str,
        *,
        limit: int = 4,
        exclude_families=(),
        embedding: list[float] | None = None,
        exclude_splits=("dev", "test", "eval", "evaluation"),
    ) -> list[SQLCase]:
        if not question.strip() or limit < 1:
            return []

        async def lexical():
            if self.es is None:
                return []
            return await self.es.search(
                question, fingerprint=self.fingerprint, limit=self.candidate_limit
            )

        async def semantic():
            if self.qdrant is None or self.embedding_client is None:
                return []
            vector = (
                embedding
                if embedding is not None
                else await self.embedding_client.aembed_query(question)
            )
            return await self.qdrant.search(
                vector, fingerprint=self.fingerprint, limit=self.candidate_limit
            )

        async def bounded(label, call):
            try:
                async with asyncio.timeout(self.timeout):
                    return await call()
            except Exception as error:
                logger.warning(
                    "SQL case retrieval channel={} failed type={}",
                    label,
                    type(error).__name__,
                )
                return []

        channels = await asyncio.gather(
            bounded("bm25", lexical), bounded("vector", semantic)
        )
        scores = defaultdict(float)
        for channel in channels:
            seen = set()
            for rank, item in enumerate(channel[: self.candidate_limit], 1):
                try:
                    key = (
                        str(UUID(str(item["case_id"]))),
                        int(item["revision"]),
                        str(item["fingerprint"]),
                    )
                except KeyError, TypeError, ValueError:
                    continue
                if key in seen or key[2] != self.fingerprint:
                    continue
                seen.add(key)
                scores[key] += 1 / (60 + rank)
        if scores:
            ids = list(dict.fromkeys(key[0] for key in scores))
            records = await self.repository.list_verified(
                self.fingerprint, case_ids=ids
            )
            allowed = [
                case
                for case in records
                if (str(case.id), case.revision, case.fingerprint) in scores
            ]
            allowed.sort(
                key=lambda case: (
                    -scores[(str(case.id), case.revision, case.fingerprint)],
                    str(case.id),
                )
            )
        elif self.es is None and self.qdrant is None:
            # Small, deployment-independent lexical fallback for unindexed local cases.
            records = await self.repository.list_verified(
                self.fingerprint, limit=self.candidate_limit
            )
            query = normalize_question(question)
            allowed = sorted(
                records,
                key=lambda case: (
                    -SequenceMatcher(
                        None, query, normalize_question(case.question)
                    ).ratio()
                ),
            )
            allowed = [
                case
                for case in allowed
                if SequenceMatcher(
                    None, query, normalize_question(case.question)
                ).ratio()
                >= 0.45
            ]
        else:
            allowed = []
        excluded = {str(family).casefold() for family in exclude_families}
        splits = set(exclude_splits) | _HELD_OUT_SPLITS
        return [
            case
            for case in allowed
            if case.status == "verified"
            and case.fingerprint == self.fingerprint
            and case.split not in splits
            and case.family.casefold() not in excluded
            and not is_evaluation_duplicate(case.question, case.family)
        ][: min(limit, 10)]

    async def index_verified(self) -> int:
        """Explicit admin index operation; indexing never changes review status."""
        cases = await self.repository.list_verified(self.fingerprint)
        cases = [
            case
            for case in cases
            if not is_evaluation_duplicate(case.question, case.family)
        ]
        if self.es is not None:
            await self.es.replace(cases, fingerprint=self.fingerprint)
        if self.qdrant is not None:
            if self.embedding_client is None:
                raise ValueError("索引 SQL 案例需要 Embedding 服务。")
            await self.qdrant.replace(
                cases, self.embedding_client, fingerprint=self.fingerprint
            )
        return len(cases)
