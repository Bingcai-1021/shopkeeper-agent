"""
指标信息过滤节点

负责从合并后的候选指标中筛选出当前问题真正需要的指标
过滤后的指标会进入 SQL 生成上下文，帮助模型遵循正确的业务口径
"""

from langchain_core.output_parsers import JsonOutputParser
from langgraph.runtime import Runtime
from yaml import safe_load

from app.agent.context import DataAgentContext
from app.agent.context_budget import build_prompt_context, invoke_model, rag_input
from app.agent.llm import llm
from app.agent.olist_catalog import CONFIG_DIR, METRICS
from app.agent.state import DataAgentState, MetricInfoState
from app.core.log import logger


async def filter_metric(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """根据用户问题裁剪候选指标上下文"""

    writer = runtime.stream_writer
    step = "过滤指标信息"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        metric_infos: list[MetricInfoState] = state["metric_infos"]

        # metric_infos 转成 YAML 后作为候选项交给模型，模型只需要返回被选中的指标名称
        packed = build_prompt_context(
            "filter", "filter_metric_info", {**rag_input(state), "metric_infos": metric_infos}
        )
        response = await invoke_model("filter", llm, packed.messages)
        result = await JsonOutputParser().ainvoke(response)
        if not isinstance(result, list) or any(not isinstance(name, str) for name in result):
            raise ValueError("无效的指标选择")
        plan = state.get("query_plan") or {}
        requested = {METRICS[key].metadata for key in plan.get("metrics", [])}
        sort = plan.get("sort")
        if sort:
            requested.add(METRICS[sort["metric"]].metadata)
        names = set(result) | requested
        # 用模型返回的指标名称过滤原始结构，保留描述 依赖字段 别名等完整上下文
        filtered_metric_infos = [
            metric_info for metric_info in metric_infos if metric_info["name"] in names
        ]
        missing = requested - {metric["name"] for metric in filtered_metric_infos}
        if missing:
            with (CONFIG_DIR / "olist_meta_config.yaml").open(encoding="utf-8") as stream:
                definitions = safe_load(stream)["metrics"]
            filtered_metric_infos.extend(
                MetricInfoState(
                    name=item["name"], description=item["description"],
                    relevant_columns=item["relevant_columns"], alias=item.get("alias", []),
                )
                for item in definitions if item["name"] in missing
            )

        logger.info(
            f"过滤后的指标信息：{[filtered_metric_info['name'] for filtered_metric_info in filtered_metric_infos]}"
        )

        writer({"type": "progress", "step": step, "status": "success"})
        return {"metric_infos": filtered_metric_infos}

    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
