"""
表信息过滤节点

负责在合并后的候选表结构中筛选出当前问题真正需要的表和字段
这里让大模型只返回“保留哪些表和字段”的选择结果，真正的结构裁剪仍由程序完成
"""

from langchain_core.output_parsers import JsonOutputParser
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.context_budget import (
    build_prompt_context,
    invoke_model,
    protected_tables,
    rag_input,
    schema_context,
)
from app.agent.llm import llm
from app.agent.state import DataAgentState, TableInfoState
from app.core.log import logger


async def filter_table(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """根据用户问题裁剪候选表结构上下文"""

    writer = runtime.stream_writer
    step = "过滤表信息"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        table_infos: list[TableInfoState] = state["table_infos"]

        # table_infos 是嵌套结构，转成 YAML 后更适合放进提示词，也保留中文字段说明
        schema, examples = schema_context(table_infos, state.get("retrieved_value_infos"))
        packed = build_prompt_context(
            "filter",
            "filter_table_info",
            {**rag_input(state), "table_infos": schema},
            {"field_examples": examples},
        )
        response = await invoke_model("filter", llm, packed.messages)
        result = await JsonOutputParser().ainvoke(response)
        if not isinstance(result, dict) or any(
            not isinstance(columns, list) or any(not isinstance(column, str) for column in columns)
            for columns in result.values()
        ):
            raise ValueError("无效的候选表字段选择")
        filtered_table_infos = protected_tables(table_infos, [], result)

        logger.info(
            f"过滤后的表信息：{[filtered_table_info['name'] for filtered_table_info in filtered_table_infos]}"
        )
        writer({"type": "progress", "step": step, "status": "success"})
        return {"table_infos": filtered_table_infos, "candidate_table_infos": table_infos}

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
