"""
问数查询服务

负责把 API 层传入的自然语言问题转换成一次 LangGraph 工作流执行：
创建初始 State、组装 Runtime Context、消费 graph.astream 的流式输出，
并统一包装成 SSE 文本返回给路由层。
"""

import asyncio
import json
from collections.abc import Callable
from datetime import date

from langchain_huggingface import HuggingFaceEndpointEmbeddings

from app.agent.context import DataAgentContext
from app.agent.graph import graph
from app.agent.nodes.hybrid_recall import make_retriever
from app.agent.query_context import QueryContext
from app.agent.query_router import rag_scope_issue
from app.agent.sql_cases import SQLCaseRetriever
from app.agent.state import DataAgentState
from app.conf.app_config import app_config
from app.core.log import logger
from app.repositories.es.metadata_es_repository import MetadataESRepository
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.dw.scoped_olist_query import (
    ROW_LIMIT,
    InvalidExploration,
    ScopedOlistRepository,
)
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository


class QueryService:
    """封装一次问数查询所需的业务编排逻辑"""

    def __init__(
        self,
        meta_mysql_repository: MetaMySQLRepository,
        embedding_client: HuggingFaceEndpointEmbeddings,
        dw_mysql_repository: DWMySQLRepository,
        column_qdrant_repository: ColumnQdrantRepository,
        metric_qdrant_repository: MetricQdrantRepository,
        value_es_repository: ValueESRepository,
        sql_case_retriever: SQLCaseRetriever | None = None,
    ):
        # MySQL 仓储分别负责元数据补全和真实数仓环境信息读取
        self.meta_mysql_repository = meta_mysql_repository
        self.dw_mysql_repository = dw_mysql_repository

        # 召回链路依赖的向量检索、Embedding 和全文检索能力由依赖层注入
        self.embedding_client = embedding_client
        self.column_qdrant_repository = column_qdrant_repository
        self.metric_qdrant_repository = metric_qdrant_repository
        self.value_es_repository = value_es_repository
        self.metadata_es_repository = MetadataESRepository(value_es_repository.client)
        self.sql_case_retriever = sql_case_retriever

    def events(
        self,
        query: str,
        warehouse: DWMySQLRepository,
        *,
        sql_instructions: str = "",
        refresh_on_schema_error: bool = False,
        query_plan: dict | None = None,
        as_of: date | None = None,
    ):
        # State 只放会被图节点读写和合并的业务数据，外部工具对象不塞进 State
        state = DataAgentState(
            query=query,
            sql_instructions=sql_instructions,
            refresh_on_schema_error=refresh_on_schema_error,
            rag_mode=app_config.rag.mode,
        )
        if query_plan is not None:
            state["query_plan"] = query_plan
        if as_of is not None:
            state["as_of"] = as_of.isoformat()
        # Context 保存本次图执行需要复用的外部依赖，节点通过 runtime.context 读取
        context = DataAgentContext(
            column_qdrant_repository=self.column_qdrant_repository,
            embedding_client=self.embedding_client,
            metric_qdrant_repository=self.metric_qdrant_repository,
            value_es_repository=self.value_es_repository,
            meta_mysql_repository=self.meta_mysql_repository,
            dw_mysql_repository=warehouse,
            metadata_es_repository=self.metadata_es_repository,
        )
        if getattr(self, "sql_case_retriever", None) is not None:
            context["sql_case_retriever"] = self.sql_case_retriever
        return graph.astream(input=state, context=context, stream_mode="custom")

    async def explore(
        self,
        plan: QueryContext,
        emit: Callable[[dict], None],
        *,
        as_of: date | None = None,
    ) -> tuple[list[dict], dict]:
        if not plan.exploration:
            raise InvalidExploration("查询缺少分析目标")
        if issue := rag_scope_issue(plan):
            raise InvalidExploration(issue)
        warehouse = ScopedOlistRepository(self.dw_mysql_repository.session, plan)
        grouping = (
            "、".join(
                (
                    *plan.group_by,
                    *((plan.dynamic_dimension,) if plan.dynamic_dimension else ()),
                )
            )
            or "按任务要求"
        )
        filters = "下单日期、买家州"
        if plan.order_statuses:
            filters += "、订单状态"
        instructions = (
            f"{filters}筛选由系统统一添加，生成 SQL 时省略这些筛选。"
            f"结构化分组：{grouping}。"
            "输出一条以 orders 为主表的 MySQL SELECT，允许 JOIN 和聚合。"
            "分组列请同时出现在 SELECT 与 GROUP BY；按月或季度分组时同时按年份分组。"
            "分析日期采用自然日，业务口径遵循检索结果。所有查询指标须用真实字段计算，"
            "禁止用 NULL 占位或省略指标。不得直接连接多个订单明细表。"
        )
        if plan.sort:
            instructions += f"排序指标 {plan.sort.metric} 必须作为独立列返回。"
        if plan.limit is not None:
            instructions += "结果条数由系统设置，生成 SQL 时省略 LIMIT。"
        logger.info(
            "进入 RAG 查询：{}；结构化范围：{}",
            plan.exploration,
            plan.model_dump(exclude={"exploration"}),
        )
        async for event in self.events(
            plan.exploration,
            warehouse,
            sql_instructions=instructions,
            refresh_on_schema_error=True,
            query_plan=plan.model_dump(mode="json"),
            as_of=as_of,
        ):
            if event["type"] == "result":
                rows = event["data"]
                return rows[:ROW_LIMIT], {
                    "sql": warehouse.executed_sql,
                    "engine": "rag",
                    "truncated": len(rows) > ROW_LIMIT,
                    **{
                        key: event[key]
                        for key in ("retrieval_trace", "case_trace", "sql_trace")
                        if key in event
                    },
                }
            emit(event)
        raise RuntimeError("复杂查询未返回结果")

    async def lookup_knowledge(self, question: str) -> dict | None:
        """Retrieve related definitions without running the SQL generation graph."""
        try:
            result = await make_retriever({
                "embedding_client": self.embedding_client,
                "metric_qdrant_repository": self.metric_qdrant_repository,
                "column_qdrant_repository": self.column_qdrant_repository,
                "metadata_es_repository": self.metadata_es_repository,
            }, "reranked").retrieve(question)
            metrics, columns = result.metrics[:3], result.columns[:3]
        except Exception as error:
            logger.warning("Knowledge retrieval unavailable: {}", type(error).__name__)
            return None
        facts = {
            item.id: f"{item.name}\n{item.description}" for item in [*metrics, *columns]
        }
        if not facts:
            return None
        return {
            "message": "找到以下相关业务定义。\n\n" + "\n\n".join(facts.values()),
            "sources": list(facts),
        }

    async def query(self, query: str):
        """Compatibility endpoint using the same validated query routes as a conversation."""

        try:
            from app.agent.conversation_graph import conversation_graph, interpret_query

            async def no_history(_reference):
                return None

            outcome = None
            async with asyncio.timeout(90):
                async for mode, chunk in conversation_graph.astream(
                    {"query": query, "previous": QueryContext(), "is_pending": False, "as_of": date.today()},
                    context={
                        "warehouse": self.dw_mysql_repository.session,
                        "resolver": interpret_query,
                        "explore": self.explore,
                        "lookup_knowledge": self.lookup_knowledge,
                        "load_result": no_history,
                    },
                    stream_mode=["values", "custom"],
                ):
                    if mode == "custom":
                        yield f"data: {json.dumps(chunk, ensure_ascii=False, default=str)}\n\n"
                    else:
                        outcome = chunk.get("outcome", outcome)
            if outcome and outcome["status"] in ("ok", "empty"):
                event = {"type": "result", "data": outcome.get("data", [])}
            else:
                event = {"type": "error", "message": (outcome or {}).get("message", "查询未完成。")}
            yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
        except Exception as e:
            # 流式接口已经开始返回后不能再改 HTTP 状态码，因此把异常也包装成一条 SSE 消息
            error = {"type": "error", "message": str(e)}
            yield f"data: {json.dumps(error, ensure_ascii=False, default=str)}\n\n"
