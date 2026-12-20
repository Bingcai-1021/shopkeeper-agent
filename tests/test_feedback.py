from hashlib import sha256
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.feedback import (
    FeedbackCategory,
    FeedbackReview,
    FeedbackSubmission,
)
from app.agent.query_context import QueryContext
from app.agent.sql_cases import CaseEvidence
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import (
    CONVERSATION_TABLES,
    ConversationNotFound,
    ConversationRepository,
)
from app.repositories.mysql.meta.feedback_repository import (
    FEEDBACK_TABLES,
    FeedbackConflict,
    FeedbackRepository,
)
from app.services.feedback_service import FeedbackService


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class FeedbackRepositoryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=(*CONVERSATION_TABLES, *FEEDBACK_TABLES),
            )
        self.conversations = ConversationRepository(self.sessions)
        self.feedback = FeedbackRepository(self.sessions)
        self.service = FeedbackService(self.conversations, self.feedback)
        self.owner = "owner"
        self.conversation = await self.conversations.create(self.owner)
        self.claimed = await self.save_turn(
            "查询2018年上半年每月销售额",
            {
                "status": "ok",
                "message": "返回结果。",
                "context": QueryContext(metrics=("gmv",)).model_dump(mode="json"),
                "data": [{"month": "2018-01", "gmv_brl": "100.00"}],
                "result_id": str(uuid4()),
                "engine": "structured",
                "sql": "SELECT month, gmv_brl FROM result",
                "route": {"target": "structured"},
                "trace_id": "trace-1",
                "sql_trace": {"repair": {"attempts": 0}},
            },
        )

    async def save_turn(self, question, outcome):
        revision = (await self.conversations.history(self.conversation, self.owner))[
            "revision"
        ]
        claimed = await self.conversations.claim(
            self.conversation,
            self.owner,
            str(uuid4()),
            revision,
            question,
        )
        await self.conversations.finish(
            self.conversation, self.owner, claimed.turn_id, outcome
        )
        return claimed

    def submission(self, *, client_request_id=None):
        return FeedbackSubmission(
            verdict="incorrect",
            reasons=(FeedbackCategory.METRIC,),
            comment="GMV 使用了支付金额而不是商品金额。",
            expected_context=QueryContext(metrics=("gmv",)),
            expected_result=[{"gmv_brl": "100.00"}],
            client_request_id=client_request_id or uuid4(),
        )

    async def test_submission_builds_snapshot_and_is_owner_scoped(self):
        record = await self.service.submit(
            owner=self.owner,
            conversation_id=self.conversation,
            turn_id=self.claimed.turn_id,
            submission=self.submission(),
        )
        self.assertEqual(record.status, "new")
        self.assertEqual(record.trace_id, "trace-1")
        self.assertEqual(record.result_id, record.snapshot["result"]["result_id"])
        self.assertEqual(record.snapshot["result"]["row_count"], 1)
        self.assertNotIn("data", record.snapshot)
        self.assertEqual(record.snapshot["query"], "查询2018年上半年每月销售额")
        self.assertEqual(record.snapshot["sql"], "SELECT month, gmv_brl FROM result")
        self.assertIn("sql_case_fingerprint", record.snapshot["versions"])

        with self.assertRaises(ConversationNotFound):
            await self.service.submit(
                owner="another-owner",
                conversation_id=self.conversation,
                turn_id=self.claimed.turn_id,
                submission=self.submission(),
            )
        self.assertIsNone(
            await self.feedback.get(record.id, owner="another-owner")
        )

    async def test_submission_is_idempotent_and_locked_after_verification(self):
        request_id = uuid4()
        first = await self.service.submit(
            owner=self.owner,
            conversation_id=self.conversation,
            turn_id=self.claimed.turn_id,
            submission=self.submission(client_request_id=request_id),
        )
        repeated = await self.service.submit(
            owner=self.owner,
            conversation_id=self.conversation,
            turn_id=self.claimed.turn_id,
            submission=self.submission(client_request_id=request_id),
        )
        self.assertEqual(first.id, repeated.id)
        self.assertEqual(first.revision, repeated.revision)

        await self.feedback.review(
            first.id,
            FeedbackReview(
                decision="triaged",
                root_cause=FeedbackCategory.METRIC,
                reviewer="reviewer",
                review_note="疑似 GMV 口径错误。",
            ),
        )
        verified = await self.feedback.review(
            first.id,
            FeedbackReview(
                decision="verified",
                root_cause=FeedbackCategory.METRIC,
                reviewer="reviewer",
                review_note="独立 SQL 确认 GMV 字段取错。",
                evidence=CaseEvidence(
                    reference="独立参考 SQL",
                    details="按 Olist 快照核对 GMV 与支付金额。",
                ),
                resolution="regression_case",
                eval_case_id="fb-0001",
            ),
        )
        self.assertEqual(verified.status, "verified")
        self.assertEqual(verified.revision, 3)

        with self.assertRaises(FeedbackConflict):
            await self.service.submit(
                owner=self.owner,
                conversation_id=self.conversation,
                turn_id=self.claimed.turn_id,
                submission=self.submission(client_request_id=uuid4()),
            )

        fixed = await self.feedback.review(
            first.id,
            FeedbackReview(
                decision="fixed",
                reviewer="reviewer",
                review_note="已修复并纳入回归。",
                resolution="regression_case",
                eval_case_id="fb-0001",
            ),
        )
        self.assertEqual(fixed.status, "fixed")
        self.assertEqual(fixed.eval_case_id, "fb-0001")

    async def test_verified_requires_evidence_and_rejected_does_not(self):
        record = await self.service.submit(
            owner=self.owner,
            conversation_id=self.conversation,
            turn_id=self.claimed.turn_id,
            submission=self.submission(),
        )
        with self.assertRaises(ValueError):
            FeedbackReview(
                decision="verified",
                root_cause=FeedbackCategory.METRIC,
                reviewer="reviewer",
                review_note="没有证据。",
                resolution="regression_case",
            )
        rejected = await self.feedback.review(
            record.id,
            FeedbackReview(
                decision="rejected",
                reviewer="reviewer",
                review_note="用户预期与指标定义不一致。",
            ),
        )
        self.assertEqual(rejected.status, "rejected")


@skipUnless(find_spec("aiosqlite"), "requires the optional SQLite test driver")
class FeedbackApiTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from main import app

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=(*CONVERSATION_TABLES, *FEEDBACK_TABLES),
            )
        self.app = app
        self.conversations = ConversationRepository(self.sessions)
        self.feedback = FeedbackRepository(self.sessions)
        self.originals = dict(app.dependency_overrides)
        from app.api.routers.conversation_router import (
            OWNER_COOKIE,
            get_conversation_repository,
            get_feedback_repository,
        )

        self.OWNER_COOKIE = OWNER_COOKIE
        app.dependency_overrides[get_conversation_repository] = lambda: self.conversations
        app.dependency_overrides[get_feedback_repository] = lambda: self.feedback
        self.token = "feedback-owner-token"
        self.owner = sha256(self.token.encode()).hexdigest()
        self.conversation = await self.conversations.create(self.owner)
        claimed = await self.conversations.claim(
            self.conversation, self.owner, str(uuid4()), 0, "查询销售额"
        )
        await self.conversations.finish(
            self.conversation,
            self.owner,
            claimed.turn_id,
            {
                "status": "ok",
                "context": QueryContext(metrics=("gmv",)).model_dump(mode="json"),
                "data": [{"gmv_brl": "1"}],
                "result_id": str(uuid4()),
            },
        )
        self.turn_id = claimed.turn_id
        self.client = AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        )
        self.client.cookies.set(self.OWNER_COOKIE, self.token)
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        self.app.dependency_overrides.clear()
        self.app.dependency_overrides.update(self.originals)

    async def test_feedback_endpoint_is_scoped_to_the_browser_owner(self):
        response = await self.client.post(
            f"/api/conversations/{self.conversation}/turns/{self.turn_id}/feedback",
            json={
                "verdict": "incorrect",
                "reasons": ["sql_generation"],
                "comment": "结果列不对。",
                "client_request_id": str(uuid4()),
            },
        )
        response.raise_for_status()
        body = response.json()
        self.assertEqual(body["status"], "new")
        self.assertEqual(body["verdict"], "incorrect")
        self.assertNotIn("snapshot", body)

        async with AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://testserver"
        ) as outsider:
            outsider.cookies.set(self.OWNER_COOKIE, "another-token")
            denied = await outsider.get(
                f"/api/conversations/{self.conversation}/turns/{self.turn_id}/feedback"
            )
            self.assertEqual(denied.status_code, 404)
