import json
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.query_context import QueryDelta
from app.api.dependencies import get_dw_session, get_query_service
from app.api.routers.conversation_router import (
    get_conversation_repository,
    get_turn_resolver,
)
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationRepository,
)


def final_event(response):
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    return events[-1]["outcome"]


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class ContextHttpTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from main import app

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        self.app = app
        self.repository = ConversationRepository(self.sessions)
        self.originals = dict(app.dependency_overrides)

        async def sessions():
            yield None

        self.app.dependency_overrides[get_conversation_repository] = lambda: (
            self.repository
        )
        self.app.dependency_overrides[get_dw_session] = sessions
        self.app.dependency_overrides[get_query_service] = lambda: SimpleNamespace(
            embedding_client=None, explore=None
        )

        async def resolver(*args):
            question = args[0]
            if question.startswith("以后"):
                return QueryDelta.model_validate(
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
            if question.startswith("忘记"):
                return QueryDelta.model_validate(
                    {
                        "intent": "forget",
                        "changes": [],
                        "preference": {
                            "operation": "forget",
                            "key": "time_grain",
                            "all_scopes": True,
                        },
                    }
                )
            return QueryDelta.model_validate(
                {
                    "intent": "new_topic",
                    "changes": [
                        {"op": "set_metrics", "values": ["gmv"]},
                        {
                            "op": "set_period",
                            "start": "2017-01-01",
                            "end": "2018-01-01",
                        },
                    ],
                }
            )

        self.app.dependency_overrides[get_turn_resolver] = lambda: resolver
        self.client = AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        self.app.dependency_overrides.clear()
        self.app.dependency_overrides.update(self.originals)

    async def create(self):
        response = await self.client.post("/api/conversations")
        response.raise_for_status()
        return response.json()["id"]

    async def turn(self, conversation, query, revision):
        response = await self.client.post(
            f"/api/conversations/{conversation}/turns",
            json={
                "query": query,
                "client_request_id": str(uuid4()),
                "expected_revision": revision,
            },
        )
        response.raise_for_status()
        return final_event(response)

    async def test_preference_crosses_sessions_and_forget_removes_the_default(self):
        with (
            patch(
                "app.agent.context_manager.ContextManager.schedule_summary_refresh"
            ),
            patch(
                "app.agent.conversation_graph.run_plan",
                new=AsyncMock(return_value=([], {})),
            ),
        ):
            first = await self.create()
            saved = await self.turn(
                first, "以后分析销售额时默认按月统计。", 0
            )
            self.assertEqual(saved["status"], "notice")
            self.assertEqual(saved["action"], "preference")

            second = await self.create()
            applied = await self.turn(second, "查询2017年销售额。", 0)
            self.assertEqual(applied["context"]["group_by"], ["month"])

            forgotten = await self.turn(
                second, "忘记之前的默认时间粒度。", 1
            )
            self.assertEqual(forgotten["action"], "forget")

            third = await self.create()
            cleared = await self.turn(third, "查询2017年销售额。", 0)
            self.assertEqual(cleared["context"]["group_by"], [])

    async def test_preference_is_not_shared_with_a_different_owner(self):
        with (
            patch(
                "app.agent.context_manager.ContextManager.schedule_summary_refresh"
            ),
            patch(
                "app.agent.conversation_graph.run_plan",
                new=AsyncMock(return_value=([], {})),
            ),
        ):
            first = await self.create()
            await self.turn(first, "以后分析销售额时默认按月统计。", 0)

            async with AsyncClient(
                transport=ASGITransport(app=self.app),
                base_url="http://testserver",
            ) as other:
                response = await other.post("/api/conversations")
                response.raise_for_status()
                conversation = response.json()["id"]
                response = await other.post(
                    f"/api/conversations/{conversation}/turns",
                    json={
                        "query": "查询2017年销售额。",
                        "client_request_id": str(uuid4()),
                        "expected_revision": 0,
                    },
                )
                response.raise_for_status()
                outcome = final_event(response)
            self.assertEqual(outcome["context"]["group_by"], [])
