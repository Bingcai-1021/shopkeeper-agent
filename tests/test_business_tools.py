from datetime import date
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app.agent.query_context import QueryContext, QueryDelta


class BusinessToolsTests(IsolatedAsyncioTestCase):
    async def test_query_statistics_and_export_reuse_one_warehouse_execution(self):
        from app.agent.conversation_graph import conversation_graph

        delta = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2018-01-01", "end": "2018-03-01"},
                    {"op": "set_group_by", "values": ["month"]},
                ],
                "post_actions": [
                    {"op": "statistics", "statistic": "mean"},
                    {"op": "export", "format": "csv"},
                ],
            }
        )
        run = AsyncMock(
            return_value=(
                [
                    {"month": "2018-01", "gmv_brl": Decimal("10")},
                    {"month": "2018-02", "gmv_brl": Decimal("30")},
                ],
                {"engine": "structured", "sql": "SELECT test"},
            )
        )
        with patch("app.agent.conversation_graph.run_plan", run):
            result = await conversation_graph.ainvoke(
                {
                    "query": "查每月销售额，算平均值并导出",
                    "previous": QueryContext(),
                    "is_pending": False,
                    "as_of": date(2026, 12, 18),
                },
                context={
                    "resolver": AsyncMock(return_value=delta),
                    "warehouse": None,
                    "load_result": AsyncMock(),
                },
            )
        outcome = result["outcome"]
        self.assertEqual(outcome["status"], "ok")
        run.assert_awaited_once()
        self.assertEqual(outcome["derived"]["value"], "20.00")
        self.assertEqual(outcome["export"]["result_id"], outcome["result_id"])
        self.assertEqual(
            [step["tool"] for step in outcome["tool_trace"]],
            ["query_data", "calculate_statistics", "export_data"],
        )

    async def test_knowledge_uses_registered_tool_without_warehouse(self):
        from app.agent.conversation_graph import conversation_graph

        with patch(
            "app.agent.conversation_graph.run_plan", new_callable=AsyncMock
        ) as run:
            result = await conversation_graph.ainvoke(
                {
                    "query": "GMV 如何计算？",
                    "previous": QueryContext(),
                    "is_pending": False,
                    "as_of": date(2026, 12, 18),
                },
                context={
                    "resolver": AsyncMock(return_value=QueryDelta(intent="knowledge")),
                    "warehouse": None,
                    "load_result": AsyncMock(),
                },
            )
        run.assert_not_called()
        self.assertEqual(
            result["outcome"]["tool_trace"][0]["tool"], "get_metric_definition"
        )
        self.assertIn("不含运费", result["outcome"]["message"])

    async def test_custom_comparison_and_history_export(self):
        from app.agent.conversation_graph import conversation_graph

        compare = QueryDelta.model_validate(
            {
                "intent": "compare",
                "start_new": True,
                "comparison": "custom",
                "custom_baseline": {"start": "2017-03-01", "end": "2017-04-01"},
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2018-05-01", "end": "2018-06-01"},
                ],
            }
        )
        run = AsyncMock(
            side_effect=[
                ([{"gmv_brl": Decimal("150")}], {"engine": "structured"}),
                ([{"gmv_brl": Decimal("100")}], {"engine": "structured"}),
            ]
        )
        state = {
            "query": "比较两个指定月份的销售额",
            "previous": QueryContext(),
            "is_pending": False,
            "as_of": date(2026, 12, 18),
        }
        with patch("app.agent.conversation_graph.run_plan", run):
            result = await conversation_graph.ainvoke(
                state,
                context={
                    "resolver": AsyncMock(return_value=compare),
                    "warehouse": None,
                    "load_result": AsyncMock(),
                },
            )
            outcome = result["outcome"]
            self.assertEqual(outcome["status"], "ok")
            self.assertEqual(outcome["data"][0]["gmv_brl_custom_pct"], "50.00")
            self.assertEqual(run.await_count, 2)
            self.assertEqual(outcome["tool_trace"][0]["tool"], "compare_data")
            export = await conversation_graph.ainvoke(
                {**state, "query": "导出刚才的JSON结果"},
                context={
                    "resolver": AsyncMock(
                        return_value=QueryDelta(intent="export", export_format="json")
                    ),
                    "warehouse": None,
                    "load_result": AsyncMock(return_value=outcome),
                },
            )
            self.assertEqual(run.await_count, 2)
        exported = export["outcome"]
        self.assertEqual(exported["export"]["format"], "json")
        self.assertEqual(exported["result_id"], outcome["result_id"])
        self.assertEqual(
            [item["tool"] for item in exported["tool_trace"]],
            ["retrieve_history", "export_data"],
        )
