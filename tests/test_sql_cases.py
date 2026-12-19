from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless

from app.agent.sql_cases import (
    CaseDraft,
    CaseEvidence,
    SQLCaseRetriever,
    current_sql_case_fingerprint,
    is_evaluation_duplicate,
    validate_case_sql,
)


class SQLCaseValidationTests(TestCase):
    def test_candidate_must_be_a_safe_select(self):
        validate_case_sql("SELECT COUNT(order_id) AS orders_count FROM orders")
        for sql in (
            "DELETE FROM orders",
            "SELECT order_id FROM orders; DROP TABLE orders",
            "SELECT COUNT(*) FROM mysql.user",
            "SELECT fake_column FROM orders",
            "SELECT SLEEP(1) FROM orders",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate_case_sql(sql)

    def test_evaluation_near_duplicate_is_detected(self):
        self.assertTrue(is_evaluation_duplicate("查询2018年上半年每月商品销售额!"))
        self.assertTrue(
            is_evaluation_duplicate("请帮我查询2018年上半年每月商品销售额!")
        )
        self.assertTrue(is_evaluation_duplicate("各卖家贡献的已送达商品销售额是多少？"))
        self.assertFalse(is_evaluation_duplicate("订单审批时刻按小时的分布"))

    def test_independent_evidence_must_match(self):
        for reference in ("执行成功", "EXPLAIN SELECT COUNT(order_id) FROM orders"):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                CaseEvidence(reference=reference, details="仅检查了查询执行情况。")
        with self.assertRaises(ValueError):
            CaseEvidence(
                reference="独立参考 SQL",
                details="人工核对",
                expected="10",
                observed="11",
            )
        with self.assertRaises(ValueError):
            CaseEvidence(reference="独立参考 SQL", details="人工核对", expected="10")
        evidence = CaseEvidence(
            reference="独立参考 SQL",
            details="人工核对",
            expected='[{"a":1}]',
            observed='[{"a": 1}]',
        )
        self.assertTrue(evidence.expected)


@skipUnless(find_spec("aiosqlite"), "requires optional SQLite test driver")
class SQLCaseRepositoryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.models.base import Base
        from app.repositories.mysql.meta.sql_case_repository import (
            SQL_CASE_TABLES,
            SQLCaseRepository,
        )

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=SQL_CASE_TABLES)
        self.repository = SQLCaseRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        self.fingerprint = current_sql_case_fingerprint()
        self.draft = CaseDraft(
            question="订单审批时刻按小时的分布",
            sql="SELECT COUNT(order_id) AS orders_count FROM orders",
            family="approval_times",
        )
        self.evidence = CaseEvidence(
            reference="Independent fixture checks orders count",
            details="Hand-checked expected and actual rows are equal.",
        )

    async def test_draft_never_retrieved_verify_edit_and_history(self):
        case = await self.repository.create(self.draft)
        self.assertEqual(case.status, "draft")
        self.assertEqual(
            await SQLCaseRetriever(self.repository, None).search(self.draft.question),
            [],
        )
        case = await self.repository.verify(
            case.id, "reviewer", self.evidence, fingerprint=self.fingerprint
        )
        retriever = SQLCaseRetriever(
            self.repository, None, fingerprint=self.fingerprint
        )
        self.assertEqual(
            [row.id for row in await retriever.search(self.draft.question)], [case.id]
        )
        self.assertEqual(
            await retriever.search(
                self.draft.question, exclude_families=("approval_times",)
            ),
            [],
        )
        self.assertEqual(
            await SQLCaseRetriever(
                self.repository, None, fingerprint="obsolete"
            ).search(self.draft.question),
            [],
        )
        case = await self.repository.edit(
            case.id, self.draft.model_copy(update={"question": "审批订单总数"})
        )
        self.assertEqual(case.status, "draft")
        self.assertIsNone(case.evidence)
        self.assertIsNone(case.fingerprint)
        self.assertEqual(await retriever.search(self.draft.question), [])
        history = await self.repository.revisions(case.id)
        self.assertEqual(
            [row.status for row in history], ["draft", "verified", "draft"]
        )

    async def test_eval_leakage_duplicate_sql_and_stale_index_hits(self):
        case = await self.repository.create(self.draft)
        with self.assertRaises(ValueError):
            await self.repository.create(
                self.draft.model_copy(update={"question": "订单审批数量"})
            )
        with self.assertRaises(ValueError):
            await self.repository.create(
                self.draft.model_copy(
                    update={"question": "查询2018年上半年每月商品销售额"}
                )
            )
        case = await self.repository.verify(
            case.id, "reviewer", self.evidence, fingerprint=self.fingerprint
        )

        class StaleES:
            async def search(self, question, *, fingerprint, limit):
                return [
                    {
                        "case_id": case.id,
                        "revision": case.revision,
                        "fingerprint": fingerprint,
                    }
                ]

        retriever = SQLCaseRetriever(
            self.repository, None, es=StaleES(), fingerprint=self.fingerprint
        )
        await self.repository.invalidate(case.id, "reviewer", "业务口径更新")
        self.assertEqual(await retriever.search("审批时刻"), [])
