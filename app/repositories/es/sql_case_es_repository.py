"""BM25 index of explicitly verified SQL examples. Stores only candidate identifiers."""

from uuid import uuid4

from app.agent.sql_cases import (
    SQLCase,
    current_sql_case_fingerprint,
    is_evaluation_duplicate,
)


class SQLCaseESIndex:
    def __init__(self, client, index_name: str = "olist_sql_cases_v1"):
        self.client = client
        self.index_name = index_name

    async def ensure_index(self):
        if not await self.client.indices.exists(index=self.index_name):
            await self.client.indices.create(
                index=self.index_name,
                mappings={
                    "dynamic": False,
                    "properties": {
                        "case_id": {"type": "keyword"},
                        "revision": {"type": "integer"},
                        "fingerprint": {"type": "keyword"},
                        "generation": {"type": "keyword"},
                        "family": {"type": "keyword"},
                        "split": {"type": "keyword"},
                        "question": {"type": "text", "analyzer": "ik_max_word"},
                        "description": {"type": "text", "analyzer": "ik_max_word"},
                    },
                },
            )

    async def replace(self, cases: list[SQLCase], *, fingerprint: str):
        if fingerprint != current_sql_case_fingerprint():
            raise ValueError("不能索引过期的 SQL 案例。")
        await self.ensure_index()
        generation = uuid4().hex
        eligible = [
            case
            for case in cases
            if case.status == "verified"
            and case.evidence
            and case.reviewer
            and case.fingerprint == fingerprint
            and case.split == "train"
            and not is_evaluation_duplicate(case.question, case.family)
        ]
        for offset in range(0, len(eligible), 100):
            operations = []
            for case in eligible[offset : offset + 100]:
                operations.extend(
                    (
                        {"index": {"_index": self.index_name, "_id": str(case.id)}},
                        {
                            "case_id": str(case.id),
                            "revision": case.revision,
                            "fingerprint": fingerprint,
                            "generation": generation,
                            "family": case.family,
                            "split": case.split,
                            "question": case.question,
                            "description": case.description,
                        },
                    )
                )
            result = await self.client.bulk(operations=operations, refresh=True)
            if result["errors"]:
                raise RuntimeError("SQL 案例 BM25 索引写入失败。")
        await self.client.delete_by_query(
            index=self.index_name,
            refresh=True,
            conflicts="abort",
            query={"bool": {"must_not": [{"term": {"generation": generation}}]}},
        )

    async def search(
        self, question: str, *, fingerprint: str, limit: int = 20
    ) -> list[dict]:
        if not question.strip() or limit < 1:
            return []
        result = await self.client.search(
            index=self.index_name,
            size=min(limit, 100),
            query={
                "bool": {
                    "filter": [
                        {"term": {"fingerprint": fingerprint}},
                        {"term": {"split": "train"}},
                    ],
                    "must": [
                        {
                            "multi_match": {
                                "query": question,
                                "fields": ["question^3", "description"],
                            }
                        }
                    ],
                }
            },
            source_includes=["case_id", "revision", "fingerprint"],
        )
        return [hit["_source"] for hit in result["hits"]["hits"]]
