from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.query_context import QueryContext, ResultOrdinal
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationConflict,
    ConversationNotFound,
    ConversationRepository,
)


@skipUnless(find_spec("aiosqlite"), "requires SQLite test driver")
class ContextMemoryStoreTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        self.repository = ConversationRepository(self.sessions)
        self.conversation = await self.repository.create("owner")

    async def save(self, question, outcome, **kwargs):
        revision = (await self.repository.history(self.conversation, "owner"))[
            "revision"
        ]
        claimed = await self.repository.claim(
            self.conversation, "owner", str(uuid4()), revision, question
        )
        await self.repository.finish(
            self.conversation, "owner", claimed.turn_id, outcome, **kwargs
        )
        return claimed

    async def test_memory_projection_preserves_ordinal_and_excludes_raw_rows(self):
        context = QueryContext(metrics=("gmv",), group_by=("month",))
        outcome = {
            "status": "ok",
            "context": context.model_dump(mode="json"),
            "result_id": str(uuid4()),
            "data": [{"gmv_brl": "1234.56"}],
        }
        first = await self.save("monthly sales", outcome, topic_id="first")
        await self.save("error", {"status": "error"})
        await self.save("replay", {**outcome, "action": "reference"})
        second = await self.save(
            "second result", {**outcome, "result_id": str(uuid4())}, topic_id="second"
        )
        entries = await self.repository.memory_entries(self.conversation, "owner")
        self.assertEqual([entry["ordinal"] for entry in entries], [1, None, 1, 2])
        self.assertEqual(entries[0]["row_count"], 1)
        self.assertEqual(entries[0]["topic_id"], "first")
        self.assertEqual(second.active_plan, context)
        self.assertTrue(all("data" not in entry for entry in entries))
        self.assertEqual(
            await self.repository.query_result(self.conversation, "owner", "first"),
            outcome,
        )
        self.assertEqual(
            (
                await self.repository.query_result(
                    self.conversation, "owner", ResultOrdinal(ordinal=2)
                )
            )["result_id"],
            entries[-1]["result_id"],
        )
        self.assertEqual(entries[-1]["position"], 4)
        self.assertEqual(
            [
                entry["turn_id"]
                for entry in await self.repository.memory_entries(
                    self.conversation, "owner", before_position=2
                )
            ],
            [first.turn_id],
        )
        with self.assertRaises(ConversationNotFound):
            await self.repository.memory_entries(self.conversation, "other")

    async def test_legacy_projection_can_be_rebuilt_and_embeddings_saved(self):
        from app.repositories.mysql.meta.memory_repository import MemoryEntry

        old = await self.save(
            "sales", {"status": "ok", "context": {}, "result_id": str(uuid4())}
        )
        async with self.sessions.begin() as session:
            await session.execute(
                delete(MemoryEntry).where(MemoryEntry.turn_id == old.turn_id)
            )
        entries = await self.repository.memory_entries(self.conversation, "owner")
        self.assertEqual(entries[0]["ordinal"], 1)
        await self.repository.save_embedding(
            self.conversation, "owner", old.turn_id, [1.0, 0.0], "test"
        )
        entries = await self.repository.memory_entries(self.conversation, "owner")
        self.assertEqual(entries[0]["embedding"], [1.0, 0.0])
        self.assertEqual(entries[0]["embedding_model"], "test")
        other = await self.repository.create("owner")
        with self.assertRaises(ConversationNotFound):
            await self.repository.save_embedding(
                other, "owner", old.turn_id, [0.0, 1.0], "test"
            )

    async def test_preference_effect_is_atomic_with_completion_and_idempotent(self):
        outcome = {"status": "notice", "action": "preference"}
        effect = {
            "operation": "set",
            "key": "time_grain",
            "metric_scope": "gmv",
            "value": "month",
            "all_scopes": False,
        }
        claimed = await self.save("remember", outcome, preference_change=effect)
        preferences = await self.repository.get_preferences("owner")
        self.assertEqual(preferences[0]["value"], "month")
        self.assertEqual(preferences[0]["source_turn_id"], claimed.turn_id)
        self.assertEqual(await self.repository.get_preferences("other"), [])
        with self.assertRaises(ConversationConflict):
            await self.repository.finish(
                self.conversation,
                "owner",
                claimed.turn_id,
                outcome,
                preference_change={**effect, "value": "quarter"},
            )
        self.assertEqual(
            (await self.repository.get_preferences("owner"))[0]["value"], "month"
        )
        await self.save(
            "update", outcome, preference_change={**effect, "value": "quarter"}
        )
        self.assertEqual(
            (await self.repository.get_preferences("owner"))[0]["value"], "quarter"
        )
        await self.save(
            "forget",
            {"status": "notice", "action": "forget"},
            preference_change={**effect, "operation": "forget", "value": None},
        )
        self.assertEqual(await self.repository.get_preferences("owner"), [])

    async def test_summary_watermark_never_moves_backwards(self):
        topic = "topic"
        await self.save("first", {"status": "notice"}, topic_id=topic)
        await self.save("second", {"status": "notice"}, topic_id=topic)
        newest = {"covered_through_position": 2, "summary": "newest"}
        await self.repository.save_summary(self.conversation, "owner", topic, newest)
        await self.repository.save_summary(
            self.conversation,
            "owner",
            topic,
            {"covered_through_position": 1, "summary": "old"},
        )
        self.assertEqual(
            await self.repository.load_summary(self.conversation, "owner", topic),
            newest,
        )
        with self.assertRaises(ConversationNotFound):
            await self.repository.load_summary(self.conversation, "other", topic)

    async def test_forget_all_scopes_across_owned_conversations(self):
        effect = {
            "operation": "set",
            "key": "time_grain",
            "metric_scope": "gmv",
            "value": "month",
        }
        await self.save(
            "remember",
            {"status": "notice", "action": "preference"},
            preference_change=effect,
        )
        new_conversation = await self.repository.create("owner")
        claimed = await self.repository.claim(
            new_conversation, "owner", "new", 0, "set global"
        )
        await self.repository.finish(
            new_conversation,
            "owner",
            claimed.turn_id,
            {"status": "notice", "action": "preference"},
            preference_change={**effect, "metric_scope": None, "value": "quarter"},
        )
        self.assertEqual(len(await self.repository.get_preferences("owner")), 2)
        await self.save(
            "forget everything",
            {"status": "notice", "action": "forget"},
            preference_change={**effect, "operation": "forget", "all_scopes": True},
        )
        self.assertEqual(await self.repository.get_preferences("owner"), [])

    async def test_claim_keeps_success_and_pending_as_separate_sources(self):
        success = QueryContext(metrics=("gmv",), group_by=("month",))
        pending = QueryContext(metrics=("order_count",))
        await self.save(
            "sales",
            {
                "status": "ok",
                "context": success.model_dump(mode="json"),
                "result_id": str(uuid4()),
            },
            topic_id="old",
        )
        await self.save(
            "number?",
            {"status": "clarification", "context": pending.model_dump(mode="json")},
            topic_id="new",
        )
        claimed = await self.repository.claim(
            self.conversation, "owner", "another", 2, "2017"
        )
        self.assertEqual(claimed.active_plan, success)
        self.assertEqual(claimed.pending_plan, pending)
        self.assertEqual(claimed.context, pending)
        self.assertEqual(claimed.topic_id, "new")
        self.assertEqual(claimed.position, 3)
