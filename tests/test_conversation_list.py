from datetime import datetime
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationRepository,
)


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class ConversationListTests(IsolatedAsyncioTestCase):
    async def test_lists_owned_conversations_by_activity_with_first_question_titles(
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

        first = await repository.create("owner")
        second = await repository.create("owner")
        empty = await repository.create("owner")
        other = await repository.create("other")

        async def complete(conversation, owner, request, revision, question, day):
            with patch(
                "app.repositories.mysql.meta.conversation_repository.utc_now",
                return_value=datetime(2026, 12, day, 12),
            ):
                turn = await repository.claim(
                    conversation, owner, request, revision, question
                )
            await repository.finish(
                conversation, owner, turn.turn_id, {"status": "error"}
            )

        await complete(first, "owner", "first", 0, "Sales by month", 1)
        await complete(second, "owner", "second", 0, "Order totals", 2)
        await complete(first, "owner", "follow-up", 1, "Only SP", 3)
        await complete(other, "other", "unowned", 0, "Private question", 4)

        summaries = await repository.list_conversations("owner")
        self.assertEqual([item["id"] for item in summaries], [first, second, empty])
        self.assertEqual(
            [item["title"] for item in summaries],
            ["Sales by month", "Order totals", None],
        )
        self.assertEqual(
            summaries[0]["updated_at"].isoformat(), "2026-12-03T12:00:00+00:00"
        )
        self.assertIsNone(summaries[-1]["updated_at"])
