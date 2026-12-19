from datetime import date
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.query_context import DateRange, QueryContext, QueryDelta, resolve_query
from app.agent.turn_actions import compare_rows, replay_result
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationNotFound,
    ConversationRepository,
)


class ConversationIntentTests(TestCase):
    def setUp(self):
        self.context = QueryContext.model_validate(
            {
                "metrics": ["gmv", "order_count"],
                "period": {"start": "2018-01-01", "end": "2018-07-01"},
                "group_by": ["month"],
                "customer_states": ["SP"],
            }
        )
        self.as_of = date(2026, 12, 10)

    def test_yoy_preserves_conditions_and_validates_both_periods(self):
        result = resolve_query(QueryDelta(intent="compare"), self.context, self.as_of)
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.comparison_period.start, date(2017, 1, 1))
        self.assertEqual(result.comparison_period.end, date(2017, 7, 1))
        self.assertEqual(result.context.customer_states, ("SP",))
        self.assertEqual(result.context.group_by, ("month",))
        self.assertEqual(result.context.metrics, ("gmv", "order_count"))

        earlier = self.context.model_copy(update={"period": result.comparison_period})
        outside = resolve_query(QueryDelta(intent="compare"), earlier, self.as_of)
        self.assertEqual(outside.status, "outside_coverage")

    def test_refine_keeps_yoy_and_explicit_clear_restores_single_period(self):
        compared = resolve_query(QueryDelta(intent="compare"), self.context, self.as_of)
        refined = resolve_query(
            QueryDelta.model_validate(
                {
                    "intent": "refine",
                    "changes": [{"op": "set_states", "values": ["RJ"]}],
                }
            ),
            compared.context,
            self.as_of,
        )
        self.assertEqual(refined.comparison_period.start, date(2017, 1, 1))
        self.assertEqual(refined.context.customer_states, ("RJ",))

        cleared = resolve_query(
            QueryDelta.model_validate(
                {"intent": "refine", "changes": [{"op": "clear_comparison"}]}
            ),
            refined.context,
            self.as_of,
        )
        self.assertIsNone(cleared.comparison_period)
        self.assertEqual(cleared.context.customer_states, ("RJ",))

    def test_comparison_aligns_months_and_keeps_zero_baseline_undefined(self):
        result = compare_rows(
            self.context,
            [
                {"month": "2018-01", "gmv_brl": "12.30", "order_count": 4},
                {"month": "2018-02", "gmv_brl": "2.00", "order_count": 1},
            ],
            [{"month": "2017-01", "gmv_brl": "10.00", "order_count": 2}],
        )
        self.assertEqual([row["month"] for row in result], ["2018-01", "2018-02"])
        self.assertEqual(result[0]["gmv_brl_change"], "2.30")
        self.assertEqual(result[0]["gmv_brl_yoy_pct"], "23.00")
        self.assertEqual(result[0]["order_count_previous"], 2)
        self.assertIsNone(result[1]["gmv_brl_yoy_pct"])
        self.assertEqual(result[1]["order_count_change"], 1)

    def test_visualization_reuses_saved_result_without_changing_context(self):
        source = {
            "status": "ok",
            "result_id": "historical-result",
            "context": self.context.model_dump(mode="json"),
            "data": [{"month": "2018-01", "gmv_brl": "12.30", "order_count": 4}],
        }
        chart = replay_result("visualize", source)
        self.assertEqual(chart["status"], "notice")
        self.assertEqual(chart["result_id"], "historical-result")
        self.assertEqual(chart["data"], source["data"])
        self.assertEqual(chart["chart"]["x"], "month")
        self.assertEqual(chart["chart"]["series"][0]["key"], "gmv_brl")
        self.assertEqual(replay_result("reference", source)["status"], "ok")
        self.assertEqual(replay_result("visualize", None)["status"], "notice")

    def test_yoy_aligns_matching_quarters(self):
        context = self.context.model_copy(
            update={"group_by": ("quarter",), "metrics": ("gmv",)}
        )
        compared = compare_rows(
            context,
            [{"quarter": "2018-Q1", "gmv_brl": "20.00"}],
            [{"quarter": "2017-Q1", "gmv_brl": "10.00"}],
        )
        self.assertEqual(len(compared), 1)
        self.assertEqual(compared[0]["gmv_brl_yoy_pct"], "100.00")

    def test_period_over_period_aligns_previous_month_and_quarter(self):
        for group, start, end, baseline_start, label, prior_label in (
            ("month", "2018-08-01", "2018-09-01", "2018-07-01", "2018-08", "2018-07"),
            ("quarter", "2017-10-01", "2018-01-01", "2017-07-01", "2017-Q4", "2017-Q3"),
        ):
            with self.subTest(group=group):
                context = QueryContext(
                    metrics=("gmv",),
                    group_by=(group,),
                    comparison="previous_period",
                    period=DateRange(start=start, end=end),
                )
                self.assertEqual(
                    compare_rows(
                        context,
                        [{group: label, "gmv_brl": "20.00"}],
                        [{group: prior_label, "gmv_brl": "10.00"}],
                        DateRange(start=baseline_start, end=start),
                    ),
                    [
                        {
                            group: label,
                            "gmv_brl": "20.00",
                            "gmv_brl_previous": "10.00",
                            "gmv_brl_change": "10.00",
                            "gmv_brl_pop_pct": "100.00",
                        }
                    ],
                )


class ConversationRouterTests(IsolatedAsyncioTestCase):
    async def test_clipped_execution_preserves_request_and_aligns_follow_up_comparison(
        self,
    ):
        with patch.dict(
            "os.environ",
            {"LLM_API_KEY": "offline-test", "SHOPKEEPER_MYSQL_PASSWORD": "mysql-test"},
        ):
            from app.agent.conversation_graph import conversation_graph

        context = QueryContext.model_validate(
            {
                "metrics": ["gmv"],
                "period": {"start": "2018-01-01", "end": "2019-01-01"},
                "group_by": ["customer_state"],
            }
        )
        run = AsyncMock(
            return_value=([{"customer_state": "SP", "gmv_brl": "100.00"}], {})
        )

        async def invoke(delta, previous):
            return (
                await conversation_graph.ainvoke(
                    {
                        "query": "question",
                        "previous": previous,
                        "is_pending": False,
                        "as_of": date(2026, 12, 10),
                    },
                    context={
                        "resolver": AsyncMock(return_value=delta),
                        "warehouse": None,
                        "load_result": None,
                    },
                )
            )["outcome"]

        with patch("app.agent.conversation_graph.run_plan", run):
            result = await invoke(QueryDelta(intent="refine"), context)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["context"]["period"]["end"], "2019-01-01")
            self.assertEqual(
                result["time_coverage"]["effective_period"]["end"], "2018-10-18"
            )
            self.assertEqual(run.await_args.args[1].period.end, date(2018, 10, 18))
            restored = QueryContext.model_validate(
                replay_result("reference", result)["context"]
            )
            compared = await invoke(QueryDelta(intent="compare"), restored)
            self.assertEqual(compared["status"], "ok")
            self.assertEqual(compared["comparison_period"]["end"], "2017-10-18")
            self.assertIn("共同覆盖", compared["message"])
            self.assertEqual(run.await_count, 3)

    async def test_chat_and_capabilities_use_recent_context_without_executing_sql(self):
        from app.agent.conversation_graph import conversation_graph

        previous = QueryContext(
            metrics=("freight_amount",), group_by=("customer_state",)
        )
        history = [{"question": "刚才在分析运费", "status": "ok"}]
        responder = AsyncMock(return_value="可以解释刚才的运费统计口径。")
        with patch(
            "app.agent.conversation_graph.run_plan", new_callable=AsyncMock
        ) as run:
            for intent in ("chat", "capabilities"):
                with self.subTest(intent=intent):
                    state = await conversation_graph.ainvoke(
                        {
                            "query": "接着聊聊刚才的分析",
                            "previous": previous,
                            "is_pending": False,
                            "as_of": date(2026, 12, 10),
                            "recent": history,
                        },
                        context={
                            "resolver": AsyncMock(
                                return_value=QueryDelta(intent=intent)
                            ),
                            "warehouse": None,
                            "load_result": None,
                            "respond": responder,
                        },
                    )
                    self.assertEqual(state["outcome"]["action"], intent)
                    self.assertEqual(state["outcome"]["status"], "notice")
                    self.assertNotIn("context", state["outcome"])
                    responder.assert_awaited_with(
                        "接着聊聊刚才的分析", previous, history, intent
                    )
            run.assert_not_called()

    async def test_exploration_also_uses_the_intersection_for_an_empty_result(self):
        from app.agent.conversation_graph import conversation_graph

        context = QueryContext.model_validate(
            {
                "period": {"start": "2016-01-01", "end": "2017-01-01"},
                "exploration": "category sales",
            }
        )
        explore = AsyncMock(return_value=([], {}))
        state = await conversation_graph.ainvoke(
            {
                "query": "question",
                "previous": context,
                "is_pending": False,
                "as_of": date(2026, 12, 10),
            },
            context={
                "resolver": AsyncMock(return_value=QueryDelta(intent="refine")),
                "warehouse": None,
                "load_result": None,
                "explore": explore,
            },
        )
        outcome = state["outcome"]
        self.assertEqual(outcome["status"], "empty")
        self.assertIn("数据不完整", outcome["message"])
        self.assertEqual(outcome["context"]["period"]["start"], "2016-01-01")
        self.assertEqual(explore.await_args.args[0].period.start, date(2016, 9, 4))

    async def test_invalid_model_output_retries_and_does_not_create_a_draft(self):
        with patch.dict(
            "os.environ",
            {
                "LLM_API_KEY": "offline-test",
                "SHOPKEEPER_MYSQL_PASSWORD": "mysql-test",
            },
        ):
            from app.agent.conversation_graph import conversation_graph

        async def invalid(*args):
            return QueryDelta.model_validate_json('{"intent":"bad"}')

        resolver = AsyncMock(side_effect=invalid)
        result = await conversation_graph.ainvoke(
            {
                "query": "question",
                "previous": QueryContext(),
                "is_pending": False,
                "as_of": date(2026, 12, 10),
            },
            context={"resolver": resolver, "warehouse": None, "load_result": None},
        )
        self.assertEqual(resolver.await_count, 2)
        self.assertEqual(result["outcome"]["status"], "error")
        self.assertEqual(result["outcome"]["error_code"], "invalid_intent_output")


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class ConversationResultTests(IsolatedAsyncioTestCase):
    async def test_reset_releases_both_anchors_and_keeps_owned_history(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        repository = ConversationRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        conversation = await repository.create("owner")

        async def save(revision, label, outcome):
            claimed = await repository.claim(
                conversation, "owner", label, revision, label
            )
            await repository.finish(conversation, "owner", claimed.turn_id, outcome)
            return claimed

        context = QueryContext(metrics=("gmv",)).model_dump(mode="json")
        result = {"status": "ok", "result_id": "saved", "context": context}
        await save(0, "query", result)
        await save(1, "clarify", {"status": "clarification", "context": context})
        self.assertEqual(
            await repository.query_result(conversation, "owner", "latest"), result
        )
        self.assertTrue(
            (await save(2, "reset", {"status": "notice", "action": "reset"})).is_pending
        )
        self.assertIsNone(
            await repository.query_result(conversation, "owner", "latest")
        )
        self.assertEqual(
            await repository.query_result(conversation, "owner", "first"), result
        )
        with self.assertRaises(ConversationNotFound):
            await repository.query_result(conversation, "another-owner", "first")

        claimed = await repository.claim(conversation, "owner", "new", 3, "new")
        self.assertFalse(claimed.is_pending)
        self.assertEqual(claimed.context, QueryContext())

    async def test_failed_query_keeps_last_success_and_history(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        repository = ConversationRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        conversation = await repository.create("owner")
        success = {
            "status": "ok",
            "result_id": "saved-result",
            "context": QueryContext(metrics=("gmv",)).model_dump(mode="json"),
        }
        for revision, label, outcome in (
            (0, "query", success),
            (1, "failed", {"status": "error", "error_code": "sql_metric_error"}),
        ):
            claimed = await repository.claim(
                conversation, "owner", label, revision, label
            )
            await repository.finish(
                conversation, "owner", claimed.turn_id, outcome
            )

        self.assertEqual(
            await repository.query_result(conversation, "owner", "latest"),
            success,
        )
        next_turn = await repository.claim(
            conversation, "owner", "next", 2, "只看圣保罗州"
        )
        self.assertEqual(next_turn.context.metrics, ("gmv",))
        self.assertFalse(next_turn.is_pending)

    async def test_numbered_query_excludes_replays_and_lookup_stays_in_conversation(
        self,
    ):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        repository = ConversationRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        conversation = await repository.create("owner")
        other = await repository.create("owner")
        first = {
            "status": "ok",
            "result_id": "01111111-1111-4111-8111-111111111111",
            "context": {},
        }
        second = {
            "status": "ok",
            "result_id": "02222222-2222-4222-8222-222222222222",
            "context": {},
        }
        for revision, outcome in enumerate(
            (first, {"status": "error"}, {**first, "action": "reference"}, second)
        ):
            label = f"question {revision}"
            claimed = await repository.claim(
                conversation, "owner", label, revision, label
            )
            await repository.finish(conversation, "owner", claimed.turn_id, outcome)

        from app.agent.query_context import ResultById, ResultOrdinal

        self.assertEqual(
            await repository.query_result(
                conversation, "owner", ResultOrdinal(ordinal=2)
            ),
            second,
        )
        self.assertEqual(
            await repository.query_result(
                conversation, "owner", ResultById(result_id=first["result_id"])
            ),
            first,
        )
        self.assertIsNone(
            await repository.query_result(
                other, "owner", ResultById(result_id=first["result_id"])
            )
        )
        recent = await repository.recent_context(conversation, "owner")
        self.assertEqual(recent[-1]["result_id"], second["result_id"])
        self.assertNotIn("data", recent[-1])
