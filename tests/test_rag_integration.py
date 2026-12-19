"""Integration checks for hybrid routing, reviewed examples and context priority."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app.agent.context_budget import sql_prompt_context
from app.agent.nodes.hybrid_recall import choose_recall, hybrid_recall
from app.agent.nodes.recall_sql_cases import recall_sql_cases


class RagIntegrationTests(IsolatedAsyncioTestCase):
    def test_comparable_retrieval_routes(self):
        self.assertEqual(
            choose_recall({"rag_mode": "legacy"}),
            ["recall_column", "recall_metric", "recall_value"],
        )
        for mode in ("hybrid", "reranked", "cases"):
            self.assertEqual(choose_recall({"rag_mode": mode}), "hybrid_recall")
        with self.assertRaises(ValueError):
            choose_recall({"rag_mode": "unknown"})

    async def test_hybrid_node_retains_ranked_results(self):
        result = SimpleNamespace(
            columns=[], metrics=[], values=[], trace={"duration_ms": 9}, embedding=None
        )
        retrieve = AsyncMock(return_value=result)
        runtime = SimpleNamespace(context={}, stream_writer=lambda _: None)
        with patch(
            "app.agent.nodes.hybrid_recall.make_retriever",
            return_value=SimpleNamespace(retrieve=retrieve),
        ):
            update = await hybrid_recall(
                {
                    "query": "订单数",
                    "rag_mode": "hybrid",
                    "query_plan": {"metrics": ["order_count"]},
                },
                runtime,
            )
        self.assertEqual(update["retrieval_trace"], result.trace)
        retrieve.assert_awaited_once_with(
            "订单数", plan={"metrics": ["order_count"]}, keywords=None
        )

    async def test_case_reference_is_optional_and_filtered_by_current_metric(self):
        class Example:
            def __init__(self, case_id, metric):
                self.case_id = case_id
                self.metric = metric
                self.context = SimpleNamespace(metrics=[metric], group_by=[])

            def prompt_record(self):
                return {
                    "case_id": self.case_id,
                    "question": "历史问题",
                    "sql": "SELECT COUNT(order_id) FROM orders",
                    "metrics": [self.metric],
                }

        search = AsyncMock(
            return_value=[Example("other", "GMV"), Example("relevant", "ORDER_COUNT")]
        )
        runtime = SimpleNamespace(
            context={"sql_case_retriever": SimpleNamespace(search=search)}
        )
        state = {
            "query": "当前订单数",
            "query_plan": {"metrics": ["order_count"]},
            "rag_mode": "cases",
        }
        update = await recall_sql_cases(state, runtime)
        self.assertEqual(
            [item["case_id"] for item in update["sql_cases"]], ["relevant"]
        )
        self.assertEqual(
            await recall_sql_cases({**state, "rag_mode": "legacy"}, runtime), {}
        )
        search.side_effect = RuntimeError("index unavailable")
        self.assertEqual(
            (await recall_sql_cases(state, runtime))["case_trace"]["status"], "degraded"
        )

    async def test_cases_are_budgeted_below_required_schema_and_question(self):
        state = {
            "rag_mode": "cases",
            "query": "真实订单数量",
            "table_infos": [
                {
                    "name": "orders",
                    "role": "fact",
                    "description": "订单",
                    "columns": [
                        {
                            "name": "order_id",
                            "type": "varchar",
                            "role": "primary_key",
                            "description": "订单编号",
                            "examples": [],
                            "alias": [],
                        }
                    ],
                }
            ],
            "metric_infos": [],
            "db_info": {"dialect": "mysql", "version": "8"},
            "date_info": {"date": "2018-01-01"},
            "sql_cases": [
                {"case_id": "oversized", "question": "历史" * 2000, "sql": "SELECT 1"},
                {
                    "case_id": "short",
                    "question": "订单数",
                    "sql": "SELECT COUNT(order_id) FROM orders",
                },
            ],
        }
        with patch("app.agent.context_budget.app_config.rag.case_token_budget", 500):
            packed = await sql_prompt_context("generate_sql", state, None)
        self.assertEqual(packed.payload["query"], "真实订单数量")
        self.assertEqual(
            packed.payload["table_infos"][0]["columns"][0]["name"], "order_id"
        )
        self.assertEqual(
            [item["case_id"] for item in packed.payload["sql_cases"]], ["short"]
        )
