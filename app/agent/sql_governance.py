"""Shared, deterministic SQL safety, contract, and repair-state rules."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from functools import lru_cache
from time import monotonic
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError
from sqlglot import exp, parse
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from yaml import safe_load

from app.agent.olist_catalog import CONFIG_DIR, METRICS
from app.agent.query_context import QueryContext
from app.conf.app_config import SqlGovernanceConfig, app_config
from app.datasets.olist import metadata
from app.repositories.mysql.dw.scoped_olist_query import (
    FUNCTIONS,
    TABLES,
    ExplorationPlanMismatch,
    InvalidExploration,
)


class SqlCategory(StrEnum):
    SYNTAX = "syntax"
    SECURITY = "security"
    SCHEMA = "schema"
    JOIN = "join"
    GRAIN = "grain"
    METRIC = "metric"
    PLAN = "plan"
    PERFORMANCE = "performance"
    RESOURCE = "resource"
    PERMISSION = "permission"
    CONNECTION = "connection"
    EXECUTION = "execution"
    UNKNOWN = "unknown"


class SqlStage(StrEnum):
    VALIDATE = "validate"
    PARSE = "parse"
    SECURITY = "security"
    SCHEMA = "schema"
    JOIN = "join"
    GRAIN = "grain"
    METRIC = "metric"
    PLAN = "plan"
    EXPLAIN = "explain"
    EXECUTE = "execute"


class SqlFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: SqlCategory
    code: str
    stage: SqlStage
    message: str
    repairable: bool = False
    needs_schema_refresh: bool = False
    needs_metric_refresh: bool = False
    repair_strategy: str | None = None


class SqlValidationResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    engine: Literal["structured", "rag"]
    sql_hash: str
    plan_hash: str
    passed: bool
    guarded_sql: str | None = None
    issues: tuple[SqlFailure, ...] = ()
    cost: dict[str, Any] | None = None
    checks: list[str] = Field(default_factory=list)


class SqlRepairState(BaseModel):
    max_attempts: int = 1
    max_schema_refreshes: int = 1
    max_metric_refreshes: int = 1
    max_seconds: float = 30.0
    attempts: int = 0
    schema_refreshes: int = 0
    metric_refreshes: int = 0
    started_at: float = Field(default_factory=monotonic)
    seen_sql_hashes: list[str] = Field(default_factory=list)
    seen_error_codes: list[str] = Field(default_factory=list)
    status: Literal[
        "not_started", "repairing", "repaired", "exhausted", "rejected"
    ] = "not_started"
    history: list[dict[str, Any]] = Field(default_factory=list)

    @classmethod
    def from_config(cls, config: SqlGovernanceConfig | None = None) -> "SqlRepairState":
        config = config or app_config.sql
        return cls(
            max_attempts=config.max_repair_attempts,
            max_schema_refreshes=config.max_schema_refreshes,
            max_metric_refreshes=config.max_metric_refreshes,
            max_seconds=config.max_sql_seconds,
        )

    @classmethod
    def from_state(cls, state: dict[str, Any] | None) -> "SqlRepairState":
        if state:
            return cls.model_validate(state)
        return cls.from_config()

    @property
    def expired(self) -> bool:
        return monotonic() - self.started_at >= self.max_seconds

    def begin(
        self,
        failure: SqlFailure,
        sql_hash: str,
        *,
        allow_refresh: bool = True,
    ) -> dict[str, Any] | None:
        """Record one repair attempt; return refresh flags when it may proceed."""
        if not failure.repairable or self.attempts >= self.max_attempts:
            return None
        if self.expired or sql_hash in self.seen_sql_hashes:
            return None
        signature = f"{failure.category}:{failure.code}"
        if signature in self.seen_error_codes and self.attempts:
            return None

        self.attempts += 1
        self.seen_sql_hashes.append(sql_hash)
        self.seen_error_codes.append(signature)
        self.status = "repairing"
        refresh_schema = bool(
            allow_refresh
            and failure.needs_schema_refresh
            and self.schema_refreshes < self.max_schema_refreshes
        )
        refresh_metric = bool(
            allow_refresh
            and failure.needs_metric_refresh
            and self.metric_refreshes < self.max_metric_refreshes
        )
        if refresh_schema:
            self.schema_refreshes += 1
        if refresh_metric:
            self.metric_refreshes += 1
        self.history.append(
            {
                "attempt": self.attempts,
                "category": failure.category,
                "code": failure.code,
                "stage": failure.stage,
                "needs_schema_refresh": refresh_schema,
                "needs_metric_refresh": refresh_metric,
                "sql_hash": sql_hash,
            }
        )
        return {
            "refresh_schema": refresh_schema,
            "refresh_metric": refresh_metric,
        }


class SqlGovernanceError(InvalidExploration):
    """Typed failure raised by the shared validation pipeline."""

    def __init__(self, failure: SqlFailure):
        self.failure = failure
        super().__init__(
            failure.message,
            category=failure.category.value,
            code=failure.code,
        )


_REPAIRABLE = {
    SqlCategory.SYNTAX,
    SqlCategory.SCHEMA,
    SqlCategory.JOIN,
    SqlCategory.GRAIN,
    SqlCategory.METRIC,
    SqlCategory.PLAN,
    SqlCategory.PERFORMANCE,
}
_SCHEMA_REFRESH = {SqlCategory.SCHEMA}
_METRIC_REFRESH = {SqlCategory.METRIC}
_PERMISSION_CODES = {1044, 1045, 1142, 1227, 1345}
_CONNECTION_CODES = {1040, 1042, 2002, 2003, 2006, 2013}
_RESOURCE_CODES = {1028, 1038, 1039, 1205, 1213, 1226, 1317, 3024}
_SCHEMA_CODES = {1052, 1054, 1146}
_GRAIN_CODES = {1055, 1140}
_SYNTAX_CODES = {1064, 1066}
_PLAN_CODES = {1051, 1241, 1264}

_STRUCTURED_FUNCTIONS = FUNCTIONS | {
    "DATE_ADD",
    "DATE_SUB",
    "WEEKDAY",
    "JULIANDAY",
    "CURRENT_DATE",
    "CURRENT_TIMESTAMP",
    "EXISTS",
}
_RAG_FUNCTIONS = FUNCTIONS | {"EXISTS"}
_DANGEROUS_FUNCTIONS = {
    "BENCHMARK",
    "LOAD_FILE",
    "SLEEP",
}
_VIEW_COLUMNS = tuple(
    name
    for name in (
        "order_id",
        "merchandise_amount",
        "freight_amount",
        "paid_amount",
        "item_count",
        "payment_count",
    )
)
_VERIFIABLE_METRICS = {
    "gmv",
    "order_count",
    "freight_amount",
    "paid_amount",
    "avg_review_score",
    "avg_delivery_days",
    "late_delivery_rate",
    "units_sold",
}
_STRICT_ALIAS_METRICS = _VERIFIABLE_METRICS - {"order_count"}


def _normalized(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.casefold())


@lru_cache(maxsize=1)
def warehouse_schema() -> dict[str, dict[str, str]]:
    schema = {
        name: {column.name: str(column.type) for column in table.columns}
        for name, table in metadata.tables.items()
    }
    schema["order_financials"] = {column: "VARCHAR" for column in _VIEW_COLUMNS}
    return schema


@lru_cache(maxsize=1)
def _metric_aliases() -> dict[str, str]:
    definitions = safe_load(
        (CONFIG_DIR / "olist_meta_config.yaml").read_text(encoding="utf-8")
    )
    aliases: dict[str, set[str]] = {}
    for entry in definitions.get("metrics", []):
        name = entry["name"]
        key = next(
            (
                key
                for key, definition in METRICS.items()
                if definition.metadata == name
            ),
            None,
        )
        if key is None:
            continue
        definition = METRICS[key]
        label = definition.label.split("（")[0].split("(")[0]
        terms = [
            key,
            definition.column,
            definition.metadata,
            definition.label,
            label,
            *entry.get("alias", []),
        ]
        for term in terms:
            aliases.setdefault(_normalized(str(term)), set()).add(key)
    return {
        term: next(iter(keys))
        for term, keys in aliases.items()
        if len(keys) == 1
    }


def _plan_hash(context: QueryContext | None) -> str:
    payload = context.model_dump(mode="json") if context else {}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def sql_hash(sql: str) -> str:
    try:
        statements = parse(sql, read="mysql")
        normalized = statements[0].sql(dialect="mysql", comments=False)
    except Exception:
        normalized = sql
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _failure(
    category: SqlCategory,
    code: str,
    message: str,
    stage: SqlStage,
    *,
    strategy: str | None = None,
) -> SqlFailure:
    return SqlFailure(
        category=category,
        code=code,
        stage=stage,
        message=message,
        repairable=category in _REPAIRABLE,
        needs_schema_refresh=category in _SCHEMA_REFRESH,
        needs_metric_refresh=category in _METRIC_REFRESH,
        repair_strategy=strategy,
    )


def classify_exception(
    error: BaseException,
    *,
    stage: SqlStage = SqlStage.VALIDATE,
) -> SqlFailure:
    """Map parser, guard, and MySQL errors to one stable failure taxonomy."""
    if isinstance(error, SqlGovernanceError):
        return error.failure
    if isinstance(error, ExplorationPlanMismatch):
        category = error.category
        return _failure(
            SqlCategory(category),
            error.code,
            str(error),
            stage,
            strategy=category,
        )
    if isinstance(error, InvalidExploration):
        category = getattr(error, "category", SqlCategory.SECURITY.value)
        return _failure(
            SqlCategory(category),
            getattr(error, "code", "invalid_sql"),
            str(error),
            stage,
            strategy=category,
        )
    if isinstance(error, ParseError):
        return _failure(
            SqlCategory.SYNTAX,
            "sql_parse_error",
            "生成的 SQL 无法解析。",
            SqlStage.PARSE,
            strategy="syntax_repair",
        )
    if isinstance(error, TimeoutError):
        return _failure(
            SqlCategory.RESOURCE,
            "query_timeout",
            "数据库查询超时。",
            stage,
        )
    if isinstance(error, DBAPIError):
        orig = error.orig
        args = getattr(orig, "args", ()) if orig is not None else ()
        code = args[0] if args else None
        detail = str(orig if orig is not None else error)
        if isinstance(code, int):
            if code in _PERMISSION_CODES:
                return _failure(
                    SqlCategory.PERMISSION,
                    f"mysql_{code}",
                    f"数据库权限不足：{detail}",
                    stage,
                )
            if code in _CONNECTION_CODES:
                return _failure(
                    SqlCategory.CONNECTION,
                    f"mysql_{code}",
                    f"数据库连接不可用：{detail}",
                    stage,
                )
            if code in _RESOURCE_CODES:
                return _failure(
                    SqlCategory.RESOURCE,
                    f"mysql_{code}",
                    f"查询超过数据库资源限制：{detail}",
                    stage,
                )
            if code in _SCHEMA_CODES:
                return _failure(
                    SqlCategory.SCHEMA,
                    f"mysql_{code}",
                    f"SQL 引用的表或字段不存在：{detail}",
                    stage,
                    strategy="schema_refresh",
                )
            if code in _GRAIN_CODES:
                return _failure(
                    SqlCategory.GRAIN,
                    f"mysql_{code}",
                    f"SQL 分组或聚合粒度不符合要求：{detail}",
                    stage,
                    strategy="grain_repair",
                )
            if code in _SYNTAX_CODES:
                return _failure(
                    SqlCategory.SYNTAX,
                    f"mysql_{code}",
                    f"SQL 语法或别名不正确：{detail}",
                    stage,
                    strategy="syntax_repair",
                )
            if code in _PLAN_CODES:
                return _failure(
                    SqlCategory.PLAN,
                    f"mysql_{code}",
                    f"SQL 与查询计划不一致：{detail}",
                    stage,
                    strategy="plan_repair",
                )
        return _failure(
            SqlCategory.UNKNOWN,
            f"mysql_{code}" if code is not None else "database_error",
            f"数据库返回未分类错误：{detail}",
            stage,
        )
    return _failure(
        SqlCategory.UNKNOWN,
        type(error).__name__,
        f"SQL 校验失败：{type(error).__name__}",
        stage,
    )


def _function_name(node: exp.Expression) -> str:
    name = (
        node.name.upper()
        if isinstance(node, exp.Anonymous)
        else node.sql_name()
    )
    if isinstance(node, exp.Func):
        if isinstance(node, exp.Cast):
            return "CAST"
    return name


def _check_ast(
    statement: exp.Select,
    *,
    engine: Literal["structured", "rag"],
    config: SqlGovernanceConfig,
    original_sql: str,
) -> None:
    if len(original_sql) > config.max_sql_chars:
        raise SqlGovernanceError(
            _failure(
                SqlCategory.SECURITY,
                "sql_too_long",
                "SQL 超过允许长度。",
                SqlStage.SECURITY,
            )
        )
    if engine == "rag" and (
        any(statement.args.get(key) for key in ("with_", "into", "locks", "offset"))
        or statement.find(
            exp.Subquery,
            exp.SetOperation,
            exp.SessionParameter,
            exp.Parameter,
            exp.Placeholder,
        )
    ):
        raise SqlGovernanceError(
            _failure(
                SqlCategory.SECURITY,
                "unsupported_query_shape",
                "该分析需要一条直接按订单聚合的查询。",
                SqlStage.SECURITY,
            )
        )

    tables = list(statement.find_all(exp.Table))
    if len({table.name.lower() for table in tables}) > config.max_join_tables:
        raise SqlGovernanceError(
            _failure(
                SqlCategory.PLAN,
                "too_many_tables",
                "查询涉及的数据表超过允许数量。",
                SqlStage.JOIN,
            )
        )
    for table in tables:
        if (
            not isinstance(table.this, exp.Identifier)
            or table.name.lower() not in TABLES
            or table.db
            or table.catalog
        ):
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.SECURITY,
                    "table_not_allowed",
                    "查询包含不在 Olist 数据仓库范围内的表。",
                    SqlStage.SECURITY,
                )
            )

    for join in statement.find_all(exp.Join):
        if not join.args.get("on") and not join.args.get("using"):
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.JOIN,
                    "join_without_condition",
                    "查询包含没有关联条件的 JOIN。",
                    SqlStage.JOIN,
                    strategy="join_repair",
                )
            )

    for function in statement.find_all(exp.Func):
        if function.find_ancestor(exp.Hint) is not None:
            continue
        name = _function_name(function)
        if name in _DANGEROUS_FUNCTIONS:
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.SECURITY,
                    "function_not_allowed",
                    f"查询包含不允许的函数 {name}。",
                    SqlStage.SECURITY,
                )
            )
        allowed = _STRUCTURED_FUNCTIONS if engine == "structured" else _RAG_FUNCTIONS
        if (
            name not in allowed
            and not isinstance(function, (exp.And, exp.Or, exp.Case))
        ):
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.SECURITY,
                    "function_not_allowed",
                    f"查询包含未支持的计算函数 {name}。",
                    SqlStage.SECURITY,
                )
            )

    for projection in statement.expressions:
        value = (
            projection.this if isinstance(projection, exp.Alias) else projection
        ).unnest()
        if isinstance(value, exp.Star) or (
            isinstance(value, exp.Column) and isinstance(value.this, exp.Star)
        ):
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.SECURITY,
                    "select_star_not_allowed",
                    "分析查询必须显式列出输出字段。",
                    SqlStage.SECURITY,
                )
            )

    # SQLGlot's qualifier checks every referenced column against the real
    # Olist schema. This catches mistakes before waiting for MySQL to fail.
    try:
        qualify(
            statement.copy(),
            dialect="mysql",
            schema=warehouse_schema(),
            validate_qualify_columns=True,
        )
    except (OptimizeError, ParseError, ValueError) as error:
        raise SqlGovernanceError(
            _failure(
                SqlCategory.SCHEMA,
                "column_not_found",
                f"SQL 引用了不存在或无法解析的字段：{error}",
                SqlStage.SCHEMA,
                strategy="schema_refresh",
            )
        ) from error


def _unwrapped_projection(projection: exp.Expression) -> exp.Expression:
    value = (
        projection.this if isinstance(projection, exp.Alias) else projection
    ).unnest()
    while isinstance(value, (exp.Coalesce, exp.Round, exp.Cast)):
        value = value.this.unnest()
    return value


def _expression_metric(projection: exp.Expression) -> str | None:
    value = _unwrapped_projection(projection)
    aggregate = next(
        iter(
            node
            for node in (
                value
                if isinstance(value, (exp.Sum, exp.Avg, exp.Count))
                else None,
            )
            if node is not None
        ),
        None,
    )
    if aggregate is None:
        aggregate = next(
            iter(value.find_all(exp.Sum, exp.Avg, exp.Count)),
            None,
        )
    if aggregate is None:
        return None
    columns = {column.name.lower() for column in aggregate.find_all(exp.Column)}
    if isinstance(aggregate, exp.Sum):
        if columns & {"payment_value", "paid_amount"}:
            return "paid_amount"
        if columns & {"freight_value", "freight_amount"}:
            return "freight_amount"
        if columns & {"price", "merchandise_amount"}:
            return "gmv"
        if columns & {"item_count"}:
            return "units_sold"
        return None
    if isinstance(aggregate, exp.Count):
        if columns & {"order_item_id", "item_count"}:
            return "units_sold"
        if "order_id" in columns or not columns:
            return "order_count"
        return None
    if isinstance(aggregate, exp.Avg):
        if "review_score" in columns:
            return "avg_review_score"
        if "order_delivered_customer_date" in columns:
            return (
                "late_delivery_rate"
                if "order_estimated_delivery_date" in columns
                else "avg_delivery_days"
            )
    return None


def _validate_metric_contract(
    statement: exp.Select,
    context: QueryContext | None,
) -> None:
    if context is None or not context.metrics:
        return
    aliases = _metric_aliases()
    recognized: set[str] = set()
    for projection in statement.expressions:
        alias = projection.alias
        alias_metric = aliases.get(_normalized(alias)) if alias else None
        expression_metric = _expression_metric(projection)
        if alias_metric:
            recognized.add(alias_metric)
        if expression_metric:
            recognized.add(expression_metric)
        if (
            alias_metric in _STRICT_ALIAS_METRICS
            and expression_metric is not None
            and expression_metric != alias_metric
        ):
            raise SqlGovernanceError(
                _failure(
                    SqlCategory.METRIC,
                    "metric_alias_mismatch",
                    f"输出列 {alias} 被当作 {alias_metric}，但表达式计算的是 {expression_metric}。",
                    SqlStage.METRIC,
                    strategy="metric_refresh",
                )
            )
    missing = [
        metric
        for metric in context.metrics
        if metric in _VERIFIABLE_METRICS and metric not in recognized
    ]
    if missing:
        raise SqlGovernanceError(
            _failure(
                SqlCategory.METRIC,
                "metric_missing",
                f"SQL 未按指标口径输出指标：{', '.join(missing)}。",
                SqlStage.METRIC,
                strategy="metric_refresh",
            )
        )


def validate_sql_static(
    sql: str,
    *,
    engine: Literal["structured", "rag"],
    context: QueryContext | None = None,
    config: SqlGovernanceConfig | None = None,
) -> SqlValidationResult:
    """Validate syntax, safety, object whitelists, and plan metrics."""
    config = config or app_config.sql
    hash = sql_hash(sql)
    plan_hash = _plan_hash(context)
    try:
        statements = parse(sql, read="mysql")
    except ParseError as error:
        raise SqlGovernanceError(
            _failure(
                SqlCategory.SYNTAX,
                "sql_parse_error",
                "生成的 SQL 无法解析。",
                SqlStage.PARSE,
                strategy="syntax_repair",
            )
        ) from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise SqlGovernanceError(
            _failure(
                SqlCategory.SECURITY,
                "only_single_select",
                "仅支持单条只读分析查询。",
                SqlStage.SECURITY,
            )
        )
    statement = statements[0]
    _check_ast(statement, engine=engine, config=config, original_sql=sql)
    _validate_metric_contract(statement, context)
    return SqlValidationResult(
        engine=engine,
        sql_hash=hash,
        plan_hash=plan_hash,
        passed=True,
        checks=[
            "ast",
            "read_only",
            "table_whitelist",
            "column_whitelist",
            "function_whitelist",
            "join_condition",
            "metric_contract",
        ],
    )


def explain_estimate_from_rows(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    estimated_rows = 0
    full_scans: list[str] = []
    for row in rows:
        try:
            raw_rows = int(float(row.get("rows") or 0))
        except (TypeError, ValueError):
            raw_rows = 0
        estimated_rows += raw_rows
        if str(row.get("type") or "").upper() == "ALL":
            full_scans.append(str(row.get("table") or "unknown"))
    cost = row.get("query_cost") if rows else None
    return {
        "estimated_rows": estimated_rows,
        "full_scans": full_scans,
        "query_cost": float(cost) if isinstance(cost, (int, float)) else None,
        "plan": rows,
    }


def cost_failure(
    estimate: dict[str, Any] | None,
    config: SqlGovernanceConfig | None = None,
) -> SqlFailure | None:
    if not estimate:
        return None
    config = config or app_config.sql
    rows = int(estimate.get("estimated_rows") or 0)
    if rows <= config.max_estimated_rows:
        return None
    return _failure(
        SqlCategory.PERFORMANCE,
        "estimated_rows_exceeded",
        f"查询预计扫描 {rows} 行，超过上限 {config.max_estimated_rows}。",
        SqlStage.EXPLAIN,
        strategy="performance_repair",
    )


def repair_guidance(failure: SqlFailure) -> str:
    return {
        SqlCategory.SYNTAX: "只修复语法、别名和聚合写法，保持查询计划与业务条件不变。",
        SqlCategory.SCHEMA: "只能使用上下文中真实的表和字段，不要编造字段。",
        SqlCategory.JOIN: "使用 join_relationships 中的主外键关系，不要新增任意 JOIN。",
        SqlCategory.GRAIN: "修正重复聚合或粒度混合，先按正确粒度预聚合，不能删除维度。",
        SqlCategory.METRIC: "严格使用指标定义，不能替换指标、使用 NULL 或常量占位。",
        SqlCategory.PLAN: "保留 query_plan 中的指标、时间、维度、筛选、排序和条数。",
        SqlCategory.PERFORMANCE: "只进行保持相同语义的优化，不能删除筛选条件或缩短时间范围。",
        SqlCategory.SECURITY: "安全违规不能修复，也不能切换引擎绕过限制。",
    }.get(failure.category, "只修复当前错误，不改变业务查询计划。")


def plan_hash(context: QueryContext | None) -> str:
    return _plan_hash(context)
