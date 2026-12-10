from datetime import date
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from app.agent.query_context import (
    DateRange,
    QueryContext,
    QueryDelta,
    SortSpec,
    resolve_query,
)
from app.repositories.mysql.dw.scoped_olist_query import (
    InvalidExploration,
    ScopedOlistRepository,
    scope_query,
)


class ScopedOlistQueryTests(TestCase):
    def setUp(self):
        self.context = QueryContext(
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1)),
            customer_states=("SP",),
        )

    def test_scopes_generated_analysis_and_preserves_top_n(self):
        statement = scope_query(
            "SELECT p.category_en, SUM(i.price) AS sales FROM orders AS o "
            "JOIN order_items AS i ON i.order_id = o.order_id "
            "JOIN products AS p ON p.product_id = i.product_id "
            "WHERE o.order_status = 'delivered' AND p.category_en IS NOT NULL AND "
            "o.order_purchase_timestamp >= '2016-09-04' GROUP BY p.category_en "
            "ORDER BY sales DESC LIMIT 5",
            self.context,
        )
        self.assertIn("order_purchase_timestamp", statement)
        self.assertIn("'2018-01-01'", statement)
        self.assertIn("'2018-07-01'", statement)
        self.assertIn("customer_state IN ('SP')", statement)
        self.assertIn("LIMIT 5", statement)
        self.assertIn("category_en IS NULL", statement)
        self.assertNotIn("2016-09-04", statement)

    def test_uses_reference_scope_for_logistics(self):
        statement = scope_query(
            "SELECT ROUND(100 * SUM(CASE WHEN DATEDIFF(DATE(o.order_delivered_customer_date), "
            "DATE(o.order_estimated_delivery_date)) > 0 THEN 1 ELSE 0 END) / COUNT(*), 2) AS late_rate "
            "FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
            "WHERE c.customer_state = 'RJ' AND o.order_status = 'delivered'",
            self.context,
        )
        self.assertNotIn("'RJ'", statement)
        self.assertIn("customer_state IN ('SP')", statement)

    def test_structured_ranking_replaces_stale_sql_order_and_limit(self):
        context = self.context.model_copy(
            update={"sort": SortSpec(metric="gmv", direction="asc"), "limit": 3}
        )
        statement = scope_query(
            "SELECT p.category_en, SUM(i.price) AS sales FROM orders AS o "
            "JOIN order_items AS i ON i.order_id = o.order_id "
            "JOIN products AS p ON p.product_id = i.product_id "
            "GROUP BY p.category_en ORDER BY sales DESC LIMIT 5",
            context,
        )
        self.assertIn("ORDER BY `sales` ASC, p.category_en", statement)
        self.assertTrue(statement.endswith("LIMIT 3"))

    def test_scoped_status_and_structured_grouping(self):
        context = self.context.model_copy(
            update={"group_by": ("month",), "order_statuses": ("delivered",)}
        )
        statement = scope_query(
            "SELECT YEAR(o.order_purchase_timestamp) AS year, "
            "MONTH(o.order_purchase_timestamp) AS month, COUNT(*) AS orders "
            "FROM orders o WHERE o.order_status = 'canceled' GROUP BY year, month",
            context,
        )
        self.assertIn("o.order_status IN ('delivered')", statement)
        self.assertNotIn("'canceled'", statement)
        with self.assertRaises(InvalidExploration):
            scope_query("SELECT COUNT(*) AS orders FROM orders", context)

    def test_guard_rejects_null_placeholder_and_fanout(self):
        for sql in (
            "SELECT COUNT(*), NULL AS average_review FROM orders",
            "SELECT COUNT(*), CAST(NULL AS DECIMAL) AS average_review FROM orders",
            "SELECT SUM(i.price) FROM orders o "
            "JOIN order_items i ON o.order_id = i.order_id "
            "JOIN order_payments p ON o.order_id = p.order_id",
            "SELECT SUM(f.merchandise_amount) FROM orders o "
            "JOIN order_items i ON o.order_id = i.order_id "
            "JOIN order_financials f ON o.order_id = f.order_id",
            "SELECT SUM(i.price) FROM orders o JOIN order_items i ON 1 = 1",
        ):
            with self.subTest(sql=sql), self.assertRaises(InvalidExploration):
                scope_query(sql, self.context)

    def test_rejects_statements_outside_olist_analytics(self):
        statements = (
            "DELETE FROM orders",
            "SELECT COUNT(*) FROM orders; SELECT 1",
            "SELECT COUNT(*) FROM meta_olist.agent_conversation",
            "SELECT COUNT(*) FROM orders FOR UPDATE",
            "SELECT COUNT(*) FROM products",
            "SELECT COUNT(*) FROM orders WHERE EXISTS (SELECT 1 FROM customers)",
        )
        for statement in statements:
            with (
                self.subTest(statement=statement),
                self.assertRaises(InvalidExploration),
            ):
                scope_query(statement, self.context)

    def test_order_review_average_is_not_weighted_by_item_count(self):
        sql = "SELECT AVG(r.review_score) FROM orders o LEFT JOIN order_reviews r ON o.order_id = r.order_id"
        self.assertIn("AVG(r.review_score)", scope_query(sql, self.context))
        with self.assertRaises(InvalidExploration):
            scope_query(
                sql + " JOIN order_items i ON o.order_id = i.order_id", self.context
            )

    def test_exploration_keeps_scope_and_switches_back_to_certified_metric(self):
        start = resolve_query(
            QueryDelta(intent="explore", task="Product category revenue ranking"),
            self.context,
            date(2026, 12, 10),
        )
        self.assertEqual(start.status, "ready")
        self.assertEqual(start.context.customer_states, ("SP",))
        self.assertEqual(start.context.exploration, "Product category revenue ranking")
        revised = resolve_query(
            QueryDelta.model_validate(
                {
                    "intent": "refine",
                    "changes": [{"op": "set_metrics", "values": ["order_count"]}],
                }
            ),
            start.context,
            date(2026, 12, 10),
        )
        self.assertIsNone(revised.context.exploration)
        self.assertEqual(revised.context.period, self.context.period)


class ScopedOlistRepositoryTests(IsolatedAsyncioTestCase):
    async def test_repair_cannot_replace_a_missing_metric_with_a_constant_or_drop_it(
        self,
    ):
        db = Mock(execute=AsyncMock(return_value=Mock(mappings=Mock(return_value=[]))))
        context = QueryContext(
            period=DateRange(start=date(2018, 1, 1), end=date(2018, 7, 1))
        )
        repository = ScopedOlistRepository(db, context)
        with self.assertRaises(InvalidExploration):
            await repository.validate("SELECT NULL AS average_review FROM orders")
        with self.assertRaises(InvalidExploration):
            await repository.validate("SELECT COUNT(*) AS orders FROM orders")
        with self.assertRaises(InvalidExploration):
            await repository.validate("SELECT 0 AS average_review FROM orders")
        db.execute.assert_not_awaited()

        sql = "SELECT AVG(r.review_score) AS average_review FROM orders o JOIN order_reviews r ON o.order_id = r.order_id"
        await repository.validate(sql)
        await repository.run(sql)
        explained, executed = (str(call.args[0]) for call in db.execute.await_args_list)
        self.assertEqual(explained, f"explain {executed}")
