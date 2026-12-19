from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo
from app.entities.value_info import ValueInfo
from app.repositories.es.metadata_es_repository import MetadataESRepository
from app.repositories.es.value_aliases import aliases_for
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository


class AliasTests(TestCase):
    def test_aliases_are_scoped_to_real_fields(self):
        self.assertIn("圣保罗州", aliases_for("customers.customer_state", "SP"))
        self.assertIn("圣保罗州", aliases_for("sellers.seller_state", "SP"))
        self.assertNotIn("圣保罗州", aliases_for("customers.customer_id", "SP"))
        self.assertIn(
            "信用卡", aliases_for("order_payments.payment_type", "credit_card")
        )
        self.assertIn(
            "家具装饰", aliases_for("products.category_en", "furniture_decor")
        )


class IndexTests(IsolatedAsyncioTestCase):
    async def test_metadata_search_returns_entities_and_exact_boost(self):
        client = AsyncMock()
        client.search.return_value = {
            "hits": {
                "hits": [
                    {
                        "_source": {
                            "id": "orders.order_id",
                            "name": "order_id",
                            "type": "varchar",
                            "role": "primary_key",
                            "examples": [],
                            "description": "订单编号",
                            "alias": ["订单编号"],
                            "table_id": "orders",
                            "kind": "column",
                            "generation": "old",
                        }
                    }
                ]
            }
        }
        repo = MetadataESRepository(client)
        rows = await repo.search_columns("订单编号")
        self.assertIsInstance(rows[0], ColumnInfo)
        query = client.search.call_args.kwargs["query"]["bool"]
        self.assertEqual(query["filter"], [{"term": {"kind": "column"}}])
        self.assertTrue(
            any("alias.exact" in item.get("term", {}) for item in query["should"])
        )

    async def test_index_invalidation_is_scoped_and_follows_success(self):
        client = AsyncMock()
        client.indices.exists.return_value = True
        client.bulk.return_value = {"errors": False}
        repo = MetadataESRepository(client)
        metric = MetricInfo(
            "GMV", "GMV", "商品销售额", ["order_items.price"], ["销售额"]
        )
        await repo.index("metric", [metric])
        operations = client.bulk.call_args.kwargs["operations"]
        delete_query = client.delete_by_query.call_args.kwargs["query"]["bool"]
        self.assertEqual(
            delete_query["filter"],
            [{"term": {"kind": "metric"}}, {"terms": {"id": ["GMV"]}}],
        )
        self.assertEqual(
            delete_query["must_not"],
            [{"term": {"generation": operations[1]["generation"]}}],
        )
        client.delete_by_query.reset_mock()
        client.bulk.return_value = {"errors": True}
        with self.assertRaises(RuntimeError):
            await repo.index("metric", [metric])
        client.delete_by_query.assert_not_called()

    async def test_value_alias_is_indexed_but_canonical_value_returned(self):
        client = AsyncMock()
        client.bulk.return_value = {"errors": False}
        repo = ValueESRepository(client)
        value = ValueInfo(
            "orders.order_status.delivered", "delivered", "orders.order_status"
        )
        await repo.index([value], replace_columns={"orders.order_status"})
        body = client.bulk.call_args.kwargs["operations"][1]
        self.assertIn("已送达", body["aliases"])
        client.search.return_value = {"hits": {"hits": [{"_source": body}]}}
        self.assertEqual(await repo.search("已送达"), [value])
        await repo.index([], replace_columns={"orders.order_status"})
        self.assertEqual(
            client.delete_by_query.call_args.kwargs["query"]["bool"]["filter"],
            [{"terms": {"column_id": ["orders.order_status"]}}],
        )

    async def test_vector_duplicates_do_not_occupy_result_slots(self):
        client = AsyncMock()
        metric = dict(
            id="GMV", name="GMV", description="销售额", relevant_columns=[], alias=[]
        )
        client.query_points.return_value = SimpleNamespace(
            points=[
                SimpleNamespace(payload=metric),
                SimpleNamespace(payload=metric),
                SimpleNamespace(payload={**metric, "id": "AOV", "name": "AOV"}),
            ]
        )
        rows = await MetricQdrantRepository(client).search([0.1], limit=2)
        self.assertEqual([row.id for row in rows], ["GMV", "AOV"])
