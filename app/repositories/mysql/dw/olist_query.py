"""Compile known Olist measures and dimensions to a parameterized SELECT."""

from sqlalchemy import (
    Date,
    Integer,
    Numeric,
    String,
    and_,
    case,
    column,
    extract,
    func,
    literal_column,
    select,
    table,
)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from app.agent.olist_catalog import METRICS
from app.agent.query_context import QueryContext
from app.datasets.olist import (
    customers,
    order_items,
    order_payments,
    order_reviews,
    orders,
    products,
    sellers,
)

order_financials = table(
    "order_financials",
    column("order_id", String(32)),
    column("merchandise_amount", Numeric(18, 2)),
    column("freight_amount", Numeric(18, 2)),
    column("paid_amount", Numeric(18, 2)),
    column("item_count", Integer),
)


class DeliverySeconds(FunctionElement):
    type = Numeric()
    inherit_cache = True


class WeekStart(FunctionElement):
    type = Date()
    inherit_cache = True


@compiles(WeekStart)
def mysql_week_start(element, compiler, **kwargs):
    value = compiler.process(next(iter(element.clauses)), **kwargs)
    return f"DATE_SUB(DATE({value}), INTERVAL WEEKDAY({value}) DAY)"


@compiles(WeekStart, "sqlite")
def sqlite_week_start(element, compiler, **kwargs):
    return compiler.process(
        func.date(next(iter(element.clauses)), "weekday 0", "-6 days"), **kwargs
    )


@compiles(DeliverySeconds)
def mysql_delivery_seconds(element, compiler, **kwargs):
    purchased, delivered = list(element.clauses)
    return compiler.process(
        func.timestampdiff(literal_column("SECOND"), purchased, delivered),
        **kwargs,
    )


@compiles(DeliverySeconds, "sqlite")
def sqlite_delivery_seconds(element, compiler, **kwargs):
    purchased, delivered = list(element.clauses)
    return compiler.process(
        (func.julianday(delivered) - func.julianday(purchased)) * 86400, **kwargs
    )


def state_filter(column, context):
    if context.state_mode == "include":
        return column.in_(context.customer_states)
    return column.not_in(context.customer_states)


def sliced_financials(context):
    group_columns = []
    predicates = []
    source = order_items
    if "product_category" in context.group_by or context.product_categories:
        source = source.join(
            products, order_items.c.product_id == products.c.product_id
        )
        if "product_category" in context.group_by:
            group_columns.append(products.c.category_en.label("product_category"))
        if context.product_categories:
            predicates.append(products.c.category_en.in_(context.product_categories))
    if "seller_state" in context.group_by or (
        context.state_role == "seller" and context.state_mode
    ):
        source = source.join(sellers, order_items.c.seller_id == sellers.c.seller_id)
        if "seller_state" in context.group_by:
            group_columns.append(sellers.c.seller_state)
        if context.state_role == "seller" and context.state_mode:
            predicates.append(state_filter(sellers.c.seller_state, context))
    return (
        select(
            order_items.c.order_id,
            *group_columns,
            func.sum(order_items.c.price).label("merchandise_amount"),
            func.sum(order_items.c.freight_value).label("freight_amount"),
            func.count().label("item_count"),
        )
        .select_from(source)
        .where(*predicates)
        .group_by(order_items.c.order_id, *group_columns)
        .subquery("sliced_orders")
    )


def payment_financials(by_type, payment_types):
    groups = [order_payments.c.payment_type] if by_type else []
    statement = select(
        order_payments.c.order_id,
        *groups,
        func.sum(order_payments.c.payment_value).label("paid_amount"),
    )
    if payment_types:
        statement = statement.where(order_payments.c.payment_type.in_(payment_types))
    return statement.group_by(order_payments.c.order_id, *groups).subquery(
        "payment_orders"
    )


def metric_value(definition, financials, delivered):
    actual = orders.c.order_delivered_customer_date
    estimated = orders.c.order_estimated_delivery_date
    match definition.aggregate:
        case "count":
            return func.count(orders.c.order_id)
        case "payment_count":
            return func.count(financials.c.order_id)
        case "sum":
            return func.coalesce(func.sum(financials.c[definition.source]), 0)
        case "delivered_sum":
            return func.coalesce(
                func.sum(case((delivered, financials.c[definition.source]), else_=0)), 0
            )
        case "delivered_average":
            return func.avg(case((delivered, financials.c[definition.source])))
        case "delivery_days":
            valid = and_(delivered, actual >= orders.c.order_purchase_timestamp)
            return (
                func.avg(
                    case(
                        (
                            valid,
                            DeliverySeconds(orders.c.order_purchase_timestamp, actual),
                        )
                    )
                )
                / 86400
            )
        case "late_rate":
            valid = and_(delivered, actual.is_not(None), estimated.is_not(None))
            late = case((func.date(actual) > func.date(estimated), 100), else_=0)
            return func.avg(case((valid, late)))
        case "review_score":
            return func.avg(order_reviews.c.review_score)
        case _:
            raise ValueError(f"未配置统计方法 {definition.aggregate}")


def compile_query(context: QueryContext):
    if not context.metrics or not context.period:
        raise ValueError("查询必须包含指标和时间范围")

    order_date = orders.c.order_purchase_timestamp
    source = orders
    predicates = [
        order_date >= context.period.start,
        order_date < context.period.end,
    ]
    groups = []
    delivered = orders.c.order_status == "delivered"
    definitions = [METRICS[key] for key in context.metrics]
    by_payment_type = "payment_type" in context.group_by
    on_items = bool(
        {"product_category", "seller_state"} & set(context.group_by)
        or context.product_categories
        or (context.state_role == "seller" and context.state_mode)
    )
    paid = None
    if by_payment_type or context.payment_types or "payment_orders" in context.metrics:
        paid = payment_financials(by_payment_type, context.payment_types)
        source = source.join(
            paid,
            orders.c.order_id == paid.c.order_id,
            isouter=not (by_payment_type or context.payment_types),
        )
    if on_items:
        financials = sliced_financials(context)
        source = source.join(financials, orders.c.order_id == financials.c.order_id)
    else:
        financials = order_financials
        if any(
            definition.source and (key != "paid_amount" or paid is None)
            for key, definition in zip(context.metrics, definitions, strict=True)
        ):
            source = source.join(financials, orders.c.order_id == financials.c.order_id)
    if context.review_score_lt is not None or any(
        definition.aggregate == "review_score" for definition in definitions
    ):
        source = source.outerjoin(
            order_reviews, orders.c.order_id == order_reviews.c.order_id
        )

    buyer_scope = context.state_role == "customer" and context.state_mode
    if buyer_scope or "customer_state" in context.group_by:
        source = source.join(customers, orders.c.customer_id == customers.c.customer_id)
    if buyer_scope:
        predicates.append(state_filter(customers.c.customer_state, context))
    if context.review_score_lt is not None:
        predicates.append(order_reviews.c.review_score < context.review_score_lt)
    if context.order_statuses:
        predicates.append(orders.c.order_status.in_(context.order_statuses))
    if all(
        definition.aggregate in ("delivered_sum", "delivered_average")
        for definition in definitions
    ):
        predicates.append(delivered)

    for dimension in context.group_by:
        if dimension == "day":
            groups.append(func.date(order_date).label("day"))
        elif dimension == "week":
            groups.append(WeekStart(order_date).label("week"))
        elif dimension in ("month", "quarter"):
            groups.extend(
                (
                    extract("year", order_date).label("year"),
                    extract(dimension, order_date).label(dimension),
                )
            )
        elif dimension == "customer_state":
            groups.append(customers.c.customer_state)
        elif dimension == "payment_type":
            groups.append(paid.c.payment_type)
        elif dimension in ("product_category", "seller_state"):
            groups.append(financials.c[dimension])

    measures = {
        key: metric_value(
            definition,
            paid
            if paid is not None and key in ("paid_amount", "payment_orders")
            else financials,
            delivered,
        ).label(definition.column)
        for key, definition in zip(context.metrics, definitions, strict=True)
    }
    statement = (
        select(*groups, *measures.values(), func.count().label("_matches"))
        .select_from(source)
        .where(and_(*predicates))
        .group_by(*groups)
        .prefix_with("/*+ MAX_EXECUTION_TIME(12000) */", dialect="mysql")
    )
    if not context.comparison and context.sort:
        measure = measures[context.sort.metric]
        if context.limit is not None:
            statement = statement.having(measure.is_not(None))
        statement = statement.order_by(
            measure.is_(None),
            measure.asc() if context.sort.direction == "asc" else measure.desc(),
        )
    statement = statement.order_by(*groups)
    if not context.comparison and context.limit is not None:
        statement = statement.limit(context.limit)
    return statement
