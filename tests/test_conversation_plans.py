from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase

from sqlalchemy import create_engine, text
from sqlalchemy.dialects import mysql

from app.agent.query_context import DateRange, QueryContext, QueryDelta, resolve_query
from app.datasets.olist import (
    ORDER_FINANCIALS,
    customers,
    metadata,
    order_items,
    order_payments,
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

    def test_payment_filter_refines_preserves_and_clears_query_context(self):
        previous = self.previous.model_copy(
            update={"metrics": ("paid_amount",), "group_by": ("month", "payment_type")}
        )
        refined = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_payment_types", "values": ["credit_card"]}],
            },
            previous,
        )
        self.assertEqual(refined.status, "ready")
        self.assertEqual(refined.changed, ("payment_types",))
        self.assertEqual(
            refined.context,
            previous.model_copy(update={"payment_types": ("credit_card",)}),
        )
        cleared = self.resolve(
            {
                "intent": "refine",
                "changes": [{"op": "set_payment_types", "values": []}],
            },
            refined.context,
        )
        self.assertEqual(cleared.context, previous)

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

    def test_four_date_coverage_cases_use_exclusive_end_boundaries(self):
        cases = (
            (None, None, "unspecified", "clarification", None),
            ("2016-09-04", "2018-10-18", "full", "ready", ("2016-09-04", "2018-10-18")),
            (
                "2018-01-01",
                "2019-01-01",
                "partial",
                "ready",
                ("2018-01-01", "2018-10-18"),
            ),
            (
                "2016-01-01",
                "2017-01-01",
                "partial",
                "ready",
                ("2016-09-04", "2017-01-01"),
            ),
            (
                "2016-01-01",
                "2020-01-01",
                "partial",
                "ready",
                ("2016-09-04", "2018-10-18"),
            ),
            ("2016-01-01", "2016-09-04", "none", "outside_coverage", None),
            ("2018-10-18", "2018-11-01", "none", "outside_coverage", None),
        )
        for start, end, coverage, status, effective in cases:
            with self.subTest(start=start, end=end):
                requested = DateRange(start=start, end=end) if start else None
                previous = self.previous.model_copy(update={"period": requested})
                plan = resolve_query(QueryDelta(intent="refine"), previous, self.as_of)
                self.assertEqual(plan.status, status)
                self.assertEqual(plan.time_coverage.status, coverage)
                self.assertEqual(plan.context.period, requested)
                self.assertEqual(plan.time_coverage.requested_period, requested)
                self.assertEqual(
                    plan.time_coverage.effective_period,
                    DateRange(start=effective[0], end=effective[1])
                    if effective
                    else None,
                )

    def test_yoy_uses_the_same_calendar_window_in_both_periods(self):
        cases = (
            (
                "2018-01-01",
                "2019-01-01",
                ("2018-01-01", "2018-10-18"),
                ("2017-01-01", "2017-10-18"),
            ),
            (
                "2017-09-01",
                "2017-10-01",
                ("2017-09-04", "2017-10-01"),
                ("2016-09-04", "2016-10-01"),
            ),
            ("2017-01-01", "2017-02-01", None, None),
        )
        for start, end, current, baseline in cases:
            with self.subTest(start=start):
                context = self.previous.model_copy(
                    update={"period": DateRange(start=start, end=end)}
                )
                plan = resolve_query(QueryDelta(intent="compare"), context, self.as_of)
                if current:
                    self.assertEqual(plan.status, "ready")
                    self.assertEqual(
                        plan.time_coverage.effective_period,
                        DateRange(start=current[0], end=current[1]),
                    )
                    self.assertEqual(
                        plan.comparison_period,
                        DateRange(start=baseline[0], end=baseline[1]),
                    )
                    self.assertEqual(plan.context.period, context.period)
                else:
                    self.assertEqual(plan.status, "outside_coverage")
                    self.assertEqual(plan.comparison_coverage.status, "none")
                    self.assertIsNone(plan.comparison_period)

    def test_period_over_period_rejects_different_lengths_and_accepts_equal_months(
        self,
    ):
        delta = QueryDelta(intent="compare", comparison="previous_period")
        for start, end, status in (
            ("2018-02-01", "2018-03-01", "clarification"),
            ("2018-08-01", "2018-09-01", "ready"),
        ):
            with self.subTest(start=start):
                context = self.previous.model_copy(
                    update={"period": DateRange(start=start, end=end)}
                )
                plan = resolve_query(delta, context, self.as_of)
                self.assertEqual(plan.status, status)
                self.assertEqual(plan.time_coverage.status, "full")
                self.assertEqual(plan.comparison_coverage.status, "full")
                if status == "ready":
                    self.assertEqual(plan.comparison_period.start, date(2018, 7, 1))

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
                connection.execute(
                    order_payments.insert(),
                    [
                        {
                            "order_id": order,
                            "payment_sequential": seq,
                            "payment_type": method,
                            "payment_value": Decimal(value),
                        }
                        for order, seq, method, value in (
                            ("delivered", 1, "credit_card", "25"),
                            ("delivered", 2, "credit_card", "15"),
                            ("delivered", 3, "voucher", "60"),
                            ("other", 1, "debit_card", "50"),
                        )
                    ],
                )
                for group_by in (("month",), ("payment_type",)):
                    with self.subTest(group_by=group_by):
                        filtered = self.resolve(
                            {
                                "intent": "refine",
                                "changes": [
                                    {
                                        "op": "set_payment_types",
                                        "values": ["credit_card"],
                                    },
                                ],
                            },
                            self.previous.model_copy(
                                update={
                                    "metrics": (
                                        "paid_amount",
                                        "payment_orders",
                                        "order_count",
                                    ),
                                    "group_by": group_by,
                                }
                            ),
                        )
                        self.assertEqual(filtered.status, "ready")
                        row = (
                            connection.execute(compile_query(filtered.context))
                            .mappings()
                            .one()
                        )
                        self.assertEqual(row["paid_brl"], Decimal("40"))
                        self.assertEqual(row["payment_orders"], 1)
                        self.assertEqual(row["order_count"], 1)
                        if group_by == ("payment_type",):
                            self.assertEqual(row["payment_type"], "credit_card")

                matching_gmv = self.previous.model_copy(
                    update={"payment_types": ("credit_card",)}
                )
                row = connection.execute(compile_query(matching_gmv)).mappings().one()
                self.assertEqual(row["gmv_brl"], Decimal("26.00"))
        finally:
            engine.dispose()
