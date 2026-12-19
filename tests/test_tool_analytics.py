from datetime import date
from unittest import TestCase

from pydantic import ValidationError

from app.agent.query_context import DateRange, QueryContext, QueryDelta, resolve_query
from app.agent.turn_actions import compare_rows, replay_result, summarize_result


class ToolAnalyticsTests(TestCase):
    def test_explicit_two_period_comparison_uses_requested_baseline(self):
        previous = QueryContext(
            period=DateRange(start=date(2018, 5, 1), end=date(2018, 6, 1)),
            metrics=("gmv",),
            group_by=("customer_state",),
        )
        delta = QueryDelta.model_validate(
            {
                "intent": "compare",
                "comparison": "custom",
                "custom_baseline": {"start": "2017-03-01", "end": "2017-04-01"},
            }
        )
        resolved = resolve_query(delta, previous, date(2018, 6, 1))
        self.assertEqual(resolved.status, "ready")
        self.assertEqual(resolved.comparison_period.start, date(2017, 3, 1))
        rows = compare_rows(
            resolved.context,
            [{"customer_state": "SP", "gmv_brl": "150"}],
            [{"customer_state": "SP", "gmv_brl": "100"}],
            resolved.comparison_period,
        )
        self.assertEqual(rows[0]["gmv_brl_custom_pct"], "50.00")
        cleared = resolve_query(
            QueryDelta.model_validate(
                {"intent": "refine", "changes": [{"op": "clear_comparison"}]}
            ),
            resolved.context,
            date(2018, 6, 1),
        )
        self.assertIsNone(cleared.context.custom_baseline)

    def test_custom_unequal_comparison_is_absolute_only_and_series_needs_alignment(
        self,
    ):
        context = QueryContext(
            period=DateRange(start=date(2018, 5, 1), end=date(2018, 6, 1)),
            metrics=("gmv",),
        )
        delta = QueryDelta.model_validate(
            {
                "intent": "compare",
                "comparison": "custom",
                "custom_baseline": {"start": "2017-04-01", "end": "2017-05-01"},
            }
        )
        resolved = resolve_query(delta, context, date(2018, 6, 1))
        self.assertEqual(resolved.status, "ready")
        rows = compare_rows(
            resolved.context,
            [{"gmv_brl": "150"}],
            [{"gmv_brl": "100"}],
            resolved.comparison_period,
        )
        self.assertEqual(rows[0]["gmv_brl_change"], "50.00")
        self.assertIsNone(rows[0]["gmv_brl_custom_pct"])
        timeline = resolve_query(
            delta, context.model_copy(update={"group_by": ("month",)}), date(2018, 6, 1)
        )
        self.assertEqual(timeline.status, "clarification")

    def source(
        self,
        metrics=("gmv", "order_count"),
        *,
        group_by=("customer_state",),
        limit=None,
        truncated=False,
    ):
        return {
            "context": QueryContext(
                period=DateRange(start=date(2018, 1, 1), end=date(2018, 6, 1)),
                metrics=metrics,
                group_by=group_by,
                limit=limit,
            ).model_dump(mode="json"),
            "time_coverage": {"status": "full"},
            "result_id": "test-result",
            "truncated": truncated,
            "data": [
                {
                    group_by[0]: "SP",
                    "gmv_brl": "20.10",
                    "order_count": 3,
                    "aov_brl": "3",
                },
                {
                    group_by[0]: "RJ",
                    "gmv_brl": "80.30",
                    "order_count": 4,
                    "aov_brl": "10",
                },
            ],
        }

    def test_sum_and_share_use_selected_additive_metric_and_complete_rows(self):
        source = self.source()
        result = summarize_result(source, "sum", metric="gmv")
        self.assertEqual(result["derived"]["value"], "100.40")
        share = summarize_result(source, "share", metric="gmv", share_value="SP")
        self.assertEqual(share["derived"]["value"], "20.02")
        all_shares = summarize_result(source, "share", metric="gmv")
        self.assertEqual(len(all_shares["derived"]["shares"]), 2)
        self.assertNotIn(
            "derived", summarize_result(self.source(limit=2), "sum", metric="gmv")
        )
        self.assertNotIn(
            "derived",
            summarize_result(self.source(truncated=True), "share", metric="gmv"),
        )
        self.assertNotIn(
            "derived", summarize_result(self.source(metrics=("aov",)), "sum")
        )
        self.assertNotIn(
            "derived",
            summarize_result(
                self.source(group_by=("product_category",)), "sum", metric="order_count"
            ),
        )

    def test_bar_chart_from_categorical_saved_result(self):
        chart = replay_result("visualize", self.source(), chart_type="bar")
        self.assertEqual(chart["chart"]["x"], "customer_state")
        self.assertEqual(chart["chart"]["type"], "bar")
        self.assertNotIn(
            "chart", replay_result("visualize", self.source(), chart_type="line")
        )

    def test_post_actions_are_typed_and_unique(self):
        delta = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "post_actions": [
                    {"op": "statistics", "statistic": "sum", "metric": "gmv"},
                    {"op": "chart", "chart_type": "bar"},
                    {"op": "export", "format": "csv"},
                ],
            }
        )
        self.assertEqual(
            [item.op for item in delta.post_actions], ["statistics", "chart", "export"]
        )
        with self.assertRaises(ValidationError):
            QueryDelta.model_validate(
                {"intent": "chat", "post_actions": [{"op": "export", "format": "json"}]}
            )
        with self.assertRaises(ValidationError):
            QueryDelta.model_validate(
                {
                    "intent": "reference",
                    "post_actions": [{"op": "chart"}, {"op": "chart"}],
                }
            )
        export = QueryDelta.model_validate(
            {"intent": "export", "export_format": "csv", "reference": "first"}
        )
        self.assertEqual(export.export_format, "csv")
