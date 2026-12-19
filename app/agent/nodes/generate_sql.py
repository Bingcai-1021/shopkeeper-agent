"""
SQL 生成节点

负责根据用户问题和前面整理出的表结构 指标 日期 数据库环境生成候选 SQL。
本节点只生成 SQL，不做校验和执行，后续会交给 validate_sql 和 run_sql 继续处理。
"""

from langchain_core.output_parsers import StrOutputParser
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.context_budget import invoke_model, sql_prompt_context
from app.agent.llm import llm
from app.agent.state import DataAgentState
from app.core.log import logger


async def generate_sql(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """基于已检索和过滤的上下文生成 SQL"""

    writer = runtime.stream_writer
    step = "生成SQL"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # 这些上下文都由前置节点准备完成，模型只在给定表 字段 指标口径范围内生成 SQL
        table_infos = state["table_infos"]
        metric_infos = state["metric_infos"]
        query = state["query"]
        if instructions := state.get("sql_instructions"):
            query = f"{query}\n{instructions}"
        logger.info(
            "SQL 生成问题：{}\n匹配字段：{}；指标：{}；取值命中字段：{}",
            query,
            {
                table["name"]: [column["name"] for column in table["columns"]]
                for table in table_infos
            },
            [metric["name"] for metric in metric_infos],
            sorted(
                {value.column_id for value in state.get("retrieved_value_infos", [])}
            ),
        )

        packed = await sql_prompt_context(
            "generate_sql", state, runtime.context.get("meta_mysql_repository")
        )
        response = await invoke_model("generate_sql", llm, packed.messages)
        result = await StrOutputParser().ainvoke(response)
        logger.info(f"生成的SQL：{result}")
        writer({"type": "progress", "step": step, "status": "success"})
        update = {"sql": result}
        if "case_trace" in state:
            trace = {**state["case_trace"], "injected": [
                item["case_id"] for item in packed.payload.get("sql_cases", [])
            ]}
            logger.info("SQL case context {}", trace)
            update["case_trace"] = trace
        return update

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
