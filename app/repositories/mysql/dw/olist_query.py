"""Compile known Olist measures and dimensions to a parameterized SELECT."""

from sqlalchemy import Numeric, String, and_, case, column, extract, func, select, table

from app.agent.query_context import QueryContext
from app.datasets.olist import customers, orders

order_financials = table(
    "order_financials",
    column("order_id", String(32)),
    column("merchandise_amount", Numeric(18, 2)),
)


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
    measures = []
    delivered = orders.c.order_status == "delivered"

    if context.state_mode or "customer_state" in context.group_by:
        source = source.join(customers, orders.c.customer_id == customers.c.customer_id)
    if context.state_mode == "include":
        predicates.append(customers.c.customer_state.in_(context.customer_states))
    elif context.state_mode == "exclude":
        predicates.append(customers.c.customer_state.not_in(context.customer_states))

    for dimension in context.group_by:
        if dimension in ("month", "quarter"):
            groups.extend(
                (
                    extract("year", order_date).label("year"),
                    extract(dimension, order_date).label(dimension),
                )
            )
        elif dimension == "customer_state":
            groups.append(customers.c.customer_state)

    if "gmv" in context.metrics:
        source = source.join(
            order_financials, orders.c.order_id == order_financials.c.order_id
        )
        amount = order_financials.c.merchandise_amount
        if "order_count" in context.metrics:
            amount = case((delivered, amount), else_=0)
        else:
            predicates.append(delivered)
        measures.append(func.coalesce(func.sum(amount), 0).label("gmv_brl"))
    if "order_count" in context.metrics:
        measures.append(func.count(orders.c.order_id).label("order_count"))

    return (
        select(*groups, *measures, func.count().label("_matches"))
        .select_from(source)
        .where(and_(*predicates))
        .group_by(*groups)
        .order_by(*groups)
        .prefix_with("/*+ MAX_EXECUTION_TIME(12000) */", dialect="mysql")
    )
