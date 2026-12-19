"""Keyword retrieval of the same metadata entities used by Qdrant."""

from dataclasses import asdict
from uuid import uuid4

from elasticsearch import AsyncElasticsearch

from app.conf.app_config import app_config
from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo


def text_field() -> dict:
    return {
        "type": "text",
        "analyzer": "ik_max_word",
        "fields": {"exact": {"type": "keyword", "ignore_above": 512}},
    }


class MetadataESRepository:
    """One BM25 index with independent column and metric namespaces."""

    def __init__(self, client: AsyncElasticsearch):
        self.client = client
        self.index_name = f"{app_config.es.index_name}_metadata_v1"

    async def ensure_index(self):
        if not await self.client.indices.exists(index=self.index_name):
            await self.client.indices.create(
                index=self.index_name,
                mappings={
                    "dynamic": False,
                    "properties": {
                        "kind": {"type": "keyword"},
                        "id": {"type": "keyword"},
                        "table_id": {"type": "keyword"},
                        "name": text_field(),
                        "alias": text_field(),
                        "description": text_field(),
                        "relevant_columns": text_field(),
                        "table_context": text_field(),
                        "generation": {"type": "keyword"},
                    },
                },
            )

    async def index(
        self,
        kind: str,
        entities: list,
        *,
        table_context=None,
        replace_tables: bool = False,
        batch_size: int = 100,
    ):
        if not entities:
            return
        await self.ensure_index()
        generation = uuid4().hex
        for offset in range(0, len(entities), batch_size):
            operations = []
            for entity in entities[offset : offset + batch_size]:
                payload = asdict(entity)
                payload.update(kind=kind, generation=generation)
                if kind == "column":
                    payload["table_context"] = (table_context or {}).get(
                        entity.table_id, ""
                    )
                operations.extend(
                    [
                        {
                            "index": {
                                "_index": self.index_name,
                                "_id": f"{kind}:{entity.id}",
                            }
                        },
                        payload,
                    ]
                )
            response = await self.client.bulk(operations=operations)
            if response["errors"]:
                raise RuntimeError(f"Failed to index {kind} metadata")
        await self.client.indices.refresh(index=self.index_name)
        # Replace only the explicitly refreshed scopes. Partial metadata builds
        # must not invalidate documents for untouched tables or metrics.
        field = "table_id" if kind == "column" and replace_tables else "id"
        ids = sorted({getattr(entity, field) for entity in entities})
        await self.client.delete_by_query(
            index=self.index_name,
            refresh=True,
            conflicts="abort",
            query={
                "bool": {
                    "filter": [{"term": {"kind": kind}}, {"terms": {field: ids}}],
                    "must_not": [{"term": {"generation": generation}}],
                }
            },
        )

    async def _search(self, kind: str, query: str, limit: int):
        query = query.strip()
        if not query or limit <= 0:
            return []
        result = await self.client.search(
            index=self.index_name,
            size=min(limit, 100),
            query={
                "bool": {
                    "filter": [{"term": {"kind": kind}}],
                    "minimum_should_match": 1,
                    "should": [
                        {
                            "term": {
                                "id": {
                                    "value": query,
                                    "boost": 15,
                                    "case_insensitive": True,
                                }
                            }
                        },
                        {
                            "term": {
                                "name.exact": {
                                    "value": query,
                                    "boost": 12,
                                    "case_insensitive": True,
                                }
                            }
                        },
                        {
                            "term": {
                                "alias.exact": {
                                    "value": query,
                                    "boost": 10,
                                    "case_insensitive": True,
                                }
                            }
                        },
                        {
                            "multi_match": {
                                "query": query,
                                "fields": [
                                    "name^4",
                                    "alias^4",
                                    "description",
                                    "relevant_columns",
                                    "table_context",
                                ],
                            }
                        },
                    ],
                }
            },
            sort=[{"_score": "desc"}, {"id": "asc"}],
        )
        cls = ColumnInfo if kind == "column" else MetricInfo
        fields = cls.__dataclass_fields__
        return [
            cls(
                **{key: value for key, value in hit["_source"].items() if key in fields}
            )
            for hit in result["hits"]["hits"]
        ]

    async def search_columns(self, query: str, limit: int = 20) -> list[ColumnInfo]:
        return await self._search("column", query, limit)

    async def search_metrics(self, query: str, limit: int = 20) -> list[MetricInfo]:
        return await self._search("metric", query, limit)
