from datetime import date
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.context_manager import ContextManager
from app.agent.conversation_graph import conversation_graph
from app.agent.query_context import (
    QueryContext,
    QueryDelta,
    resolve_query,
)
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationRepository,
)


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class ContextManagerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        self.repository = ConversationRepository(self.sessions)
        self.manager = ContextManager(self.repository, None)
        self.owner = "owner"
        self.conversation = await self.repository.create(self.owner)

    async def finish(self, claimed, outcome, **kwargs):
        return await self.repository.finish(
            self.conversation,
            self.owner,
            claimed.turn_id,
            outcome,
            **kwargs,
        )

    async def save_preference(self, key="time_grain", scope="gmv", value="month"):
        claimed = await self.repository.claim(
            self.conversation,
            self.owner,
            str(uuid4()),
            (await self.repository.history(self.conversation, self.owner))[
                "revision"
            ],
            "以后默认按月统计。",
        )
        await self.finish(
            claimed,
            {
                "status": "notice",
                "action": "preference",
                "message": "已保存默认时间粒度。",
            },
            preference_change={
                "operation": "set",
                "key": key,
                "metric_scope": scope,
                "value": value,
                "all_scopes": False,
            },
        )

    async def claim(self, question):
        revision = (await self.repository.history(self.conversation, self.owner))[
            "revision"
        ]
        return await self.repository.claim(
            self.conversation, self.owner, str(uuid4()), revision, question
        )

    async def test_new_plan_gets_compatible_default_and_explicit_group_clear_wins(
        self,
    ):
        await self.save_preference()
        claimed = await self.claim("查询2017年销售额。")
        intent = await self.manager.build_intent_context(claimed, "查询2017年销售额。")
        self.assertEqual(
            [(item.key, item.metric_scope, item.value) for item in intent.preferences],
            [("time_grain", "gmv", "month")],
        )
        delta = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2017-01-01", "end": "2018-01-01"},
                ],
            }
        )
        task = await self.manager.build_task_context(intent, delta)
        self.assertIn("time_grain", task.applied_preferences)
        resolved = resolve_query(task.delta, task.previous, date(2026, 12, 18))
        self.assertEqual(resolved.context.group_by, ("month",))

        explicit_clear = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2017-01-01", "end": "2018-01-01"},
                    {"op": "set_group_by", "values": []},
                ],
            }
        )
        task = await self.manager.build_task_context(intent, explicit_clear)
        self.assertNotIn("time_grain", task.applied_preferences)
        resolved = resolve_query(task.delta, task.previous, date(2026, 12, 18))
        self.assertEqual(resolved.context.group_by, ())

    async def test_graph_applies_preference_to_a_new_plan_before_resolution(self):
        await self.save_preference()
        claimed = await self.claim("查询2017年销售额。")
        delta = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["gmv"]},
                    {"op": "set_period", "start": "2017-01-01", "end": "2018-01-01"},
                ],
            }
        )
        with patch(
            "app.agent.conversation_graph.run_plan",
            new=AsyncMock(return_value=([], {})),
        ):
            state = await conversation_graph.ainvoke(
                {
                    "query": "查询2017年销售额。",
                    "previous": claimed.context,
                    "is_pending": claimed.is_pending,
                    "as_of": date(2026, 12, 18),
                },
                context={
                    "resolver": lambda *args: _return(delta),
                    "warehouse": None,
                    "load_result": None,
                    "context_manager": self.manager,
                    "turn": claimed,
                },
            )
        self.assertEqual(state["outcome"]["context"]["group_by"], ["month"])
        self.assertEqual(state["outcome"]["applied_preferences"], ["time_grain"])

    async def test_scoped_default_does_not_leak_to_another_metric(self):
        await self.save_preference()
        claimed = await self.claim("查询2017年订单数量。")
        intent = await self.manager.build_intent_context(claimed, "查询2017年订单数量。")
        delta = QueryDelta.model_validate(
            {
                "intent": "new_topic",
                "changes": [
                    {"op": "set_metrics", "values": ["order_count"]},
                    {"op": "set_period", "start": "2017-01-01", "end": "2018-01-01"},
                ],
            }
        )
        task = await self.manager.build_task_context(intent, delta)
        self.assertNotIn("time_grain", task.applied_preferences)
        resolved = resolve_query(task.delta, task.previous, date(2026, 12, 18))
        self.assertEqual(resolved.context.group_by, ())

    async def test_preference_is_shared_across_owned_sessions_but_not_other_owners(
        self,
    ):
        await self.save_preference()
        other_conversation = await self.repository.create(self.owner)
        claimed = await self.repository.claim(
            other_conversation, self.owner, str(uuid4()), 0, "查询2017年销售额。"
        )
        intent = await self.manager.build_intent_context(claimed, "查询2017年销售额。")
        self.assertEqual(len(intent.preferences), 1)

        foreign = await self.repository.create("foreign-owner")
        claimed = await self.repository.claim(
            foreign, "foreign-owner", str(uuid4()), 0, "查询2017年销售额。"
        )
        intent = await self.manager.build_intent_context(claimed, "查询2017年销售额。")
        self.assertEqual(intent.preferences, [])

    async def test_default_language_updates_the_single_active_metric_scope(self):
        claimed = await self.claim("查询2017年销售额。")
        await self.finish(
            claimed,
            {
                "status": "ok",
                "context": QueryContext(metrics=("gmv",)).model_dump(mode="json"),
                "result_id": str(uuid4()),
                "data": [],
            },
        )
        claimed = await self.claim("以后默认按季度统计。")
        intent = await self.manager.build_intent_context(claimed, "以后默认按季度统计。")
        delta = QueryDelta.model_validate(
            {
                "intent": "preference",
                "changes": [],
                "preference": {
                    "operation": "set",
                    "key": "time_grain",
                    "value": "quarter",
                },
            }
        )
        task = await self.manager.build_task_context(intent, delta)
        self.assertEqual(
            task.delta.preference.metric_scope, "gmv"
        )
        self.assertEqual(task.delta.preference.value, "quarter")

    async def test_business_description_recovers_early_result_by_scoped_history(self):
        context = QueryContext.model_validate(
            {
                "metrics": ["freight_amount"],
                "group_by": ["product_category"],
                "period": {"start": "2017-01-01", "end": "2018-01-01"},
            }
        )
        result_id = str(uuid4())
        claimed = await self.claim("查询2017年按商品品类统计的运费。")
        await self.finish(
            claimed,
            {
                "status": "ok",
                "context": context.model_dump(mode="json"),
                "result_id": result_id,
                "data": [{"product_category": "bed_bath_table", "freight_brl": "1.00"}],
            },
        )
        claimed = await self.claim("查询各月订单数量。")
        await self.finish(
            claimed,
            {
                "status": "ok",
                "context": QueryContext(
                    metrics=("order_count",), group_by=("month",)
                ).model_dump(mode="json"),
                "result_id": str(uuid4()),
                "data": [],
            },
        )

        next_turn = await self.claim(
            "把之前2017年按商品品类统计的运费结果找出来。"
        )
        intent = await self.manager.build_intent_context(
            next_turn, "把之前2017年按商品品类统计的运费结果找出来。"
        )
        self.assertEqual(intent.history_match.result_id, UUID(result_id))
        delta = QueryDelta.model_validate(
            {"intent": "reference", "changes": [], "reference": None}
        )
        task = await self.manager.build_task_context(intent, delta)
        self.assertEqual(task.delta.reference.result_id, UUID(result_id))

    async def test_success_and_clarification_plans_stay_separate(self):
        context = QueryContext(metrics=("gmv",), group_by=("month",))
        claimed = await self.claim("monthly sales")
        await self.finish(
            claimed,
            {
                "status": "ok",
                "context": context.model_dump(mode="json"),
                "result_id": str(uuid4()),
                "data": [],
            },
        )
        clarification = QueryContext(metrics=("order_count",))
        claimed = await self.claim("订单数")
        await self.finish(
            claimed,
            {
                "status": "clarification",
                "context": clarification.model_dump(mode="json"),
                "message": "请补充日期。",
            },
        )
        pending = await self.claim("2018年")
        intent = await self.manager.build_intent_context(pending, "2018年")
        self.assertEqual(intent.active_plan.metrics, ("gmv",))
        self.assertEqual(intent.pending_plan.metrics, ("order_count",))
        self.assertTrue(intent.awaiting_clarification)
        task = await self.manager.build_task_context(
            intent, QueryDelta.model_validate({"intent": "refine", "changes": []})
        )
        self.assertEqual(task.previous.metrics, ("order_count",))


class PreferenceControlTests(IsolatedAsyncioTestCase):
    async def test_control_node_returns_typed_memory_change_without_sql(self):
        delta = QueryDelta.model_validate(
            {
                "intent": "preference",
                "changes": [],
                "preference": {
                    "operation": "set",
                    "key": "time_grain",
                    "metric_scope": "gmv",
                    "value": "month",
                },
            }
        )
        state = await conversation_graph.ainvoke(
            {
                "query": "以后分析销售额时默认按月统计。",
                "previous": QueryContext(),
                "is_pending": False,
                "as_of": date(2026, 12, 18),
            },
            context={
                "resolver": lambda *args: _return(delta),
                "warehouse": None,
                "load_result": None,
            },
        )
        self.assertEqual(state["outcome"]["status"], "notice")
        self.assertEqual(state["outcome"]["action"], "preference")
        self.assertEqual(state["preference_change"]["key"], "time_grain")
        self.assertEqual(state["preference_change"]["metric_scope"], "gmv")
        self.assertNotIn("sql", state["outcome"])


async def _return(value):
    return value
