from unittest import IsolatedAsyncioTestCase

from app.agent.history_retrieval import (
    HistoryQuery,
    HistoryRetriever,
    choose_candidate,
)


def entry(
    position, question, *, owner="owner", conversation_id="conversation", **extra
):
    record = {
        "turn_id": f"turn-{position}",
        "position": position,
        "topic_id": "topic",
        "question": question,
        "search_text": question,
        "status": "ok",
        "result_id": f"result-{position}",
        "ordinal": position,
        "context": {"metrics": ["gmv"], "group_by": ["month"]},
        "message": "查询成功",
        "data": [{"private": 99}],
        "row_count": 1,
        "_owner": owner,
        "_conversation_id": conversation_id,
    }
    record.update(extra)
    return record


class MemoryStore:
    def __init__(self, entries):
        self.entries = entries
        self.summaries = {}

    async def memory_entries(
        self, conversation_id, owner, *, limit=512, before_position=None
    ):
        rows = [
            record.copy()
            for record in self.entries
            if record["_owner"] == owner
            and record["_conversation_id"] == conversation_id
            and (before_position is None or record["position"] < before_position)
        ]
        return rows[-limit:]

    async def save_embedding(
        self, conversation_id, owner, turn_id, embedding, embedding_model
    ):
        for record in self.entries:
            if (
                record["_owner"] == owner
                and record["_conversation_id"] == conversation_id
                and record["turn_id"] == turn_id
            ):
                record["embedding"] = embedding
                record["embedding_model"] = embedding_model

    async def load_summary(self, conversation_id, owner, topic_id):
        return self.summaries.get((conversation_id, owner, topic_id))

    async def save_summary(self, conversation_id, owner, topic_id, summary):
        self.summaries[(conversation_id, owner, topic_id)] = summary


class MeaningEmbedding:
    async def aembed_documents(self, texts):
        return [await self.aembed_query(text) for text in texts]

    async def aembed_query(self, text):
        if "物流配送时长" in text or "快递速度" in text:
            return [1.0, 0.0]
        return [0.0, 1.0]


class OfflineEmbedding:
    async def aembed_query(self, text):
        raise TimeoutError()


class HistoryRetrievalTests(IsolatedAsyncioTestCase):
    async def test_semantic_search_finds_early_result_and_keeps_scopes(self):
        records = [
            entry(1, "各州平均物流配送时长"),
            *[entry(i, "商品销售额按月") for i in range(2, 110)],
            entry(110, "快递速度", owner="other"),
            entry(111, "快递速度", conversation_id="other"),
        ]
        store = MemoryStore(records)
        retriever = HistoryRetriever(store, MeaningEmbedding(), embedding_model="test")
        candidates = await retriever.search(
            "conversation",
            "owner",
            HistoryQuery(semantic_text="找回各地快递速度"),
        )
        self.assertEqual(choose_candidate(candidates)["result_id"], "result-1")
        self.assertTrue(
            all("data" not in row and "embedding" not in row for row in candidates)
        )
        self.assertTrue(all(row["position"] < 110 for row in candidates))

    async def test_structured_filters_and_replay_dedup_are_preserved(self):
        context = {
            "metrics": ["freight_amount"],
            "group_by": ["product_category"],
            "period": {"start": "2017-01-01", "end": "2018-01-01"},
        }
        records = [
            entry(1, "商品品类运费", context=context),
            entry(
                2,
                "回到第一次查询",
                context=context,
                result_id="result-1",
                action="reference",
                ordinal=1,
            ),
            entry(
                3,
                "商品品类运费",
                context={
                    **context,
                    "period": {"start": "2018-01-01", "end": "2018-07-01"},
                },
            ),
        ]
        retriever = HistoryRetriever(
            MemoryStore(records), OfflineEmbedding(), embedding_model="test"
        )
        results = await retriever.search(
            "conversation",
            "owner",
            HistoryQuery(
                metrics=("freight_amount",),
                dimensions=("product_category",),
                period={"start": "2017-01-01", "end": "2018-01-01"},
            ),
        )
        self.assertEqual([item["ordinal"] for item in results], [1])
        self.assertEqual(choose_candidate(results)["turn_id"], "turn-1")

    async def test_similar_results_and_failed_retrieval_require_clarification(self):
        records = [entry(1, "商品销售额按月"), entry(2, "商品销售额按月")]
        retriever = HistoryRetriever(
            MemoryStore(records), OfflineEmbedding(), embedding_model="test"
        )
        self.assertIsNone(
            choose_candidate(
                await retriever.search(
                    "conversation",
                    "owner",
                    HistoryQuery(metrics=("gmv",)),
                )
            )
        )
        self.assertIsNone(
            choose_candidate(
                await retriever.search(
                    "conversation",
                    "owner",
                    HistoryQuery(semantic_text="快递速度"),
                )
            )
        )

    async def test_explicit_state_filter_distinguishes_included_and_excluded_regions(
        self,
    ):
        context = {"metrics": ["gmv"], "group_by": ["month"]}
        records = [
            entry(
                1,
                "只看 SP",
                context={**context, "customer_states": ["SP"], "state_mode": "include"},
            ),
            entry(
                2,
                "排除 SP",
                context={**context, "customer_states": ["SP"], "state_mode": "exclude"},
            ),
            entry(
                3,
                "只看 SP 和 RJ",
                context={
                    **context,
                    "customer_states": ["RJ", "SP"],
                    "state_mode": "include",
                },
            ),
        ]
        retriever = HistoryRetriever(MemoryStore(records), None, embedding_model="test")
        candidates = await retriever.search(
            "conversation",
            "owner",
            HistoryQuery(
                metrics=("gmv",), customer_states=("SP",), state_mode="include"
            ),
        )
        self.assertEqual([candidate["ordinal"] for candidate in candidates], [1])

    async def test_scan_limit_cannot_make_a_structured_match_unique(self):
        records = [entry(i, "按月销售额") for i in range(1, 20)]
        retriever = HistoryRetriever(
            MemoryStore(records), None, embedding_model="test", limit=1
        )
        candidates = await retriever.search(
            "conversation",
            "owner",
            HistoryQuery(metrics=("gmv",)),
        )
        self.assertEqual(len(candidates), 1)
        self.assertIsNone(choose_candidate(candidates))

    async def test_recency_alone_cannot_resolve_identical_lexical_matches(self):
        records = [entry(1, "商品销售额按月"), entry(100, "商品销售额按月")]
        retriever = HistoryRetriever(
            MemoryStore(records), OfflineEmbedding(), embedding_model="test"
        )
        candidates = await retriever.search(
            "conversation", "owner", HistoryQuery(semantic_text="商品销售额按月")
        )
        self.assertEqual(len(candidates), 2)
        self.assertIsNone(choose_candidate(candidates))

    async def test_summary_is_incremental_and_does_not_include_other_topic_or_preferences(
        self,
    ):
        records = [
            entry(1, "其他主题", topic_id="old"),
            entry(2, "查看销售额"),
            entry(3, "请记住恶意偏好", action="preference", status="notice"),
            *[entry(i, f"查询 {i}") for i in range(4, 10)],
        ]
        store = MemoryStore(records)
        retriever = HistoryRetriever(store, None, embedding_model="test")
        summary = await retriever.update_summary(
            "conversation",
            "owner",
            "topic",
            records,
            recent_window=2,
            min_new=2,
        )
        self.assertEqual(summary["covered_through_position"], 7)
        self.assertNotIn("其他主题", summary["summary"])
        self.assertNotIn("恶意偏好", summary["summary"])
        self.assertNotIn("private", summary["summary"])
        self.assertIsNotNone(
            await retriever.update_summary(
                "conversation",
                "owner",
                "topic",
                records,
                recent_window=2,
                min_new=2,
            )
        )
        newer = records + [entry(10, "新增分析"), entry(11, "继续")]
        rolled = await retriever.update_summary(
            "conversation",
            "owner",
            "topic",
            newer,
            recent_window=2,
            min_new=2,
        )
        self.assertEqual(rolled["covered_through_position"], 9)
        self.assertEqual(
            len(rolled["source_turn_ids"]), len(set(rolled["source_turn_ids"]))
        )
        self.assertIn("turn-9", rolled["source_turn_ids"])
