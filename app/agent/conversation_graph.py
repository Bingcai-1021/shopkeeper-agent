"""Interpret a follow-up, resolve its business state, and execute one safe query."""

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
    resolve_query,
)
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


async def interpret_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    writer = runtime.stream_writer
    step = "理解本轮追问"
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


async def execute_node(state: TurnState, runtime: Runtime[TurnRuntime]):
    resolved = state["resolved"]
    statement = compile_query(resolved.context)
    warehouse = runtime.context["warehouse"]
    writer = runtime.stream_writer
    writer({"type": "progress", "step": "执行SQL", "status": "running"})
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
    writer({"type": "progress", "step": "执行SQL", "status": "success"})
    return {
        "outcome": {
            "status": "ok" if output else "empty",
            "message": f"返回 {len(output)} 行结果。"
            if output
            else "该时间和筛选条件下没有匹配的订单。",
            "context": resolved.context.model_dump(mode="json"),
            "changed": resolved.changed,
            "result_id": str(uuid4()),
            "data": output,
            "sql": str(compiled),
            "parameters": json.loads(json.dumps(compiled.params, default=str)),
            "parameter_order": compiled.positiontup or [],
        }
    }


def next_node(state: TurnState) -> Literal["execute", "__end__"]:
    return "execute" if state["resolved"].status == "ready" else END


builder = StateGraph(TurnState, context_schema=TurnRuntime)
builder.add_node("interpret", interpret_node)
builder.add_node("resolve", resolve_node)
builder.add_node("execute", execute_node)
builder.add_edge(START, "interpret")
builder.add_edge("interpret", "resolve")
builder.add_conditional_edges("resolve", next_node)
builder.add_edge("execute", END)
conversation_graph = builder.compile()
