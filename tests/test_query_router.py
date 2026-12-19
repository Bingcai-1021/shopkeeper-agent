from datetime import date
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from app.agent.query_context import DateRange, QueryContext, QueryDelta, resolve_query


class QueryRouterTests(TestCase):
    def test_standard_and_dynamic_routes_are_determined_from_validated_plans(self):
        from app.agent.query_router import QueryRouter

        router = QueryRouter()
        base = QueryContext(
            metrics=("gmv",),
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)),
        )
        regular = QueryDelta(intent="refine")
        plan = resolve_query(regular, base, date(2026, 12, 18))
        self.assertEqual(router.select_query(regular, plan).target, "structured")
        dynamic = QueryDelta(
            intent="explore", task="按卖家ID统计销售额", dynamic_dimension="seller_id"
        )
        plan = resolve_query(dynamic, base, date(2026, 12, 18))
        self.assertEqual(router.select_query(dynamic, plan).target, "rag")
        bad = plan.model_copy(
            update={
                "context": plan.context.model_copy(
                    update={"payment_types": ("credit_card",)}
                )
            }
        )
        decision = router.select_query(dynamic, bad)
        self.assertEqual(decision.target, "unsupported")
        self.assertFalse(decision.requires_warehouse)

    def test_missing_conditions_and_knowledge(self):
        from app.agent.knowledge_answer import answer_knowledge
        from app.agent.query_router import QueryRouter

        router = QueryRouter()
        delta = QueryDelta(intent="clarify")
        plan = resolve_query(delta, QueryContext(), date(2026, 12, 18))
        decision = router.select_query(delta, plan)
        self.assertEqual(decision.target, "clarification")
        self.assertIn("period", decision.missing_fields)
        answer = answer_knowledge("GMV 是怎么计算的？")
        self.assertIn("已送达", answer["message"])
        self.assertIn("不含运费", answer["message"])


class RoutingGraphTests(IsolatedAsyncioTestCase):
    async def test_knowledge_does_not_call_chat_or_warehouse(self):
        from app.agent.conversation_graph import conversation_graph

        responder = AsyncMock()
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
                    "resolver": AsyncMock(
                        return_value=QueryDelta(intent="capabilities")
                    ),
                    "warehouse": None,
                    "load_result": AsyncMock(),
                    "respond": responder,
                },
            )
        self.assertEqual(result["outcome"]["route"]["target"], "knowledge")
        self.assertIn("已送达", result["outcome"]["message"])
        run.assert_not_called()
        responder.assert_not_called()

    async def test_result_calculation_identifies_truncated_scope(self):
        from app.agent.turn_actions import summarize_result

        source = {
            "result_id": "r",
            "context": QueryContext(
                metrics=("gmv",), group_by=("customer_state",), limit=1
            ).model_dump(mode="json"),
            "data": [{"customer_state": "SP", "gmv_brl": "100"}],
        }
        result = summarize_result(source, "mean")
        self.assertIn("限量", result["message"])
        self.assertEqual(result["derived"]["value"], "100.00")

    async def test_exact_definition_and_reset_skip_model(self):
        from app.agent.conversation_graph import interpret_query

        with patch(
            "app.agent.conversation_graph.invoke_model", new_callable=AsyncMock
        ) as invoke:
            for question, expected in (
                ("GMV 如何计算？", "knowledge"),
                ("重新开始查询。", "reset"),
                ("你好", "chat"),
            ):
                delta = await interpret_query(
                    question, QueryContext(), False, date(2026, 12, 18)
                )
                self.assertEqual(delta.intent, expected)
            invoke.assert_not_called()

    async def test_contextual_definition_preserves_explanation_action(self):
        from types import SimpleNamespace

        from app.agent.conversation_graph import interpret_query
        from app.agent.query_router import QueryRouter

        previous = QueryContext(metrics=("avg_delivery_days",))
        with patch(
            "app.agent.conversation_graph.invoke_model",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(content='{"intent":"knowledge","changes":[]}'),
        ):
            delta = await interpret_query(
                "解释刚才平均配送时长的计算口径",
                previous,
                False,
                date(2026, 12, 19),
            )
        self.assertEqual(delta.intent, "capabilities")
        self.assertEqual(
            QueryRouter().select_task(delta, "解释刚才平均配送时长的计算口径").target,
            "knowledge",
        )

    async def test_database_failure_has_route_and_does_not_switch_to_rag(self):
        from sqlalchemy.exc import OperationalError

        from app.agent.conversation_graph import conversation_graph

        plan = QueryContext(
            metrics=("gmv",),
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)),
        )
        explore = AsyncMock()
        with patch(
            "app.agent.conversation_graph.run_plan",
            new_callable=AsyncMock,
            side_effect=OperationalError(
                "SELECT", {}, Exception(2003, "connection refused")
            ),
        ):
            result = await conversation_graph.ainvoke(
                {
                    "query": "继续查询",
                    "previous": plan,
                    "is_pending": False,
                    "as_of": date(2026, 12, 18),
                },
                context={
                    "resolver": AsyncMock(return_value=QueryDelta(intent="refine")),
                    "warehouse": None,
                    "load_result": AsyncMock(),
                    "explore": explore,
                },
            )
        self.assertEqual(result["outcome"]["error_code"], "warehouse_unavailable")
        self.assertEqual(result["outcome"]["route"]["target"], "structured")
        explore.assert_not_called()
