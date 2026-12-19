"""Vector index of explicitly approved SQL cases."""

from uuid import uuid4

from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PointStruct,
    VectorParams,
)

from app.agent.sql_cases import (
    SQLCase,
    current_sql_case_fingerprint,
    is_evaluation_duplicate,
)


class SQLCaseQdrantIndex:
    def __init__(
        self,
        client,
        *,
        embedding_size: int = 1024,
        collection_name: str = "olist_sql_cases_v1",
        score_threshold: float = 0.6,
    ):
        self.client = client
        self.embedding_size = embedding_size
        self.collection_name = collection_name
        self.score_threshold = score_threshold

    async def ensure_collection(self):
        if not await self.client.collection_exists(self.collection_name):
            await self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(
                    size=self.embedding_size, distance=Distance.COSINE
                ),
            )

    async def replace(
        self, cases: list[SQLCase], embedding_client, *, fingerprint: str
    ):
        if fingerprint != current_sql_case_fingerprint():
            raise ValueError("不能索引过期的 SQL 案例。")
        await self.ensure_collection()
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
        for offset in range(0, len(eligible), 32):
            batch = eligible[offset : offset + 32]
            vectors = await embedding_client.aembed_documents(
                [f"{case.question}\n{case.description}" for case in batch]
            )
            points = []
            for case, vector in zip(batch, vectors, strict=True):
                points.append(
                    PointStruct(
                        id=str(case.id),
                        vector=vector,
                        payload={
                            "case_id": str(case.id),
                            "revision": case.revision,
                            "fingerprint": fingerprint,
                            "generation": generation,
                            "family": case.family,
                            "split": case.split,
                        },
                    )
                )
            await self.client.upsert(
                collection_name=self.collection_name, points=points, wait=True
            )
        await self.client.delete(
            collection_name=self.collection_name,
            points_selector=FilterSelector(
                filter=Filter(
                    must_not=[
                        FieldCondition(
                            key="generation", match=MatchValue(value=generation)
                        ),
                    ]
                )
            ),
            wait=True,
        )

    async def search(
        self, embedding: list[float], *, fingerprint: str, limit: int = 20
    ) -> list[dict]:
        if not embedding or limit < 1:
            return []
        response = await self.client.query_points(
            collection_name=self.collection_name,
            query=embedding,
            limit=min(limit, 100),
            score_threshold=self.score_threshold,
            with_payload=["case_id", "revision", "fingerprint"],
            query_filter=Filter(
                must=[
                    FieldCondition(
                        key="fingerprint", match=MatchValue(value=fingerprint)
                    ),
                    FieldCondition(key="split", match=MatchValue(value="train")),
                ]
            ),
        )
        return [point.payload for point in response.points if point.payload]
