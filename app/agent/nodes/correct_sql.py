"""
SQL 修正节点

负责在 SQL 校验失败后，结合原问题 原 SQL 数据库错误和完整上下文做最小必要修正
只有 validate_sql 写入错误信息时，LangGraph 才会进入这个分支
"""

import asyncio

import yaml
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import PromptTemplate
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.llm import llm
from app.agent.nodes.merge_retrieved_info import merge_retrieved_info
from app.agent.state import DataAgentState
from app.core.log import logger
from app.prompt.prompt_loader import load_prompt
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
            embedding = await runtime.context["embedding_client"].aembed_query(
                search_query
            )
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
                return {}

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
        # 校正 SQL 仍然需要完整上下文，避免模型只根据报错修语法却改丢业务语义
        table_infos = state["table_infos"]
        metric_infos = state["metric_infos"]
        date_info = state["date_info"]
        db_info = state["db_info"]
        query = state["query"]
        if instructions := state.get("sql_instructions"):
            query = f"{query}\n{instructions}"

        # sql 是待修正的候选 SQL，error 是数据库 explain 返回的具体错误信息
        sql = state["sql"]
        error = state["error"]

        prompt = PromptTemplate(
            template=load_prompt("correct_sql"),
            input_variables=[
                "table_infos",
                "metric_infos",
                "date_info",
                "db_info",
                "query",
                "sql",
                "error",
            ],
        )
        # 修正后的输出仍然是一条纯 SQL 文本，用来覆盖 state["sql"]
        output_parser = StrOutputParser()
        chain = prompt | llm | output_parser

        result = await chain.ainvoke(
            {
                # 与生成节点保持一致，用 YAML 向模型提供稳定 可读的结构化上下文
                "table_infos": yaml.dump(
                    table_infos, allow_unicode=True, sort_keys=False
                ),
                "metric_infos": yaml.dump(
                    metric_infos, allow_unicode=True, sort_keys=False
                ),
                "date_info": yaml.dump(date_info, allow_unicode=True, sort_keys=False),
                "db_info": yaml.dump(db_info, allow_unicode=True, sort_keys=False),
                "query": query,
                "sql": sql,
                "error": error,
            }
        )

        logger.info(f"校正后的SQL：{result}")
        writer({"type": "progress", "step": step, "status": "success"})
        return {"sql": result}
    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
