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

Resolver = Callable[[str, QueryContext, bool, date], Awaitable[QueryDelta]]


class TurnState(TypedDict):
    query: str
    previous: QueryContext
    is_pending: bool
    as_of: date
    delta: NotRequired[QueryDelta]
    resolved: NotRequired[ResolvedQuery]
    outcome: NotRequired[dict]


class TurnRuntime(TypedDict):
    warehouse: AsyncSession
    resolver: Resolver
    load_result: Callable[[ResultReference], Awaitable[dict | None]]


async def interpret_query(
    query: str, previous: QueryContext, is_pending: bool, as_of: date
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
    try:
        delta = await runtime.context["resolver"](
            state["query"], state["previous"], state["is_pending"], state["as_of"]
        )
    except ValidationError:
        delta = QueryDelta(
            intent="clarify", message="请明确本轮要查的指标、日期，或要调整的条件。"
        )
    writer({"type": "progress", "step": step, "status": "success"})
    return {"delta": delta}


def resolve_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    resolved = resolve_query(state["delta"], state["previous"], state["as_of"])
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
            row["month"] = f"{int(row.pop('year')):04d}-{int(row['month']):02d}"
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
    }


async def execute_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    resolved = state["resolved"]
    warehouse = runtime.context["warehouse"]
    writer = runtime.stream_writer
    step = "执行同比查询" if resolved.comparison_period else "执行SQL"
    writer({"type": "progress", "step": step, "status": "running"})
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
    if state["delta"].explain and resolved.comparison_period:
        outcome["message"] += "\n" + describe_comparison(outcome)
    writer({"type": "progress", "step": step, "status": "success"})
    return {"outcome": outcome}


async def result_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    delta = state["delta"]
    step = "读取会话结果"
    runtime.stream_writer({"type": "progress", "step": step, "status": "running"})
    source = await runtime.context["load_result"](delta.reference)
    outcome = replay_result(delta.intent, source)
    runtime.stream_writer({"type": "progress", "step": step, "status": "success"})
    return {"outcome": outcome}


def control_node(state: TurnState):
    intent = state["delta"].intent
    messages = {
        "reset": "已重置查询条件。请告诉我要查的指标和日期。",
        "chat": "我可以按月或买家州查询 Olist 商品销售额和订单数、比较去年同期、引用历史结果，并把已保存的按月结果画成折线图。",
        "preference": "跨会话偏好设置待上线。你可以在本会话说「按月统计」来调整当前分组。",
        "forget": "跨会话偏好设置待上线。可以说「重新开始查询」清除当前会话的查询条件。",
    }
    return {
        "outcome": {"status": "notice", "action": intent, "message": messages[intent]}
    }


def route_intent(state: TurnState) -> Literal["resolve", "result", "control"]:
    intent = state["delta"].intent
    if intent in ("reference", "visualize", "analysis"):
        return "result"
    if intent in ("reset", "chat", "preference", "forget"):
        return "control"
    return "resolve"


def next_node(state: TurnState) -> Literal["execute", "__end__"]:
    return "execute" if state["resolved"].status == "ready" else END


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
