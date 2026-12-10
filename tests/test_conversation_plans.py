from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase

from sqlalchemy import create_engine, text
from sqlalchemy.dialects import mysql

from app.agent.query_context import QueryContext, QueryDelta, resolve_query
from app.datasets.olist import (
    ORDER_FINANCIALS,
    customers,
    metadata,
    order_items,
    orders,
    products,
    sellers,
)
from app.repositories.mysql.dw.olist_query import compile_query


class ConversationPlanTests(TestCase):
    def setUp(self):
        self.previous = QueryContext.model_validate(
            {
                "metrics": ["gmv"],
                "period": {"start": "2018-01-01", "end": "2018-07-01"},
                "group_by": ["month"],
            }
        )
        self.as_of = date(2026, 12, 10)

    def resolve(self, payload, context):
        return resolve_query(QueryDelta.model_validate(payload), context, self.as_of)

    def test_region_change_and_clear_preserve_time_metrics_and_grouping(self):
        refined = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_states", "values": ["SP"]}],
            },
            self.previous,
        )
        self.assertEqual(refined.status, "ready")
        self.assertEqual(refined.context.customer_states, ("SP",))
        self.assertEqual(refined.context.period, self.previous.period)
        self.assertEqual(refined.context.metrics, self.previous.metrics)
        self.assertEqual(refined.context.group_by, self.previous.group_by)
        cleared = self.resolve(
            {"intent": "refine", "changes": [{"op": "clear_states"}]},
            refined.context,
        )
        self.assertEqual(cleared.context, self.previous)

    def test_clarification_draft_keeps_requested_region(self):
        first = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_states", "values": ["SP"]}],
            },
            QueryContext(),
        )
        self.assertEqual(first.status, "clarification")
        self.assertEqual(first.context.customer_states, ("SP",))
        second = self.resolve(
            {
                "intent": "refine",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2018-01-01", "end": "2018-07-01"},
                ],
            },
            first.context,
        )
        self.assertEqual(second.status, "ready")
        self.assertEqual(second.context.customer_states, ("SP",))

    def test_state_exclusion_never_falls_back_to_all_states(self):
        remove = {
            "intent": "refine",
            "changes": [{"op": "remove_states", "values": ["SP"]}],
        }
        excluded = self.resolve(remove, self.previous).context
        self.assertEqual(excluded.state_mode, "exclude")
        self.assertIn(
            "NOT IN", str(compile_query(excluded).compile(dialect=mysql.dialect()))
        )

        legacy = QueryContext.model_validate(
            {
                **self.previous.model_dump(exclude={"state_mode"}),
                "customer_states": ["SP"],
            }
        )
        empty = self.resolve(remove, legacy).context
        self.assertEqual(empty.state_mode, "include")
        self.assertEqual(empty.customer_states, ())
        self.assertIn(
            "customer_state IN",
            str(compile_query(empty).compile(dialect=mysql.dialect())),
        )
        cleared = self.resolve(
            {"intent": "refine", "changes": [{"op": "clear_states"}]}, empty
        ).context
        self.assertEqual(cleared, self.previous)

    def test_switch_to_quarter_keeps_period_and_compiles_calendar_quarter(self):
        quarter = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_group_by", "values": ["quarter"]}],
            },
            self.previous,
        )
        self.assertEqual(quarter.context.period, self.previous.period)
        self.assertIn(
            "EXTRACT(quarter FROM",
            str(compile_query(quarter.context).compile(dialect=mysql.dialect())),
        )

    def test_relative_year_outside_snapshot_does_not_become_query_plan(self):
        result = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_relative_period", "unit": "year", "offset": 0}],
            },
            self.previous,
        )
        self.assertEqual(result.status, "outside_coverage")
        self.assertEqual(result.context.period.start, date(2026, 1, 1))

    def test_compiler_reconciles_gmv_and_order_count_at_order_grain(self):
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as connection:
                metadata.create_all(connection)
                connection.execute(
                    text(f"CREATE VIEW order_financials AS {ORDER_FINANCIALS}")
                )
                connection.execute(
                    customers.insert(),
                    [
                        {
                            "customer_id": "c",
                            "customer_unique_id": "a",
                            "customer_state": "SP",
                        },
                        {
                            "customer_id": "r",
                            "customer_unique_id": "b",
                            "customer_state": "RJ",
                        },
                    ],
                )
                connection.execute(products.insert(), {"product_id": "p"})
                connection.execute(sellers.insert(), {"seller_id": "s"})
                connection.execute(
                    orders.insert(),
                    [
                        {
                            "order_id": order,
                            "customer_id": customer,
                            "order_status": status,
                            "order_purchase_timestamp": datetime(2018, 1, 12),
                        }
                        for order, customer, status in (
                            ("delivered", "c", "delivered"),
                            ("canceled", "c", "canceled"),
                            ("other", "r", "delivered"),
                        )
                    ],
                )
                connection.execute(
                    order_items.insert(),
                    [
                        {
                            "order_id": order,
                            "order_item_id": item,
                            "product_id": "p",
                            "seller_id": "s",
                            "price": Decimal(price),
                            "freight_value": Decimal("3"),
                        }
                        for order, item, price in (
                            ("delivered", 1, "20.25"),
                            ("delivered", 2, "5.75"),
                            ("canceled", 1, "99"),
                            ("other", 1, "10"),
                        )
                    ],
                )
                plan = self.resolve(
                    {
                        "intent": "refine",
                        "changes": [
                            {"op": "add_metrics", "values": ["order_count"]},
                            {"op": "set_states", "values": ["SP"]},
                        ],
                    },
                    self.previous,
                )
                row = connection.execute(compile_query(plan.context)).mappings().one()
                self.assertEqual(row["gmv_brl"], Decimal("26.00"))
                self.assertEqual(row["order_count"], 2)
        finally:
            engine.dispose()
