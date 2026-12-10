"""Route each conversation turn to query execution, result reuse, or session control."""

import json
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.constants import END, START
from langgraph.graph import StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.llm import llm
from app.agent.query_context import (
    QueryContext,
    QueryDelta,
    ResolvedQuery,
    ResultReference,
    resolve_query,
)
from app.agent.turn_actions import compare_rows, describe_comparison, replay_result
from app.conf.app_config import app_config
from app.prompt.prompt_loader import load_prompt
from app.repositories.mysql.dw.olist_query import compile_query
from app.repositories.mysql.dw.scoped_olist_query import InvalidExploration

Resolver = Callable[[str, QueryContext, bool, date, list[dict]], Awaitable[QueryDelta]]


class TurnState(TypedDict):
    query: str
    previous: QueryContext
    is_pending: bool
    as_of: date
    recent: NotRequired[list[dict]]
    delta: NotRequired[QueryDelta]
    resolved: NotRequired[ResolvedQuery]
    outcome: NotRequired[dict]


class TurnRuntime(TypedDict):
    warehouse: AsyncSession
    resolver: Resolver
    load_result: Callable[[ResultReference], Awaitable[dict | None]]
    explore: NotRequired[
        Callable[
            [QueryContext, Callable[[dict], None]], Awaitable[tuple[list[dict], dict]]
        ]
    ]


async def interpret_query(
    query: str,
    previous: QueryContext,
    is_pending: bool,
    as_of: date,
    recent: list[dict] | None = None,
) -> QueryDelta:
    options = {"response_format": {"type": "json_object"}}
    if app_config.llm.base_url.rstrip("/") == "https://api.deepseek.com":
        options["extra_body"] = {"thinking": {"type": "disabled"}}
    message = await llm.bind(**options).ainvoke(
        [
            SystemMessage(content=load_prompt("resolve_query_delta")),
            HumanMessage(
                content=json.dumps(
                    {
                        "question": query,
                        "context": previous.model_dump(mode="json"),
                        "awaiting_clarification": is_pending,
                        "recent": recent or [],
                        "as_of": as_of.isoformat(),
                    },
                    ensure_ascii=False,
                )
            ),
        ]
    )
    return QueryDelta.model_validate_json(
        message.content if isinstance(message.content, str) else ""
    )


async def recognize_intent(state: TurnState, runtime: Runtime[TurnRuntime]):
    writer = runtime.stream_writer
    step = "识别对话意图"
    writer({"type": "progress", "step": step, "status": "running"})
    for attempt in range(2):
        try:
            delta = await runtime.context["resolver"](
                state["query"],
                state["previous"],
                state["is_pending"],
                state["as_of"],
                state.get("recent", []),
            )
        except ValidationError:
            if attempt == 0:
                continue
            writer({"type": "progress", "step": step, "status": "error"})
            return {
                "outcome": {
                    "status": "error",
                    "error_code": "invalid_intent_output",
                    "message": "模型未能生成有效的查询条件，请重试。",
                }
            }
        writer({"type": "progress", "step": step, "status": "success"})
        return {"delta": delta}


async def resolve_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    delta = state["delta"]
    previous = state["previous"]
    if delta.reference is not None:
        source = await runtime.context["load_result"](delta.reference)
        if source is None:
            return {
                "outcome": {
                    "status": "notice",
                    "message": "找不到指定的历史查询，请确认查询序号或结果编号。",
                }
            }
        previous = QueryContext.model_validate(source["context"])
    resolved = resolve_query(delta, previous, state["as_of"])
    runtime.stream_writer(
        {"type": "progress", "step": "校验查询条件", "status": "success"}
    )
    if resolved.status != "ready":
        return {"resolved": resolved, "outcome": resolved.model_dump(mode="json")}
    return {"resolved": resolved}


async def run_plan(
    warehouse: AsyncSession, context: QueryContext
) -> tuple[list[dict], dict]:
    statement = compile_query(context)
    result = await warehouse.execute(statement)
    output = []
    for mapping in result.mappings():
        row = dict(mapping)
        if not row.pop("_matches"):
            continue
        if "year" in row:
            year = int(row.pop("year"))
            if "quarter" in row:
                row["quarter"] = f"{year:04d}-Q{int(row['quarter'])}"
            else:
                row["month"] = f"{year:04d}-{int(row['month']):02d}"
        output.append(
            {
                key: format(value, ".2f") if isinstance(value, Decimal) else value
                for key, value in row.items()
            }
        )

    compiled = statement.compile(
        dialect=warehouse.get_bind().dialect,
        compile_kwargs={"render_postcompile": True},
    )
    return output, {
        "sql": str(compiled),
        "parameters": json.loads(json.dumps(compiled.params, default=str)),
        "parameter_order": compiled.positiontup or [],
        "engine": "structured",
    }


async def execute_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    resolved = state["resolved"]
    warehouse = runtime.context["warehouse"]
    writer = runtime.stream_writer
    step = (
        "检索业务口径"
        if resolved.context.exploration
        else "执行同比查询"
        if resolved.comparison_period
        else "执行SQL"
    )
    writer({"type": "progress", "step": step, "status": "running"})
    if resolved.context.exploration:
        try:
            output, proof = await runtime.context["explore"](resolved.context, writer)
        except InvalidExploration:
            writer({"type": "progress", "step": step, "status": "error"})
            return {
                "outcome": {
                    "status": "error",
                    "error_code": "invalid_exploration_sql",
                    "message": "生成的分析查询未通过校验。请尝试缩小问题范围，或指定一个指标及分组。",
                }
            }
        output = json.loads(json.dumps(output, default=str))
    else:
        output, proof = await run_plan(warehouse, resolved.context)
    outcome = {
        **proof,
        "context": resolved.context.model_dump(mode="json"),
        "changed": resolved.changed,
        "result_id": str(uuid4()),
    }
    if resolved.comparison_period:
        baseline = resolved.context.model_copy(
            update={"period": resolved.comparison_period}
        )
        previous, baseline_proof = await run_plan(warehouse, baseline)
        output = compare_rows(resolved.context, output, previous)
        outcome.update(
            {
                "comparison_period": resolved.comparison_period.model_dump(mode="json"),
                "comparison_query": baseline_proof,
            }
        )
    outcome["data"] = output
    outcome["status"] = "ok" if output else "empty"
    outcome["message"] = (
        f"返回 {len(output)} 行{'同比' if resolved.comparison_period else ''}结果。"
        if output
        else "该查询范围内没有匹配的订单。"
    )
    if proof.get("truncated"):
        outcome["message"] += "结果已截取，可进一步缩小范围。"
    if state["delta"].explain and resolved.comparison_period:
        outcome["message"] += "\n" + describe_comparison(outcome)
    writer({"type": "progress", "step": step, "status": "success"})
    return {"outcome": outcome}


async def result_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    delta = state["delta"]
    step = "读取会话结果"
    runtime.stream_writer({"type": "progress", "step": step, "status": "running"})
    source = await runtime.context["load_result"](delta.reference or "latest")
    outcome = replay_result(delta.intent, source)
    runtime.stream_writer({"type": "progress", "step": step, "status": "success"})
    return {"outcome": outcome}


def control_node(state: TurnState):
    intent = state["delta"].intent
    messages = {
        "reset": "已重置查询条件。请告诉我要查的指标和日期。",
        "chat": "我可以查 Olist 商品销售额、订单数、品类排名和物流超期率。支持按月或季度追问、同比分析和恢复历史查询。",
        "preference": "跨会话偏好设置待上线。你可以在本会话说「按月统计」来调整当前分组。",
        "forget": "跨会话偏好设置待上线。可以说「重新开始查询」清除当前会话的查询条件。",
    }
    return {
        "outcome": {"status": "notice", "action": intent, "message": messages[intent]}
    }


def route_intent(
    state: TurnState,
) -> Literal["resolve", "result", "control", "__end__"]:
    if "outcome" in state:
        return END
    intent = state["delta"].intent
    if intent in ("reference", "visualize", "analysis"):
        return "result"
    if intent in ("reset", "chat", "preference", "forget"):
        return "control"
    return "resolve"


def next_node(state: TurnState) -> Literal["execute", "__end__"]:
    return "execute" if "outcome" not in state else END


builder = StateGraph(TurnState, context_schema=TurnRuntime)
builder.add_node("recognize_intent", recognize_intent)
builder.add_node("resolve", resolve_node)
builder.add_node("execute", execute_node)
builder.add_node("result", result_node)
builder.add_node("control", control_node)
builder.add_edge(START, "recognize_intent")
builder.add_conditional_edges("recognize_intent", route_intent)
builder.add_conditional_edges("resolve", next_node)
builder.add_edge("execute", END)
builder.add_edge("result", END)
builder.add_edge("control", END)
conversation_graph = builder.compile()
