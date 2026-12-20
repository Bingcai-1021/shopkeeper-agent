from datetime import date
from time import monotonic
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from sqlalchemy.dialects import mysql
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.agent.query_context import DateRange, QueryContext
from app.agent.sql_governance import (
    SqlCategory,
    SqlFailure,
    SqlGovernanceError,
    SqlRepairState,
    SqlStage,
    classify_exception,
    cost_failure,
    validate_sql_static,
)
from app.conf.app_config import SqlGovernanceConfig
from app.repositories.mysql.dw.olist_query import compile_query


class SqlGovernanceStaticTests(TestCase):
    def setUp(self):
        self.period = DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1))
        self.context = QueryContext(metrics=("gmv",), period=self.period)

    def test_compiled_structured_sql_passes_all_metrics(self):
        from app.agent.olist_catalog import METRICS

        for metric in METRICS:
            with self.subTest(metric=metric):
                context = QueryContext(metrics=(metric,), period=self.period)
                sql = str(
                    compile_query(context).compile(
                        dialect=mysql.dialect(),
                        compile_kwargs={"literal_binds": True},
                    )
                )
                result = validate_sql_static(
                    sql,
                    engine="structured",
                    context=context,
                )
                self.assertTrue(result.passed)
                self.assertIn("metric_contract", result.checks)

    def test_wrong_metric_alias_is_rejected_even_when_explain_would_pass(self):
        sql = (
            "SELECT SUM(p.payment_value) AS gmv_brl "
            "FROM orders o JOIN order_payments p ON o.order_id = p.order_id"
        )
        with self.assertRaises(SqlGovernanceError) as caught:
            validate_sql_static(sql, engine="rag", context=self.context)
        self.assertEqual(caught.exception.failure.category, SqlCategory.METRIC)
        self.assertEqual(caught.exception.failure.code, "metric_alias_mismatch")

    def test_missing_column_is_rejected_before_mysql(self):
        with self.assertRaises(SqlGovernanceError) as caught:
            validate_sql_static(
                "SELECT fake_column FROM orders",
                engine="rag",
                context=self.context,
            )
        self.assertEqual(caught.exception.failure.category, SqlCategory.SCHEMA)
        self.assertTrue(caught.exception.failure.needs_schema_refresh)

    def test_unsafe_statement_shapes_are_rejected(self):
        statements = (
            "DELETE FROM orders",
            "SELECT order_id FROM orders; DROP TABLE orders",
            "SELECT * FROM orders",
            "SELECT SLEEP(1) FROM orders",
            "SELECT COUNT(*) FROM mysql.user",
            "SELECT order_id FROM orders WHERE order_id IN (SELECT order_id FROM orders)",
        )
        for sql in statements:
            with self.subTest(sql=sql), self.assertRaises(SqlGovernanceError):
                validate_sql_static(sql, engine="rag", context=self.context)

    def test_structured_compiled_subqueries_are_allowed(self):
        context = QueryContext(
            metrics=("gmv",),
            period=self.period,
            group_by=("product_category",),
            customer_states=("SP",),
        )
        sql = str(
            compile_query(context).compile(
                dialect=mysql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        self.assertTrue(
            validate_sql_static(sql, engine="structured", context=context).passed
        )

    def test_explain_rows_estimate_and_cost_threshold(self):
        self.assertIsNone(cost_failure({"estimated_rows": 10}))
        failure = cost_failure(
            {"estimated_rows": 100},
            SqlGovernanceConfig(max_estimated_rows=50),
        )
        self.assertIsNotNone(failure)
        self.assertEqual(failure.category, SqlCategory.PERFORMANCE)
        self.assertTrue(failure.repairable)

    def test_guard_categories_are_preserved(self):
        from app.repositories.mysql.dw.scoped_olist_query import scope_query

        context = QueryContext(period=self.period)
        with self.assertRaises(Exception) as caught:
            scope_query(
                "SELECT SUM(i.price) FROM orders o "
                "JOIN order_items i ON o.order_id = i.order_id "
                "JOIN order_payments p ON o.order_id = p.order_id",
                context,
            )
        self.assertEqual(getattr(caught.exception, "category", None), "grain")

    def test_classify_mysql_errors(self):
        cases = (
            (ProgrammingError(None, None, Exception(1064, "syntax")), SqlCategory.SYNTAX),
            (ProgrammingError(None, None, Exception(1054, "column")), SqlCategory.SCHEMA),
            (ProgrammingError(None, None, Exception(1142, "denied")), SqlCategory.PERMISSION),
            (OperationalError(None, None, Exception(1345, "EXPLAIN/SHOW denied")), SqlCategory.PERMISSION),
            (OperationalError(None, None, Exception(2006, "lost")), SqlCategory.CONNECTION),
            (ProgrammingError(None, None, Exception(3024, "timeout")), SqlCategory.RESOURCE),
        )
        for error, category in cases:
            with self.subTest(code=category):
                failure = classify_exception(error)
                self.assertEqual(failure.category, category)

    def test_repair_budget_schema_and_metric_refresh(self):
        state = SqlRepairState.from_config(SqlGovernanceConfig(max_repair_attempts=2))
        schema_failure = SqlFailure(
            category=SqlCategory.SCHEMA,
            code="mysql_1054",
            stage=SqlStage.VALIDATE,
            message="missing column",
            repairable=True,
            needs_schema_refresh=True,
        )
        first = state.begin(schema_failure, "sql-a", allow_refresh=True)
        self.assertEqual(first, {"refresh_schema": True, "refresh_metric": False})
        self.assertEqual(state.schema_refreshes, 1)
        self.assertIsNone(state.begin(schema_failure, "sql-a", allow_refresh=True))

        metric_failure = SqlFailure(
            category=SqlCategory.METRIC,
            code="metric_alias_mismatch",
            stage=SqlStage.METRIC,
            message="wrong metric",
            repairable=True,
            needs_metric_refresh=True,
        )
        second = state.begin(metric_failure, "sql-b", allow_refresh=True)
        self.assertEqual(second, {"refresh_schema": False, "refresh_metric": True})
        self.assertEqual(state.metric_refreshes, 1)
        self.assertIsNone(state.begin(metric_failure, "sql-c", allow_refresh=True))

    def test_security_failures_and_expired_budgets_never_repair(self):
        state = SqlRepairState.from_config()
        security = SqlFailure(
            category=SqlCategory.SECURITY,
            code="table_not_allowed",
            stage=SqlStage.SECURITY,
            message="unsafe",
            repairable=False,
        )
        self.assertIsNone(state.begin(security, "sql"))
        expired = SqlRepairState.from_state(
            state.model_dump() | {"started_at": monotonic() - 1000}
        )
        syntax = SqlFailure(
            category=SqlCategory.SYNTAX,
            code="syntax_error",
            stage=SqlStage.PARSE,
            message="bad syntax",
            repairable=True,
        )
        self.assertIsNone(expired.begin(syntax, "sql"))


class SqlGovernanceServiceTests(IsolatedAsyncioTestCase):
    async def test_structured_service_reads_explain_estimate(self):
        from app.agent.sql_governance import validate_sql_static
        from app.services.sql_execution_service import SqlExecutionService

        context = QueryContext(
            metrics=("gmv",),
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)),
        )
        sql = str(
            compile_query(context).compile(
                dialect=mysql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        validate_sql_static(sql, engine="structured", context=context)

        class Result:
            def mappings(self):
                return [
                    {"table": "orders", "type": "ALL", "rows": 120},
                    {"table": "order_financials", "type": "ref", "rows": 30},
                ]

        class Session:
            async def execute(self, _statement):
                return Result()

        service = SqlExecutionService(
            SqlGovernanceConfig(max_estimated_rows=1000)
        )
        result = await service.validate_structured(Session(), sql, context)
        self.assertEqual(result.cost["estimated_rows"], 150)
        self.assertEqual(result.cost["full_scans"], ["orders"])

    async def test_service_rejects_high_cost(self):
        from app.services.sql_execution_service import SqlExecutionService

        service = SqlExecutionService(
            SqlGovernanceConfig(max_estimated_rows=50)
        )
        with self.assertRaises(SqlGovernanceError):
            service.check_cost({"estimated_rows": 200})

    async def test_service_retries_one_connection_failure_only(self):
        from app.services.sql_execution_service import SqlExecutionService

        service = SqlExecutionService()
        session = SimpleNamespace(rollback=AsyncMock())
        attempts = 0

        async def operation():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OperationalError(None, None, Exception(2006, "lost"))
            return "ok"

        self.assertEqual(
            await service.execute_read_only(session, operation), "ok"
        )
        self.assertEqual(attempts, 2)
        session.rollback.assert_awaited_once()

        async def permission_error():
            raise ProgrammingError(None, None, Exception(1142, "denied"))

        with self.assertRaises(ProgrammingError):
            await service.execute_read_only(session, permission_error)

    async def test_structured_run_plan_goes_through_governance_before_execution(self):
        from app.agent.conversation_graph import run_plan

        context = QueryContext(
            metrics=("order_count",),
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)),
        )

        class Result:
            def __init__(self, rows):
                self.rows = rows

            def mappings(self):
                return self.rows

        class Session:
            def __init__(self):
                self.statements = []

            def get_bind(self):
                return type(
                    "Bind",
                    (),
                    {"dialect": mysql.dialect()},
                )()

            async def execute(self, statement):
                self.statements.append(statement)
                if "explain" in str(statement).lower():
                    return Result([{"table": "orders", "type": "ref", "rows": 100}])
                return Result([{"order_count": 10, "_matches": 1}])

        session = Session()
        rows, proof = await run_plan(session, context)
        self.assertEqual(rows, [{"order_count": 10}])
        self.assertEqual(proof["governance"]["engine"], "structured")
        self.assertTrue(proof["governance"]["checks"])
        self.assertIn("explain", str(session.statements[0]).lower())
