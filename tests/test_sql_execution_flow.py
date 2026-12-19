from contextlib import redirect_stdout
from io import StringIO
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.exc import OperationalError, ProgrammingError

with (
    redirect_stdout(StringIO()),
    patch.dict(
        "os.environ",
        {
            "LLM_API_KEY": "offline-test",
            "SHOPKEEPER_MYSQL_PASSWORD": "mysql-test",
        },
    ),
):
    from app.agent.graph import graph_builder
    from app.repositories.mysql.dw.scoped_olist_query import (
        ExplorationPlanMismatch,
        InvalidExploration,
    )


class RecordingWarehouse:
    def __init__(self, validation_errors):
        self.validation_errors = validation_errors
        self.calls = []

    async def validate(self, sql):
        self.calls.append(("validate", sql))
        if sql in self.validation_errors:
            raise self.validation_errors[sql]

    async def run(self, sql):
        self.calls.append(("execute", sql))
        return [{"value": 1}]


class ExecutionFailingWarehouse(RecordingWarehouse):
    def __init__(self, failing_sql):
        super().__init__({})
        self.failing_sql = failing_sql

    async def run(self, sql):
        self.calls.append(("execute", sql))
        if sql == self.failing_sql:
            raise ProgrammingError(None, None, Exception(1054, "Unknown column"))
        return [{"value": 1}]


class SqlExecutionFlowTests(IsolatedAsyncioTestCase):
    original_sql = "SELECT missing_column FROM orders"
    repaired_sql = "SELECT 1"

    def setUp(self):
        self.graph = graph_builder.compile(checkpointer=InMemorySaver())

    async def run_from_generated_sql(self, warehouse, sql, *, repositories=None):
        config = await self.graph.aupdate_state(
            {"configurable": {"thread_id": "sql-flow"}},
            {
                "query": "查询订单数",
                "sql": sql,
                "table_infos": [],
                "metric_infos": [],
                "date_info": {"date": "2025-03-15"},
                "db_info": {"dialect": "mysql", "version": "8.0"},
                "refresh_on_schema_error": repositories is not None,
            },
            as_node="generate_sql",
        )
        with patch(
            "app.agent.nodes.correct_sql.llm",
            RunnableLambda(lambda _: self.repaired_sql),
        ):
            await self.graph.ainvoke(
                None,
                config,
                context={"dw_mysql_repository": warehouse, **(repositories or {})},
            )

    async def test_valid_first_sql_is_executed(self):
        warehouse = RecordingWarehouse({})
        await self.run_from_generated_sql(warehouse, self.repaired_sql)
        self.assertEqual(
            warehouse.calls,
            [("validate", self.repaired_sql), ("execute", self.repaired_sql)],
        )

    async def test_repaired_sql_is_checked_before_execution(self):
        warehouse = RecordingWarehouse(
            {
                self.original_sql: ProgrammingError(
                    None, None, Exception(1054, "Unknown column")
                )
            }
        )
        await self.run_from_generated_sql(warehouse, self.original_sql)
        self.assertEqual(
            warehouse.calls,
            [
                ("validate", self.original_sql),
                ("validate", self.repaired_sql),
                ("execute", self.repaired_sql),
            ],
        )

    async def test_second_validation_failure_stops_execution(self):
        error = ProgrammingError(None, None, Exception(1064, "SQL syntax error"))
        warehouse = RecordingWarehouse(
            {self.original_sql: error, self.repaired_sql: error}
        )
        with self.assertRaises(ProgrammingError):
            await self.run_from_generated_sql(warehouse, self.original_sql)
        self.assertEqual(
            warehouse.calls,
            [("validate", self.original_sql), ("validate", self.repaired_sql)],
        )

    async def test_connection_failure_stops_without_repair(self):
        error = OperationalError(None, None, Exception(2006, "Connection lost"))
        warehouse = RecordingWarehouse({self.original_sql: error})
        with self.assertRaises(OperationalError):
            await self.run_from_generated_sql(warehouse, self.original_sql)
        self.assertEqual(warehouse.calls, [("validate", self.original_sql)])

    async def test_schema_error_refreshes_retrieval_once_before_correction(self):
        error = ProgrammingError(None, None, Exception(1054, "Unknown column"))
        warehouse = RecordingWarehouse(
            {self.original_sql: error, self.repaired_sql: error}
        )
        embedding = AsyncMock(return_value=[0.1])
        columns = AsyncMock(return_value=[])
        metrics = AsyncMock(return_value=[])
        repositories = {
            "embedding_client": Mock(aembed_query=embedding),
            "column_qdrant_repository": Mock(search=columns),
            "metric_qdrant_repository": Mock(search=metrics),
        }
        with self.assertRaises(ProgrammingError):
            await self.run_from_generated_sql(
                warehouse, self.original_sql, repositories=repositories
            )
        embedding.assert_awaited_once()
        self.assertIn("Unknown column", embedding.await_args.args[0])
        columns.assert_awaited_once()
        metrics.assert_awaited_once()
        self.assertEqual(
            warehouse.calls,
            [("validate", self.original_sql), ("validate", self.repaired_sql)],
        )

    async def test_guard_repair_is_checked_and_executes_only_the_correction(self):
        warehouse = RecordingWarehouse(
            {self.original_sql: ExplorationPlanMismatch("Missing metric column")}
        )
        await self.run_from_generated_sql(warehouse, self.original_sql)
        self.assertEqual(
            warehouse.calls,
            [
                ("validate", self.original_sql),
                ("validate", self.repaired_sql),
                ("execute", self.repaired_sql),
            ],
        )

    async def test_security_failure_is_not_repaired(self):
        warehouse = RecordingWarehouse(
            {
                self.original_sql: InvalidExploration(
                    "查询包含不在 Olist 数仓范围内的表",
                    category="security",
                    code="table_not_allowed",
                )
            }
        )
        with self.assertRaises(InvalidExploration):
            await self.run_from_generated_sql(warehouse, self.original_sql)
        self.assertEqual(warehouse.calls, [("validate", self.original_sql)])

    async def test_execution_failure_is_classified_and_repaired(self):
        sql = "SELECT order_id FROM orders"
        warehouse = ExecutionFailingWarehouse(sql)
        await self.run_from_generated_sql(warehouse, sql)
        self.assertEqual(
            warehouse.calls,
            [
                ("validate", sql),
                ("execute", sql),
                ("validate", self.repaired_sql),
                ("execute", self.repaired_sql),
            ],
        )
