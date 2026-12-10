"""Opt-in regression through the real model and the official Olist snapshot."""

import json
import os
from decimal import ROUND_HALF_UP, Decimal
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@skipUnless(
    os.getenv("SHOPKEEPER_RUN_LIVE_TESTS") == "1",
    "requires real DeepSeek and Olist MySQL",
)
class OlistLiveTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.api.dependencies import get_dw_session
        from app.clients.mysql_client_manager import dw_mysql_client_manager
        from main import app

        self.app = app
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.sessions = dw_mysql_client_manager.session_factory
        if url := os.getenv("SHOPKEEPER_LIVE_MYSQL_URL"):
            engine = create_async_engine(url)
            self.addAsyncCleanup(engine.dispose)
            self.sessions = async_sessionmaker(engine)

            async def warehouse():
                async with self.sessions() as session:
                    yield session

            app.dependency_overrides[get_dw_session] = warehouse
            self.addCleanup(app.dependency_overrides.pop, get_dw_session, None)
        self.client = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost")
        )
        response = await self.client.post("/api/conversations")
        response.raise_for_status()
        self.url = "/api/conversations/" + response.json()["id"]
        self.revision = 0

    async def ask(self, question, *, status="ok"):
        request = {
            "query": question,
            "client_request_id": str(uuid4()),
            "expected_revision": self.revision,
        }
        response = await self.client.post(f"{self.url}/turns", json=request)
        response.raise_for_status()
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        final = events[-1]
        self.assertEqual(final["type"], "turn_result", events)
        self.revision = final["revision"]
        outcome = final["outcome"]
        self.assertEqual(outcome["status"], status, outcome)
        return outcome

    async def sql(self, statement, **params):
        async with self.sessions() as session:
            return (await session.execute(text(statement), params)).mappings().all()

    async def test_payment_type_filter_keeps_original_query(self):
        first = await self.ask("查询2018年上半年各支付方式的支付金额和支付订单数量。")
        filtered = await self.ask("只看信用卡支付。")
        context = filtered["context"]
        self.assertEqual(context["payment_types"], ["credit_card"])
        self.assertEqual(context["group_by"], ["payment_type"])
        self.assertEqual(context["group_by"], first["context"]["group_by"])
        self.assertEqual(context["period"], first["context"]["period"])
        self.assertCountEqual(context["metrics"], ["paid_amount", "payment_orders"])
        self.assertEqual(context["metrics"], first["context"]["metrics"])
        amounts = await self.sql("""
            SELECT SUM(p.payment_value) AS paid_brl,
                   COUNT(DISTINCT p.order_id) AS payment_orders
            FROM order_payments p JOIN orders o USING (order_id)
            WHERE p.payment_type = 'credit_card'
              AND o.order_purchase_timestamp >= '2018-01-01'
              AND o.order_purchase_timestamp < '2018-07-01'
            """)
        (row,) = filtered["data"]
        self.assertEqual(row["payment_type"], "credit_card")
        self.assertEqual(Decimal(str(row["paid_brl"])), amounts[0]["paid_brl"])
        self.assertEqual(row["payment_orders"], amounts[0]["payment_orders"])
        cleared = await self.ask("取消支付方式筛选。")
        self.assertEqual(cleared["context"]["payment_types"], [])
        self.assertEqual(cleared["data"], first["data"])

    async def test_multiturn_ranking_metric_switch_and_comparison(self):
        first = await self.ask("查询2018年各州的平均配送时长。")
        self.assertEqual(first["context"]["metrics"], ["avg_delivery_days"])
        self.assertEqual(
            first["time_coverage"]["effective_period"]["end"], "2018-10-18"
        )
        ranked = await self.ask("只看配送最慢的前5个州。")
        expected = await self.sql("""
            SELECT c.customer_state AS state,
                   ROUND(SUM(TIMESTAMPDIFF(SECOND, o.order_purchase_timestamp,
                             o.order_delivered_customer_date)) / COUNT(*) / 86400, 2) AS days
            FROM orders o JOIN customers c USING (customer_id)
            WHERE o.order_status = 'delivered' AND o.order_delivered_customer_date >= o.order_purchase_timestamp
              AND o.order_purchase_timestamp >= '2018-01-01' AND o.order_purchase_timestamp < '2018-10-18'
            GROUP BY c.customer_state
            ORDER BY SUM(TIMESTAMPDIFF(SECOND, o.order_purchase_timestamp,
                         o.order_delivered_customer_date)) / COUNT(*) DESC, c.customer_state
            LIMIT 5
        """)
        self.assertEqual(ranked["context"]["limit"], 5)
        self.assertIn("LIMIT", ranked["sql"])
        self.assertEqual(
            [
                (r["customer_state"], Decimal(r["avg_delivery_days"]))
                for r in ranked["data"]
            ],
            [(r["state"], r["days"]) for r in expected],
        )
        answer = await self.ask(
            "解释一下刚才平均配送时长的计算口径，不需要再查数据。", status="notice"
        )
        self.assertEqual(answer["action"], "capabilities")
        self.assertIn("下单", answer["message"])
        self.assertNotIn("sql", answer)
        freight = await self.ask(
            "沿用刚才的时间和分组，换成运费总额，从高到低取前5个州。"
        )
        self.assertEqual(freight["context"]["metrics"], ["freight_amount"])
        self.assertEqual(freight["context"]["period"], first["context"]["period"])
        self.assertEqual(freight["context"]["group_by"], ["customer_state"])
        self.assertEqual(
            freight["context"]["order_statuses"], first["context"]["order_statuses"]
        )
        freight_expected = await self.sql("""
            SELECT c.customer_state AS state, SUM(i.freight_value) AS amount
            FROM order_items i JOIN orders o USING (order_id) JOIN customers c USING (customer_id)
            WHERE o.order_purchase_timestamp >= '2018-01-01' AND o.order_purchase_timestamp < '2018-10-18'
            GROUP BY c.customer_state ORDER BY amount DESC, state LIMIT 5
        """)
        self.assertEqual(
            [(r["customer_state"], Decimal(r["freight_brl"])) for r in freight["data"]],
            [(r["state"], r["amount"]) for r in freight_expected],
        )
        result = await self.ask(
            "只看SP、RJ、MG、ES，按运费同比增长率从高到低取前2个州。"
        )
        self.assertEqual(result["context"]["customer_states"], ["ES", "MG", "RJ", "SP"])
        self.assertEqual(result["context"]["limit"], 2)
        self.assertEqual(
            result["comparison_period"], {"start": "2017-01-01", "end": "2017-10-18"}
        )
        self.assertEqual(
            result["time_coverage"]["effective_period"]["end"], "2018-10-18"
        )
        totals = await self.sql("""
            SELECT c.customer_state AS state,
              SUM(CASE WHEN YEAR(o.order_purchase_timestamp)=2018 THEN i.freight_value ELSE 0 END) AS current_amount,
              SUM(CASE WHEN YEAR(o.order_purchase_timestamp)=2017 THEN i.freight_value ELSE 0 END) AS prior_amount
            FROM order_items i JOIN orders o USING (order_id) JOIN customers c USING (customer_id)
            WHERE c.customer_state IN ('ES','MG','RJ','SP') AND
              ((o.order_purchase_timestamp >= '2018-01-01' AND o.order_purchase_timestamp < '2018-10-18')
              OR (o.order_purchase_timestamp >= '2017-01-01' AND o.order_purchase_timestamp < '2017-10-18'))
            GROUP BY c.customer_state
        """)
        growth = {
            r["state"]: (
                100 * (r["current_amount"] - r["prior_amount"]) / r["prior_amount"]
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for r in totals
        }
        self.assertEqual(
            [
                (r["customer_state"], Decimal(r["freight_brl_yoy_pct"]))
                for r in result["data"]
            ],
            sorted(growth.items(), key=lambda item: (-item[1], item[0]))[:2],
        )
        restored = await self.ask("回到第二次查询，看看那次的结果。")
        self.assertEqual(restored["result_id"], ranked["result_id"])
        self.assertEqual(restored["context"], ranked["context"])

    async def test_category_reviews_and_sales_at_order_category_grain(self):
        result = await self.ask(
            "2018年上半年圣保罗州已送达订单，各商品品类的商品销售额和平均订单评价分是多少？按销售额从高到低取前5个品类。"
        )
        self.assertEqual(result["engine"], "structured")
        self.assertEqual(len(result["data"]), 5)
        expected = await self.sql("""
            WITH order_category AS (
                SELECT o.order_id, p.category_en, SUM(i.price) AS revenue
                FROM order_items i JOIN orders o USING(order_id)
                JOIN products p USING(product_id) JOIN customers c USING(customer_id)
                WHERE o.order_status='delivered' AND c.customer_state='SP'
                  AND o.order_purchase_timestamp >= '2018-01-01' AND o.order_purchase_timestamp < '2018-07-01'
                GROUP BY o.order_id, p.category_en
            )
            SELECT category_en, SUM(revenue) AS gmv, ROUND(AVG(r.review_score),2) AS score
            FROM order_category LEFT JOIN order_reviews r USING (order_id)
            GROUP BY category_en ORDER BY gmv DESC, category_en LIMIT 5
        """)
        self.assertEqual(
            [
                (
                    r["product_category"],
                    Decimal(r["gmv_brl"]),
                    Decimal(r["avg_review_score"]),
                )
                for r in result["data"]
            ],
            [(r["category_en"], r["gmv"], r["score"]) for r in expected],
        )

    async def test_rag_seller_ranking(self):
        result = await self.ask(
            "2018年上半年圣保罗买家的已送达订单里，按卖家ID统计商品销售额，列出销售额最高的5个卖家。"
        )
        self.assertEqual(result["engine"], "rag")
        self.assertEqual(result["context"]["limit"], 5)
        self.assertEqual(len(result["data"]), 5)
        expected = await self.sql("""
            SELECT i.seller_id, SUM(i.price) AS gmv
            FROM order_items i JOIN orders o USING(order_id) JOIN customers c USING(customer_id)
            WHERE c.customer_state='SP' AND o.order_status='delivered'
              AND o.order_purchase_timestamp >= '2018-01-01' AND o.order_purchase_timestamp < '2018-07-01'
            GROUP BY i.seller_id ORDER BY gmv DESC, i.seller_id LIMIT 5
        """)
        for row, expected_row in zip(result["data"], expected, strict=True):
            self.assertIn(expected_row["seller_id"], row.values())
            self.assertIn(
                str(expected_row["gmv"]), [str(value) for value in row.values()]
            )
