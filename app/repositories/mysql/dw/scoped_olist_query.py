"""Compile and execute a bounded, session-scoped analytical SELECT."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp, parse
from sqlglot.errors import ParseError

from app.agent.query_context import QueryContext
from app.datasets.olist import metadata
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository

TABLES = frozenset(metadata.tables) | {"order_financials"}
ROW_LIMIT = 200
SCOPE_ALIAS = "_shopkeeper_customer"
SCOPED_FIELDS = {"order_purchase_timestamp", "customer_state"}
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
    pass


def scope_query(candidate: str, context: QueryContext) -> str:
    try:
        statements = parse(candidate, read="mysql")
    except ParseError as error:
        raise InvalidExploration("无法解析生成的查询") from error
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
        raise InvalidExploration("查询缺少下单时间范围")

    where = statement.args.get("where")
    if where is not None:
        condition = where.this.unnest()
        conditions = (
            condition.flatten() if isinstance(condition, exp.And) else (condition,)
        )
        business_filters = []
        for predicate in conditions:
            columns = {column.name.lower() for column in predicate.find_all(exp.Column)}
            if not columns & SCOPED_FIELDS:
                business_filters.append(predicate)
            elif columns - SCOPED_FIELDS:
                raise InvalidExploration("日期和买家州必须与其他业务过滤条件分开")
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
    limit = statement.args.get("limit")
    count = limit.expression if limit else None
    if (
        not isinstance(count, exp.Literal)
        or not count.is_int
        or int(count.this) > ROW_LIMIT
    ):
        statement.limit(ROW_LIMIT + 1, copy=False)
    statement.set("hint", None)
    return statement.sql(dialect="mysql", comments=False).replace(
        "SELECT ", "SELECT /*+ MAX_EXECUTION_TIME(12000) */ ", 1
    )


class ScopedOlistRepository(DWMySQLRepository):
    def __init__(self, session: AsyncSession, context: QueryContext):
        super().__init__(session)
        self.context = context
        self.executed_sql = ""

    async def validate(self, sql: str):
        await super().validate(scope_query(sql, self.context))

    async def run(self, sql: str) -> list[dict]:
        self.executed_sql = scope_query(sql, self.context)
        result = await self.session.execute(text(self.executed_sql))
        return [dict(row) for row in result.mappings()]
