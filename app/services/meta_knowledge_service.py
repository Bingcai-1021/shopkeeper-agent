"""
元数据知识构建服务

负责组织元数据知识库构建的核心业务流程，位于脚本入口和仓储层之间
一方面接收配置文件，另一方面协调元数据库和数仓查询仓储

当前这条主线已经覆盖表字段入库 字段向量索引 字段取值全文索引
以及指标入库和指标向量索引构建逻辑
"""

import json
import uuid
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from langchain_huggingface import HuggingFaceEndpointEmbeddings
from omegaconf import OmegaConf

from app.conf.meta_config import MetaConfig, MetricConfig
from app.core.log import logger
from app.entities.column_info import ColumnInfo
from app.entities.column_metric import ColumnMetric
from app.entities.metric_info import MetricInfo
from app.entities.table_info import TableInfo
from app.entities.value_info import ValueInfo
from app.repositories.es.metadata_es_repository import MetadataESRepository
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository


class MetaKnowledgeService:
    """负责串联元数据知识库构建流程的应用服务"""

    def __init__(
        self,
        meta_mysql_repository: MetaMySQLRepository,
        dw_mysql_repository: DWMySQLRepository,
        column_qdrant_repository: ColumnQdrantRepository,
        embedding_client: HuggingFaceEndpointEmbeddings,
        value_es_repository: ValueESRepository,
        metric_qdrant_repository: MetricQdrantRepository,
    ):
        # meta repository 负责结构化元数据的落库
        self.meta_mysql_repository: MetaMySQLRepository = meta_mysql_repository
        # dw repository 负责到数仓中读取真实表结构和示例值
        self.dw_mysql_repository: DWMySQLRepository = dw_mysql_repository
        # 字段向量集合的创建和写入统一交给 Qdrant Repository
        self.column_qdrant_repository: ColumnQdrantRepository = column_qdrant_repository
        # 向量化动作放在 Service 层
        self.embedding_client: HuggingFaceEndpointEmbeddings = embedding_client
        # 字段值全文索引的写入统一交给 ES Repository
        self.value_es_repository: ValueESRepository = value_es_repository
        self.metadata_es_repository = MetadataESRepository(value_es_repository.client)
        # 指标向量集合和字段向量集合分开管理，便于后续按对象类型独立召回
        self.metric_qdrant_repository: MetricQdrantRepository = metric_qdrant_repository

    async def _save_tables_to_meta_db(
        self, meta_config: MetaConfig
    ) -> list[ColumnInfo]:
        """把配置里的表字段信息补齐后写入 Meta MySQL"""
        table_infos: list[TableInfo] = []
        column_infos: list[ColumnInfo] = []

        for table in meta_config.tables:
            # 先把配置里的表定义整理成业务实体，后面统一交给 Meta Repository 落库
            table_info = TableInfo(
                id=table.name,
                name=table.name,
                role=table.role,
                description=table.description,
            )
            table_infos.append(table_info)

            # 字段类型属于数仓里的真实信息，所以这里仍然要回到 DW 查询
            column_types = await self.dw_mysql_repository.get_column_types(table.name)

            for column in table.columns:
                # 这里只拿少量示例值，目的是让字段元数据更容易被人和模型理解
                column_values = await self.dw_mysql_repository.get_column_values(
                    table.name, column.name
                )
                # 字段 id 使用 table.column 形式，后续在向量索引和全文索引里都会复用
                column_info = ColumnInfo(
                    id=f"{table.name}.{column.name}",
                    name=column.name,
                    type=column_types[column.name],
                    role=column.role,
                    examples=[
                        value.isoformat() if isinstance(value, date)
                        else str(value) if isinstance(value, Decimal)
                        else value
                        for value in column_values if value is not None
                    ],
                    description=column.description,
                    alias=column.alias,
                    table_id=table.name,
                )
                column_infos.append(column_info)

        async with self.meta_mysql_repository.session.begin():
            await self.meta_mysql_repository.upsert_schema(table_infos, column_infos)

        return column_infos

    async def _save_column_info_to_qdrant(self, column_infos: list[ColumnInfo]):
        """把字段元数据继续推进成可语义检索的 Qdrant 向量点"""
        """分别将字段名、描述、字段别名转成向量"""
        await self.column_qdrant_repository.ensure_collection()

        points: list[dict] = []
        for column_info in column_infos:
            payload = asdict(column_info)
            texts = (column_info.name, column_info.description, *column_info.alias)
            for embedding_text in dict.fromkeys(texts):
                point_key = json.dumps((column_info.id, embedding_text))
                points.append(
                    {
                        "id": uuid.uuid5(uuid.NAMESPACE_OID, point_key),
                        "embedding_text": embedding_text,
                        "payload": payload,
                    }
                )

        # 先把待向量化文本抽出来，再分批调用 Embedding 服务
        # 这样更容易控制单次请求大小
        embeddings: list[list[float]] = []
        embedding_texts = [point["embedding_text"] for point in points]
        embedding_batch_size = 20
        for i in range(0, len(embedding_texts), embedding_batch_size):
            batch_embedding_texts = embedding_texts[i : i + embedding_batch_size]
            batch_embeddings = await self.embedding_client.aembed_documents(
                batch_embedding_texts
            )
            embeddings.extend(batch_embeddings)

        ids = [point["id"] for point in points]
        payloads = [point["payload"] for point in points]

        await self.column_qdrant_repository.upsert(ids, embeddings, payloads, replace_existing=True)

    async def _save_value_info_to_es(
        self, meta_config: MetaConfig, column_infos: list[ColumnInfo]
    ):
        """把允许同步的字段真实取值写入 Elasticsearch 全文索引"""
        await self.value_es_repository.ensure_index()

        # 不是所有字段都要同步真实值，是否同步由配置里的 sync 显式控制
        column2sync: dict[str, bool] = {}
        for table in meta_config.tables:
            for column in table.columns:
                column2sync[f"{table.name}.{column.name}"] = column.sync

        value_infos: list[ValueInfo] = []
        for column_info in column_infos:
            sync = column2sync[column_info.id]
            if sync:
                # 这里拿的是字段真实值全集，不再是第 8 章里的少量 examples
                current_column_values = (
                    await self.dw_mysql_repository.get_column_values(
                        column_info.table_id, column_info.name, 100000
                    )
                ) # limit应该是100000，不再是做示例了，而且要获得这个全部的字段取值，从而使用Elasticserach
                current_values_infos = [
                    ValueInfo(
                        id=f"{column_info.id}.{current_column_value}",
                        value=str(current_column_value),
                        column_id=column_info.id,
                    )
                    for current_column_value in current_column_values
                    if current_column_value is not None
                ]
                value_infos.extend(current_values_infos)

        # A configured column with an empty value set (or newly disabled sync)
        # still needs its previously indexed values invalidated.
        await self.value_es_repository.index(
            value_infos, replace_columns=set(column2sync)
        )

    def _build_metric_infos(self, metrics: list[MetricConfig]) -> list[MetricInfo]:
        """从指标配置生成可持久化和召回的指标信息"""
        metric_infos: list[MetricInfo] = []

        for metric in metrics:
            relevant_columns = list(metric.relevant_columns)
            if metric.semantics is not None:
                relevant_columns.extend([
                    metric.semantics.aggregation.column,
                    metric.semantics.time_column,
                ])
            relevant_columns = list(dict.fromkeys(relevant_columns))
            # MetricInfo 表达指标本身，当前直接用指标名作为稳定业务 id
            metric_info = MetricInfo(
                id=metric.name,
                name=metric.name,
                description=metric.description,
                relevant_columns=relevant_columns,
                alias=metric.alias,
            )
            metric_infos.append(metric_info)

        return metric_infos

    async def _embed_metrics(
        self, metric_infos: list[MetricInfo]
    ) -> tuple[list[str], list[list[float]], list[dict]]:
        """为指标名称、描述和别名生成带稳定 ID 的向量点"""
        points: list[dict] = []
        for metric_info in metric_infos:
            payload = asdict(metric_info)
            texts = (metric_info.name, metric_info.description, *metric_info.alias)
            for embedding_text in dict.fromkeys(texts):
                point_key = json.dumps((metric_info.id, embedding_text))
                points.append(
                    {
                        "id": str(uuid.uuid5(uuid.NAMESPACE_OID, point_key)),
                        "embedding_text": embedding_text,
                        "payload": payload,
                    }
                )

        # 先把待向量化文本抽出来，再分批调用 Embedding 服务
        # 返回的 embeddings 要继续和前面的 id payload 按顺序对齐
        embeddings: list[list[float]] = []
        embedding_texts = [point["embedding_text"] for point in points]
        embedding_batch_size = 20
        for i in range(0, len(embedding_texts), embedding_batch_size):
            batch_embedding_texts = embedding_texts[i : i + embedding_batch_size]
            batch_embeddings = await self.embedding_client.aembed_documents(
                batch_embedding_texts
            )
            embeddings.extend(batch_embeddings)

        ids = [point["id"] for point in points]
        payloads = [point["payload"] for point in points]

        return ids, embeddings, payloads

    async def _save_metrics(self, metrics: list[MetricConfig]):
        metric_infos = self._build_metric_infos(metrics)
        column_metrics = [
            ColumnMetric(column_id=column_id, metric_id=metric.id)
            for metric in metric_infos
            for column_id in dict.fromkeys(metric.relevant_columns)
        ]
        points = await self._embed_metrics(metric_infos)
        await self.metric_qdrant_repository.ensure_collection()
        async with self.meta_mysql_repository.session.begin():
            await self.meta_mysql_repository.upsert_metrics(metric_infos, column_metrics)
            await self.metric_qdrant_repository.upsert(*points, replace_existing=True)
        await self.metadata_es_repository.index("metric", metric_infos)
        logger.info(f"已同步指标元数据和向量索引：{len(metric_infos)} 项")

    async def build(self, config_path: Path, *, metrics_only: bool = False):
        """读取配置并依次构建 Meta MySQL Qdrant 和 ES 中的元数据索引"""

        """把YAML转成Python配置对象"""
        context = OmegaConf.load(config_path)
        schema = OmegaConf.structured(MetaConfig)
        meta_config: MetaConfig = OmegaConf.to_object(OmegaConf.merge(schema, context))

        if metrics_only:
            if not meta_config.metrics:
                raise ValueError("配置中没有可同步的指标")
            names = {metric.name.casefold() for metric in meta_config.metrics}
            if len(names) != len(meta_config.metrics):
                raise ValueError("指标配置包含重复名称")

        # 根据配置文件判断后续要进入哪条构建链路
        if meta_config.tables and not metrics_only:
            # 将表信息和字段信息保存到 Meta MySQL
            column_infos = await self._save_tables_to_meta_db(meta_config)
            logger.info("保存表信息和字段信息到 Meta MySQL")
            # 对字段信息建立向量索引
            await self._save_column_info_to_qdrant(column_infos)
            await self.metadata_es_repository.index(
                "column", column_infos,
                table_context={table.name: f"{table.name} {table.description}" for table in meta_config.tables},
                replace_tables=True,
            )
            logger.info("为字段信息建立向量索引")
            # 对指定的维度字段取值建立全文索引
            await self._save_value_info_to_es(meta_config, column_infos)
            logger.info("为字段取值建立全文索引")

        # 根据配置文件同步指定的指标信息
        if meta_config.metrics:
            await self._save_metrics(meta_config.metrics)
