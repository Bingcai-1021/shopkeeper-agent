"""Compile and execute a bounded, session-scoped analytical SELECT."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from app.agent.query_context import QueryContext
from app.core.log import logger
from app.datasets.olist import metadata
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

TABLES = frozenset(metadata.tables) | {"order_financials"}
ROW_LIMIT = 200
SCOPE_ALIAS = "_shopkeeper_customer"
SCOPED_FIELDS = {"order_purchase_timestamp", "customer_state"}
DETAIL_TABLES = {"order_items", "order_payments"}
JOIN_KEYS = {
    "customers": ("customer_id", "orders", "customer_id"),
    "order_financials": ("order_id", "orders", "order_id"),
    "order_items": ("order_id", "orders", "order_id"),
    "order_payments": ("order_id", "orders", "order_id"),
    "order_reviews": ("order_id", "orders", "order_id"),
    "products": ("product_id", "order_items", "product_id"),
    "sellers": ("seller_id", "order_items", "seller_id"),
}
FUNCTIONS = {
    "ABS",
    "AVG",
    "CAST",
    "CEIL",
    "COALESCE",
    "CONCAT",
    "COUNT",
    "DATE",
    "DATEDIFF",
    "DAY",
    "EXTRACT",
    "FLOOR",
    "IF",
    "IFNULL",
    "LOWER",
    "MAX",
    "MIN",
    "MONTH",
    "NULLIF",
    "QUARTER",
    "ROUND",
    "SUM",
    "TIMESTAMPDIFF",
    "TS_OR_DS_TO_DATE",
    "TRIM",
    "UPPER",
    "YEAR",
}


class InvalidExploration(ValueError):
    def __init__(
        self,
        message: str,
        *,
        category: str = "security",
        code: str = "invalid_sql",
    ):
        super().__init__(message)
        self.category = category
        self.code = code


class ExplorationPlanMismatch(InvalidExploration):
    def __init__(
        self,
        message: str,
        missing_outputs: tuple[str, ...] = (),
        *,
        category: str = "plan",
        code: str = "plan_mismatch",
    ):
        super().__init__(message, category=category, code=code)
        self.missing_outputs = missing_outputs


def _aliases_and_grain(
    statement: exp.Select, source: exp.Table, scoped_fields: set[str]
) -> dict[str, str]:
    aliases = {source.name.lower(): source.alias_or_name.lower()}
    for join in statement.args.get("joins", []):
        if not isinstance(join.this, exp.Table):
            raise InvalidExploration(
                "只允许直接连接已知 Olist 数据表",
                category="join",
                code="join_table_unsupported",
            )
        table, alias = join.this.name.lower(), join.this.alias_or_name.lower()
        if table not in JOIN_KEYS or table in aliases or alias in aliases.values():
            raise ExplorationPlanMismatch(
                "查询包含重复或不支持的关联表",
                category="join",
                code="join_not_allowed",
            )
        key, parent, parent_key = JOIN_KEYS[table]
        on = join.args.get("on")
        expected = {(alias, key), (aliases.get(parent), parent_key)}
        if (
            on is None
            or join.side not in ("", "LEFT")
            or join.kind not in ("", "INNER", "OUTER")
            or not any(
                isinstance(condition, exp.EQ)
                and {
                    (operand.table.lower(), operand.name.lower())
                    for operand in (condition.this, condition.expression)
                    if isinstance(operand, exp.Column)
                }
                == expected
                for condition in _conjuncts(on)
            )
        ):
            raise ExplorationPlanMismatch(
                "查询须按 Olist 的订单及维表主外键关联",
                category="join",
                code="join_invalid",
            )
        if any(
            column.name.lower() in scoped_fields for column in on.find_all(exp.Column)
        ):
            raise ExplorationPlanMismatch(
                "请由系统统一添加下单时间、买家州及结构化订单状态过滤条件",
                category="plan",
                code="scope_filter_missing",
            )
        aliases[table] = alias

    details = DETAIL_TABLES.intersection(aliases)
    if len(details) > 1:
        raise ExplorationPlanMismatch(
            "请勿同时直接连接商品明细和支付明细",
            category="grain",
            code="grain_mixed_details",
        )
    if details:
        order_level_aliases = {
            aliases.get(table)
            for table in ("orders", "order_financials", "order_reviews")
        }
        for aggregate in statement.find_all(exp.Sum, exp.Avg):
            if any(
                column.table.lower() in order_level_aliases
                or (
                    not column.table
                    and column.name.lower()
                    in {
                        "merchandise_amount",
                        "freight_amount",
                        "paid_amount",
                        "item_count",
                        "payment_count",
                        "review_score",
                        "order_delivered_customer_date",
                        "order_estimated_delivery_date",
                        "order_purchase_timestamp",
                    }
                )
                for column in aggregate.find_all(exp.Column)
            ):
                raise ExplorationPlanMismatch(
                    "请先按订单去重，再汇总订单金额、物流或评分",
                    category="grain",
                    code="grain_fanout",
                )
    return aliases


def _conjuncts(condition: exp.Expression):
    condition = condition.unnest()
    if isinstance(condition, exp.And):
        return condition.flatten()
    return (condition,)


def _projection_value(projection: exp.Expression) -> exp.Expression:
    return (
        projection.this if isinstance(projection, exp.Alias) else projection
    ).unnest()


def _check_projections(statement: exp.Select, required_outputs: tuple[str, ...]):
    placeholders = []
    projected = set()
    for projection in statement.expressions:
        value = _projection_value(projection)
        while isinstance(value, exp.Cast):
            value = value.this.unnest()
        if value.find(exp.Column, exp.Star):
            projected.add(projection.alias_or_name.casefold())
        elif value.find(exp.Null):
            placeholders.append(projection.alias_or_name)
    missing = [name for name in required_outputs if name.casefold() not in projected]
    if placeholders or missing:
        raise ExplorationPlanMismatch(
            "输出指标必须根据真实字段计算，禁止使用 NULL 占位或省略所请求的指标",
            tuple(
                dict.fromkeys(
                    required_outputs + tuple(name for name in placeholders if name)
                )
            ),
            category="metric",
            code="metric_missing",
        )


def _is_table_column(value, aliases: dict[str, str], table: str, name: str) -> bool:
    alias = aliases.get(table)
    return (
        alias is not None
        and isinstance(value, exp.Column)
        and value.name.lower() == name
        and (not value.table or value.table.lower() == alias)
    )


def _group_matches(value, dimension: str, aliases: dict[str, str]) -> bool:
    value = _projection_value(value)
    if dimension == "seller_id":
        return any(
            _is_table_column(value, aliases, table, "seller_id")
            for table in ("order_items", "sellers")
        )
    if dimension == "customer_city":
        return _is_table_column(value, aliases, "customers", "customer_city")
    if dimension == "seller_city":
        return _is_table_column(value, aliases, "sellers", "seller_city")
    if dimension == "customer_state":
        return _is_table_column(value, aliases, "customers", "customer_state")
    if dimension == "product_category":
        return _is_table_column(value, aliases, "products", "category_en")
    if dimension == "payment_type":
        return _is_table_column(value, aliases, "order_payments", "payment_type")
    if isinstance(value, exp.Extract):
        function, field = value.this.name.lower(), value.expression
    elif isinstance(value, (exp.Year, exp.Month, exp.Quarter)):
        function, field = value.sql_name().lower(), value.this
    else:
        return False
    if isinstance(field, (exp.Date, exp.TsOrDsToDate)):
        field = field.this
    return function == dimension and _is_table_column(
        field, aliases, "orders", "order_purchase_timestamp"
    )


def _check_grouping(
    statement: exp.Select, context: QueryContext, aliases: dict[str, str]
):
    dimensions = set(context.group_by)
    if context.dynamic_dimension:
        dimensions.add(context.dynamic_dimension)
    if dimensions.intersection({"month", "quarter"}):
        dimensions.add("year")
    if not dimensions:
        return
    named_outputs = {
        projection.alias.casefold(): projection
        for projection in statement.expressions
        if projection.alias
    }
    group = statement.args.get("group")
    groups = []
    if group:
        for value in group.expressions:
            if isinstance(value, exp.Column) and not value.table:
                value = named_outputs.get(value.name.casefold(), value)
            elif isinstance(value, exp.Literal) and value.is_int:
                index = int(value.this) - 1
                if 0 <= index < len(statement.expressions):
                    value = statement.expressions[index]
            groups.append(value)
    for dimension in dimensions:
        if not all(
            any(_group_matches(value, dimension, aliases) for value in values)
            for values in (statement.expressions, groups)
        ):
            raise ExplorationPlanMismatch(
                "查询未按计划中的维度分组并返回分组列",
                category="plan",
                code="grouping_mismatch",
            )


def _is_sort_metric(
    projection: exp.Expression, metric: str, aliases: dict[str, str]
) -> bool:
    value = _projection_value(projection)
    while isinstance(value, (exp.Round, exp.Coalesce)):
        value = value.this.unnest()
    if metric == "gmv" and isinstance(value, exp.Sum):
        return _is_table_column(
            value.this, aliases, "order_items", "price"
        ) or _is_table_column(
            value.this, aliases, "order_financials", "merchandise_amount"
        )
    if metric == "order_count" and isinstance(value, exp.Count):
        if isinstance(value.this, exp.Distinct) and len(value.this.expressions) == 1:
            return any(
                _is_table_column(value.this.expressions[0], aliases, table, "order_id")
                for table in (
                    "orders",
                    "order_items",
                    "order_financials",
                    "order_payments",
                    "order_reviews",
                )
            )
        return not DETAIL_TABLES.intersection(aliases) and (
            isinstance(value.this, exp.Star)
            or _is_table_column(value.this, aliases, "orders", "order_id")
        )
    if metric == "avg_review_score" and isinstance(value, exp.Avg):
        return _is_table_column(value.this, aliases, "order_reviews", "review_score")
    if isinstance(value, exp.Sum):
        detail = {
            "freight_amount": ("order_items", "freight_value"),
            "paid_amount": ("order_payments", "payment_value"),
        }.get(metric)
        return (
            detail is not None and _is_table_column(value.this, aliases, *detail)
        ) or (
            metric in {"freight_amount", "paid_amount"}
            and _is_table_column(value.this, aliases, "order_financials", metric)
        )
    return False


def _apply_ranking(
    statement: exp.Select, context: QueryContext, aliases: dict[str, str]
):
    if sort := context.sort:
        matches = [
            projection
            for projection in statement.expressions
            if _is_sort_metric(projection, sort.metric, aliases)
        ]
        if sort.by != "value" or len(matches) != 1:
            raise ExplorationPlanMismatch(
                "查询缺少能与计划中的排序指标对应的唯一输出列",
                category="plan",
                code="sort_metric_missing",
            )
        projection = matches[0]
        target = (
            exp.column(projection.alias, quoted=True)
            if projection.alias
            else _projection_value(projection).copy()
        )
        rank = exp.Ordered(
            this=target,
            desc=sort.direction == "desc",
            nulls_first=sort.direction == "asc",
        )
        group = statement.args.get("group")
        statement.order_by(
            rank, *(group.expressions if group else ()), append=False, copy=False
        )
        if context.limit is not None:
            statement.having(
                exp.not_(
                    exp.Is(
                        this=_projection_value(projection).copy(), expression=exp.Null()
                    )
                ),
                copy=False,
            )

    if (typed_limit := context.limit) is not None:
        statement.limit(min(typed_limit, ROW_LIMIT), copy=False)
        return
    limit = statement.args.get("limit")
    count = limit.expression if limit else None
    if (
        sort
        or not isinstance(count, exp.Literal)
        or not count.is_int
        or not 0 < int(count.this) <= ROW_LIMIT
    ):
        statement.limit(ROW_LIMIT + 1, copy=False)


def scope_query(
    candidate: str, context: QueryContext, *, required_outputs: tuple[str, ...] = ()
) -> str:
    try:
        statements = parse(candidate, read="mysql")
    except ParseError as error:
        raise ExplorationPlanMismatch(
            "无法解析生成的查询",
            category="syntax",
            code="syntax_error",
        ) from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise InvalidExploration("仅支持单条分析查询")
    statement = statements[0]
    if (
        any(statement.args.get(key) for key in ("with_", "into", "locks", "offset"))
        or len(list(statement.find_all(exp.Select))) != 1
        or statement.find(
            exp.Subquery,
            exp.SetOperation,
            exp.SessionParameter,
            exp.Parameter,
            exp.Placeholder,
        )
    ):
        raise InvalidExploration("该分析需要一条直接按订单聚合的查询")

    tables = list(statement.find_all(exp.Table))
    if any(
        not isinstance(table.this, exp.Identifier)
        or table.name.lower() not in TABLES
        or table.db
        or table.catalog
        or table.alias_or_name.lower() == SCOPE_ALIAS
        for table in tables
    ):
        raise InvalidExploration("查询包含不在 Olist 数仓范围内的表")
    source = statement.args.get("from_")
    if (
        source is None
        or not isinstance(source.this, exp.Table)
        or source.this.name.lower() != "orders"
        or sum(table.name.lower() == "orders" for table in tables) != 1
    ):
        raise InvalidExploration("分析查询须以单一 orders 表作为主表")
    for function in statement.find_all(exp.Func):
        name = (
            function.name.upper()
            if isinstance(function, exp.Anonymous)
            else function.sql_name()
        )
        if name not in FUNCTIONS and not isinstance(
            function, (exp.And, exp.Or, exp.Case)
        ):
            raise InvalidExploration("查询包含未支持的计算函数")
    if context.period is None:
        raise InvalidExploration(
            "查询缺少下单时间范围",
            category="plan",
            code="missing_period",
        )
    scoped_fields = (
        SCOPED_FIELDS | {"order_status"} if context.order_statuses else SCOPED_FIELDS
    )
    aliases = _aliases_and_grain(statement, source.this, scoped_fields)
    _check_projections(statement, required_outputs)
    _check_grouping(statement, context, aliases)

    where = statement.args.get("where")
    if where is not None:
        business_filters = []
        for predicate in _conjuncts(where.this):
            columns = {column.name.lower() for column in predicate.find_all(exp.Column)}
            if not columns & scoped_fields:
                business_filters.append(predicate)
            elif columns - scoped_fields:
                raise ExplorationPlanMismatch(
                    "结构化过滤必须与其他业务过滤条件分开",
                    category="plan",
                    code="scope_filter_missing",
                )
        statement.set("where", None)
        statement.where(*business_filters, copy=False)

    order_alias = source.this.alias_or_name
    purchased = exp.column("order_purchase_timestamp", table=order_alias)
    statement.where(
        exp.GTE(
            this=purchased,
            expression=exp.Literal.string(context.period.start.isoformat()),
        ),
        exp.LT(
            this=purchased.copy(),
            expression=exp.Literal.string(context.period.end.isoformat()),
        ),
        copy=False,
    )
    if context.order_statuses:
        status = exp.column("order_status", table=order_alias)
        statement.where(
            status.isin(
                *(exp.Literal.string(value) for value in context.order_statuses)
            ),
            copy=False,
        )
    if context.state_mode == "include" and not context.customer_states:
        statement.where(exp.false(), copy=False)
    elif context.customer_states:
        state = exp.column("customer_state", table=SCOPE_ALIAS)
        in_scope = state.isin(
            *(exp.Literal.string(code) for code in context.customer_states)
        )
        if context.state_mode == "exclude":
            in_scope = exp.not_(in_scope)
        region = (
            exp.select("1")
            .from_(f"customers AS {SCOPE_ALIAS}")
            .where(
                exp.column("customer_id", table=SCOPE_ALIAS).eq(
                    exp.column("customer_id", table=order_alias)
                ),
                in_scope,
            )
        )
        statement.where(exp.Exists(this=region), copy=False)
    _apply_ranking(statement, context, aliases)
    statement.set("hint", None)
    return statement.sql(dialect="mysql", comments=False).replace(
        "SELECT ", "SELECT /*+ MAX_EXECUTION_TIME(12000) */ ", 1
    )


class ScopedOlistRepository(DWMySQLRepository):
    def __init__(self, session: AsyncSession, context: QueryContext):
        super().__init__(session)
        self.context = context
        self.executed_sql = ""
        self._validated_candidate: str | None = None
        self._validated_sql: str | None = None
        self._required_outputs: tuple[str, ...] = ()

    @property
    def validated_sql(self) -> str | None:
        return self._validated_sql

    async def validate(self, sql: str):
        self._validated_candidate = self._validated_sql = None
        try:
            guarded = scope_query(
                sql, self.context, required_outputs=self._required_outputs
            )
        except ExplorationPlanMismatch as error:
            self._required_outputs = error.missing_outputs or self._required_outputs
            raise
        logger.info("RAG 校验 SQL：{}", guarded)
        estimate = await super().validate(guarded)
        self._validated_candidate = sql
        self._validated_sql = guarded
        return estimate

    async def run(self, sql: str) -> list[dict]:
        if self._validated_candidate != sql or self._validated_sql is None:
            await self.validate(sql)
        self.executed_sql = self._validated_sql
        from app.services.sql_execution_service import SqlExecutionService

        result = await SqlExecutionService().execute_read_only(
            self.session,
            lambda: self.session.execute(text(self.executed_sql)),
        )
        return [dict(row) for row in result.mappings()]
