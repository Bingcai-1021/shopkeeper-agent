"""
字段取值 ES 仓储

把字段真实取值组织成 Elasticsearch 全文索引，并提供索引创建 批量写入和关键词检索能力

Service 层负责决定哪些字段需要同步
Repository 只关心索引是否存在 ValueInfo 如何写进 ES 以及如何按关键词召回
"""

from dataclasses import asdict
from uuid import uuid4

from elasticsearch import AsyncElasticsearch

from app.conf.app_config import app_config
from app.entities.value_info import ValueInfo
from app.repositories.es.metadata_es_repository import text_field
from app.repositories.es.value_aliases import aliases_for


class ValueESRepository:
    """负责字段取值全文索引的创建 写入和基础检索"""

    # value 字段使用 IK 分词，这样地区 会员等级 品类等中文值才能按全文方式检索
    index_mappings = {
        "dynamic": False,
        "properties": {
            "id": {"type": "keyword"},
            "value": {
                "type": "text",
                "analyzer": "ik_max_word",
                "search_analyzer": "ik_max_word",
            },
            "column_id": {"type": "keyword"},
            "canonical": {"type": "keyword"},
            "aliases": text_field(),
            "generation": {"type": "keyword"},
        },
    }

    def __init__(self, client: AsyncElasticsearch):
        self.client = client
        self.index_name = app_config.es.index_name

    async def ensure_index(self):
        """确保字段取值索引已经创建好"""
        if not await self.client.indices.exists(index=self.index_name):
            await self.client.indices.create(
                index=self.index_name, mappings=self.index_mappings
            )
        else:
            await self.client.indices.put_mapping(
                index=self.index_name,
                properties={
                    key: self.index_mappings["properties"][key]
                    for key in ("canonical", "aliases", "generation")
                },
            )

    async def index(self, value_infos: list[ValueInfo], batch_size=500, *, replace_columns=None):
        """分批写入字段取值，避免一次 bulk 过大"""
        if not value_infos and not replace_columns:
            return
        generation = uuid4().hex

        for i in range(0, len(value_infos), batch_size):
            batch_value_infos = value_infos[i : i + batch_size]
            batch_operations = []
            for value_info in batch_value_infos:
                # 用 ValueInfo.id 作为文档 id，这样重复构建时会覆盖同一条值记录
                batch_operations.append(
                    {"index": {"_index": self.index_name, "_id": value_info.id}}
                )
                batch_operations.append({
                    **asdict(value_info),
                    "canonical": value_info.value,
                    "aliases": aliases_for(value_info.column_id, value_info.value),
                    "generation": generation,
                })
            response = await self.client.bulk(operations=batch_operations)
            if response["errors"]:
                failures = sum("error" in item["index"] for item in response["items"])
                raise RuntimeError(f"Elasticsearch 索引 {self.index_name} 写入失败：{failures} 条")
        await self.client.indices.refresh(index=self.index_name)
        if replace_columns:
            await self.client.delete_by_query(
                index=self.index_name, refresh=True, conflicts="abort",
                query={"bool": {
                    "filter": [{"terms": {"column_id": sorted(replace_columns)}}],
                    "must_not": [{"term": {"generation": generation}}],
                }},
            )

    async def search(
        self, keyword: str, score_threshold: float = 0.6, limit: int = 20
    ) -> list[ValueInfo]:
        """按关键词全文检索字段取值，并还原为 ValueInfo 实体"""

        resp = await self.client.search(
            index=self.index_name,
            # value 字段启用了 IK 分词，match 查询可以处理中文短语和枚举值匹配
            query={"bool": {"minimum_should_match": 1, "should": [
                {"term": {"canonical": {"value": keyword, "boost": 15, "case_insensitive": True}}},
                {"term": {"aliases.exact": {"value": keyword, "boost": 12, "case_insensitive": True}}},
                {"multi_match": {"query": keyword, "fields": ["value^3", "aliases^3"]}},
            ]}},
            size=min(limit, 100),
            sort=[{"_score": "desc"}, {"id": "asc"}],
            # 过滤掉相关度过低的命中，避免把明显无关的取值带入后续上下文
            min_score=score_threshold,
        )
        # ES 文档 _source 中保存的是 ValueInfo 的字段结构，业务层继续使用实体对象
        return [
            ValueInfo(**{key: hit["_source"][key] for key in ("id", "value", "column_id")})
            for hit in resp["hits"]["hits"]
        ]
