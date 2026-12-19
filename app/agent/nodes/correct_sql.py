"""
SQL 修正节点

负责在 SQL 校验失败后，结合原问题 原 SQL 数据库错误和完整上下文做最小必要修正
只有 validate_sql 写入错误信息时，LangGraph 才会进入这个分支
"""

import asyncio

from langchain_core.output_parsers import StrOutputParser
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.context_budget import invoke_model, sql_prompt_context
from app.agent.llm import llm
from app.agent.nodes.hybrid_recall import make_retriever, retrieval_mode
from app.agent.nodes.merge_retrieved_info import merge_retrieved_info
from app.agent.state import DataAgentState
from app.core.log import logger
from app.repositories.mysql.dw.scoped_olist_query import TABLES


async def refresh_sql_context(
    state: DataAgentState, runtime: Runtime[DataAgentContext]
):
    """Re-retrieve schema and definitions once using the failed query's error."""

    writer = runtime.stream_writer
    step = "补充检索业务口径"
    writer({"type": "progress", "step": step, "status": "running"})
    search_query = f"{state['query']}\n数据库字段、关联或分析口径：{state['error']}"
    logger.info("RAG 校正检索问题：{}", search_query)
    try:
        async with asyncio.timeout(12):
            trace = None
            if retrieval_mode(state) != "legacy" and runtime.context.get("metadata_es_repository") is not None:
                retrieved = await make_retriever(runtime.context, retrieval_mode(state)).retrieve(
                    search_query, plan=state.get("query_plan")
                )
                columns, metrics = retrieved.columns, retrieved.metrics
                trace = retrieved.trace
            else:
                embedding = await runtime.context["embedding_client"].aembed_query(search_query)
                columns, metrics = await asyncio.gather(
                    runtime.context["column_qdrant_repository"].search(embedding, limit=8),
                    runtime.context["metric_qdrant_repository"].search(embedding, limit=5),
                )
            logger.info(
                "RAG 校正检索候选字段：{}；指标：{}",
                [column.id for column in columns],
                [metric.name for metric in metrics],
            )
            if not columns and not metrics:
                writer({"type": "progress", "step": step, "status": "success"})
                return {"retrieval_trace": {**state.get("retrieval_trace", {}), "repair": trace}} if trace else {}

            refreshed = await merge_retrieved_info(
                {
                    **state,
                    "retrieved_column_infos": columns,
                    "retrieved_metric_infos": metrics,
                    "retrieved_value_infos": [],
                },
                runtime,
            )

        tables = {table["name"]: table for table in state["table_infos"]}
        for table in refreshed["table_infos"]:
            name = table["name"]
            if name not in TABLES:
                continue
            previous_columns = tables[name]["columns"] if name in tables else []
            columns_by_name = {
                column["name"]: column for column in previous_columns + table["columns"]
            }
            tables[name] = {**table, "columns": list(columns_by_name.values())}

        definitions = {
            metric["name"]: metric
            for metric in state["metric_infos"] + refreshed["metric_infos"]
        }
        logger.info(
            "RAG 校正匹配字段：{}；指标：{}",
            {
                name: [column["name"] for column in table["columns"]]
                for name, table in tables.items()
            },
            list(definitions),
        )
        writer({"type": "progress", "step": step, "status": "success"})
        return {
            "table_infos": list(tables.values()),
            "metric_infos": list(definitions.values()),
            **({"retrieval_trace": {**state.get("retrieval_trace", {}), "repair": trace}} if trace else {}),
        }
    except Exception as error:
        logger.warning(
            "RAG 补充检索失败，使用已有元数据校正 SQL：{}", type(error).__name__
        )
        writer({"type": "progress", "step": step, "status": "error"})
        return {}


async def correct_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """根据校验错误修正 SQL"""

    writer = runtime.stream_writer
    step = "校正SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        packed = await sql_prompt_context(
            "correct_sql", state, runtime.context.get("meta_mysql_repository")
        )
        response = await invoke_model("correct_sql", llm, packed.messages)
        result = await StrOutputParser().ainvoke(response)

        logger.info(f"校正后的SQL：{result}")
        writer({"type": "progress", "step": step, "status": "success"})
        return {"sql": result}
    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
