from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from app.agent.hybrid_retrieval import HybridRetriever, RetrievalConfig, rrf
from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo
from app.entities.value_info import ValueInfo


def column(id):
    table, name = id.split(".")
    return ColumnInfo(id, name, "int", "dimension", [], "", [], table)


class FusionTests(TestCase):
    def test_repeated_points_do_not_increase_weight(self):
        a, b = column("orders.order_id"), column("orders.order_status")
        self.assertEqual(
            rrf([[a, a, b], [b, a]], 60),
            rrf([[a, b], [b, a]], 60),
        )

    def test_overlap_improves_rank(self):
        a, b, c = [
            column(key)
            for key in (
                "orders.order_id",
                "orders.order_status",
                "orders.order_approved_at",
            )
        ]
        self.assertEqual(rrf([[a, b], [c, b]], 60)[0][0], b)


class HybridTests(IsolatedAsyncioTestCase):
    async def test_embedding_is_shared_and_plan_metric_is_preserved(self):
        first, second = column("orders.order_id"), column("orders.order_status")
        wrong = MetricInfo("AOV", "AOV", "平均订单金额", [], ["客单价"])
        embedding = AsyncMock(return_value=[0.1])
        context = {
            "embedding_client": Mock(aembed_query=embedding),
            "column_qdrant_repository": Mock(
                search=AsyncMock(return_value=[first, first, second])
            ),
            "metric_qdrant_repository": Mock(search=AsyncMock(return_value=[wrong])),
            "metadata_es_repository": Mock(
                search_columns=AsyncMock(return_value=[second]),
                search_metrics=AsyncMock(return_value=[wrong]),
            ),
            "value_es_repository": Mock(
                search=AsyncMock(
                    return_value=[
                        ValueInfo(
                            "orders.order_status.delivered",
                            "delivered",
                            "orders.order_status",
                        )
                    ]
                )
            ),
        }
        result = await HybridRetriever(context).retrieve(
            "分析卖家的销售额", plan={"metrics": ["gmv"]}, keywords=["卖家", "GMV"]
        )
        embedding.assert_awaited_once()
        self.assertEqual(result.embedding, [0.1])
        self.assertEqual(result.metrics[0].id, "GMV")
        self.assertEqual([item.id for item in result.columns], [second.id, first.id])
        self.assertEqual(len(result.values), 1)

    async def test_vector_and_reranker_failure_preserve_lexical_results(self):
        expected = column("orders.order_id")
        context = {
            "embedding_client": Mock(
                aembed_query=AsyncMock(side_effect=TimeoutError())
            ),
            "metadata_es_repository": Mock(
                search_columns=AsyncMock(return_value=[expected]),
                search_metrics=AsyncMock(return_value=[]),
            ),
            "reranker": AsyncMock(side_effect=ValueError()),
        }
        result = await HybridRetriever(
            context, RetrievalConfig(enable_reranker=True)
        ).retrieve("订单")
        self.assertEqual(result.columns, [expected])
        self.assertIn("embedding", result.trace["degraded"])
        self.assertIn("columns_reranker", result.trace["degraded"])

    async def test_exact_aliases_are_available_without_indexes(self):
        result = await HybridRetriever({}).retrieve("商品销售额")
        self.assertEqual(result.metrics[0].id, "GMV")

    async def test_removed_schema_entities_cannot_enter_final_context(self):
        valid = column("orders.order_id")
        stale = column("legacy_demo.total")
        metadata = Mock(
            search_columns=AsyncMock(return_value=[stale, valid]),
            search_metrics=AsyncMock(return_value=[]),
        )
        result = await HybridRetriever({"metadata_es_repository": metadata}).retrieve(
            "订单"
        )
        self.assertEqual(result.columns, [valid])
