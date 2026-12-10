from datetime import date
from unittest import TestCase

from sqlalchemy.dialects import mysql

from app.agent.query_context import (
    QueryContext,
    QueryDelta,
    normalize_delta,
    resolve_query,
)
from app.agent.turn_actions import compare_rows, rank_rows
from app.repositories.mysql.dw.olist_query import compile_query


class RankedQueryTests(TestCase):
    def setUp(self):
        self.previous = QueryContext.model_validate(
            {
                "metrics": ["avg_delivery_days"],
                "period": {"start": "2018-01-01", "end": "2019-01-01"},
                "group_by": ["customer_state"],
            }
        )

    def test_compound_ranking_is_preserved_and_compiled(self):
        delta = QueryDelta.model_validate(
            {
                "intent": "refine",
                "changes": [
                    {
                        "op": "set_order_by",
                        "metric": "avg_delivery_days",
                        "direction": "desc",
                    },
                    {"op": "set_limit", "value": 5},
                ],
            }
        )
        plan = resolve_query(delta, self.previous, date(2026, 12, 10))
        compiled = compile_query(plan.context).compile(dialect=mysql.dialect())
        self.assertIn("avg_delivery_days DESC", str(compiled))
        self.assertIn("LIMIT", str(compiled))
        self.assertIn(5, compiled.params.values())
        self.assertEqual(plan.context.group_by, ("customer_state",))

    def test_period_over_period_rank_uses_complete_sets_and_preserves_missing_averages(
        self,
    ):
        delta = QueryDelta.model_validate(
            {
                "intent": "compare",
                "changes": [
                    {
                        "op": "set_order_by",
                        "metric": "avg_delivery_days",
                        "direction": "desc",
                        "by": "change",
                    },
                    {"op": "set_limit", "value": 1},
                ],
            }
        )
        plan = resolve_query(delta, self.previous, date(2026, 12, 10))
        self.assertEqual(plan.status, "ready")
        self.assertEqual(plan.time_coverage.effective_period.end, date(2018, 10, 18))
        self.assertEqual(plan.comparison_period.end, date(2017, 10, 18))
        current = [
            {"customer_state": "SP", "avg_delivery_days": "10.00"},
            {"customer_state": "RJ", "avg_delivery_days": "9.00"},
            {"customer_state": "AC", "avg_delivery_days": "40.00"},
        ]
        prior = [
            {"customer_state": "SP", "avg_delivery_days": 0},
            {"customer_state": "RJ", "avg_delivery_days": 1},
        ]
        rows = compare_rows(plan.context, current, prior, plan.comparison_period)
        self.assertEqual(
            next(row for row in rows if row["customer_state"] == "AC")[
                "avg_delivery_days_change"
            ],
            None,
        )
        self.assertEqual(
            next(row for row in rows if row["customer_state"] == "SP")[
                "avg_delivery_days_yoy_pct"
            ],
            None,
        )
        self.assertEqual(rank_rows(plan.context, rows)[0]["customer_state"], "SP")
        unrestricted = compile_query(plan.context).compile(dialect=mysql.dialect())
        self.assertNotIn("LIMIT", str(unrestricted))

    def test_named_detail_grain_is_distinguished_from_seller_state(self):
        candidate = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2018-01-01", "end": "2018-07-01"},
                    {"op": "set_group_by", "values": ["seller_state"]},
                    {"op": "set_limit", "value": 5},
                ],
            }
        )
        seller_rank = normalize_delta("按商品销售额列出前十个卖家", candidate)
        plan = resolve_query(seller_rank, self.previous, date(2026, 12, 10))
        self.assertEqual(seller_rank.intent, "explore")
        self.assertEqual(plan.context.dynamic_dimension, "seller_id")
        self.assertEqual(plan.context.group_by, ())
        self.assertEqual(plan.context.limit, 5)
        self.assertEqual(normalize_delta("各卖家所在州的销售额", candidate), candidate)

    def test_missing_time_on_a_new_topic_is_a_fresh_clarification(self):
        incomplete = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["order_count"]},
                ],
            }
        )
        effective = normalize_delta("新查询订单量", incomplete)
        plan = resolve_query(effective, self.previous, date(2026, 12, 10))
        self.assertEqual(effective.intent, "clarify")
        self.assertEqual(plan.context.metrics, ("order_count",))
        self.assertIsNone(plan.context.period)
