"""Typed business tool adapters for the existing query and result services."""

import json
from datetime import date
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent.history_retrieval import HistoryQuery, choose_candidate
from app.agent.knowledge_answer import answer_knowledge, catalogue
from app.agent.query_context import (
    Metric,
    QueryContext,
    QueryDelta,
    ResolvedQuery,
    ResultById,
    ResultReference,
    resolve_query,
)
from app.agent.query_router import QueryRouter
from app.agent.turn_actions import (
    compare_rows,
    rank_rows,
    replay_result,
    summarize_result,
)
from app.tools.export_data import export_result
from app.tools.registry import ToolRegistry


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueryDataInput(ToolInput):
    plan: ResolvedQuery
    as_of: date


class QueryDataOutput(BaseModel):
    result_id: str
    rows: list[dict]
    proof: dict
    comparison_query: dict | None = None


class MetadataInput(ToolInput):
    question: str = Field(min_length=1, max_length=2000)


class MetadataOutput(BaseModel):
    message: str
    sources: list[str] = Field(default_factory=list)
    records: list[dict] = Field(default_factory=list)


class RetrieveHistoryInput(ToolInput):
    reference: ResultReference = "latest"
    search: HistoryQuery | None = None
    full_result: bool = False


class RetrieveHistoryOutput(BaseModel):
    source: dict | None
    candidates: list[dict] = Field(default_factory=list)


class ResultSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")
    result_id: str = Field(min_length=1)
    context: QueryContext
    data: list[dict]
    truncated: bool = False


class SnapshotInput(ToolInput):
    source: dict

    @field_validator("source")
    @classmethod
    def validate_source(cls, source: dict) -> dict:
        ResultSnapshot.model_validate(source)
        return source


class StatisticsInput(SnapshotInput):
    statistic: Literal["mean", "max", "min", "range", "sum", "share", "comparison"]
    metric: Metric | None = None
    share_value: str | None = None


class ChartInput(SnapshotInput):
    chart_type: Literal["line", "bar"] | None = None


class ExportInput(SnapshotInput):
    format: Literal["csv", "json"] = "csv"


class PresentationOutput(BaseModel):
    outcome: dict


def checked_plan(arguments: QueryDataInput, *, comparison: bool):
    plan = arguments.plan
    checked = resolve_query(QueryDelta(intent="refine"), plan.context, arguments.as_of)
    if (
        checked.status != "ready"
        or plan.status != "ready"
        or checked.time_coverage != plan.time_coverage
        or checked.comparison_period != plan.comparison_period
        or checked.comparison_coverage != plan.comparison_coverage
        or bool(plan.comparison_period) != comparison
    ):
        raise ValueError("工具查询计划未通过业务及覆盖范围校验")
    route = QueryRouter.select_query(QueryDelta(intent="refine"), checked)
    if route.target not in ("structured", "rag") or (
        comparison and route.target != "structured"
    ):
        raise ValueError(route.reason)
    return plan.context.model_copy(
        update={"period": plan.time_coverage.effective_period}
    ), route


async def query_data(context, arguments: QueryDataInput):
    plan, route = checked_plan(arguments, comparison=False)
    if route.target == "rag":
        rows, proof = await context.get("explore")(plan, context.get("emit"))
        rows = json.loads(json.dumps(rows, default=str))
    else:
        rows, proof = await context.get("run_plan")(context.warehouse, plan)
    return QueryDataOutput(result_id=str(uuid4()), rows=rows, proof=proof)


async def compare_data(context, arguments: QueryDataInput):
    plan, _ = checked_plan(arguments, comparison=True)
    run = context.get("run_plan")
    rows, proof = await run(context.warehouse, plan)
    baseline = plan.model_copy(update={"period": arguments.plan.comparison_period})
    previous, baseline_proof = await run(context.warehouse, baseline)
    return QueryDataOutput(
        result_id=str(uuid4()),
        rows=rank_rows(plan, compare_rows(plan, rows, previous, baseline.period)),
        proof=proof,
        comparison_query=baseline_proof,
    )


def metric_records(question: str) -> list[dict]:
    answer = answer_knowledge(question)
    ids = set(answer["sources"]) if answer else set()
    return [
        {
            "name": metric["name"],
            "description": metric["description"],
            "aliases": metric.get("alias", []),
            "relevant_columns": metric.get("relevant_columns", []),
        }
        for metric in catalogue()["metrics"]
        if metric["name"] in ids
    ]


async def get_metric_definition(context, arguments: MetadataInput):
    records = metric_records(arguments.question)
    if not records:
        return MetadataOutput(message="", records=[])
    answer = answer_knowledge(arguments.question)
    return MetadataOutput(**answer, records=records)


async def search_metadata(context, arguments: MetadataInput):
    answer = answer_knowledge(arguments.question)
    lookup = context.dependencies.get("lookup_knowledge")
    if answer is None and lookup is not None:
        answer = await lookup(arguments.question)
    return MetadataOutput(**answer) if answer else MetadataOutput(message="")


async def retrieve_history(context, arguments: RetrieveHistoryInput):
    load = context.get("load_result")
    candidates = []
    reference = arguments.reference
    manager = context.dependencies.get("context_manager")
    if arguments.search is not None:
        if manager is None or not context.owner or not context.conversation_id:
            return RetrieveHistoryOutput(source=None)
        candidates = await manager.retriever.search(
            context.conversation_id, context.owner, arguments.search
        )
        match = choose_candidate(candidates)
        if not match or not match.get("result_id"):
            return RetrieveHistoryOutput(source=None, candidates=candidates)
        reference = ResultById(result_id=match["result_id"])
    source = await load(reference)
    if (
        arguments.full_result
        and source
        and (source["context"].get("limit") is not None or source.get("truncated"))
    ):
        comparable = {
            key: value
            for key, value in source["context"].items()
            if key not in ("sort", "limit")
        }
        entries = context.dependencies.get("recent", [])
        if manager is not None and context.owner and context.conversation_id:
            entries = await manager.repository.memory_entries(
                context.conversation_id, context.owner
            )
        for entry in reversed(entries):
            plan = entry.get("context") or {}
            if (
                not entry.get("result_id")
                or plan.get("limit") is not None
                or entry.get("truncated")
            ):
                continue
            if {
                key: value
                for key, value in plan.items()
                if key not in ("sort", "limit")
            } != comparable:
                continue
            candidate = await load(ResultById(result_id=entry["result_id"]))
            if (
                candidate
                and not candidate.get("truncated")
                and candidate.get("time_coverage") == source.get("time_coverage")
                and candidate.get("comparison_period")
                == source.get("comparison_period")
            ):
                source = candidate
                break
        else:
            source = None
    return RetrieveHistoryOutput(source=source, candidates=candidates)


async def calculate_statistics(context, arguments: StatisticsInput):
    source = arguments.source
    if arguments.statistic == "comparison":
        outcome = replay_result("analysis", source)
    else:
        outcome = summarize_result(
            source,
            arguments.statistic,
            metric=arguments.metric,
            share_value=arguments.share_value,
        )
    return PresentationOutput(outcome=outcome)


async def generate_chart(context, arguments: ChartInput):
    return PresentationOutput(
        outcome=replay_result(
            "visualize", arguments.source, chart_type=arguments.chart_type
        )
    )


async def export_data(context, arguments: ExportInput):
    metadata = export_result(arguments.source, arguments.format)
    result_id = arguments.source["result_id"]
    if context.conversation_id:
        metadata["url"] = (
            f"/api/conversations/{context.conversation_id}/results/{result_id}/export?format={arguments.format}"
        )
    return PresentationOutput(
        outcome={
            "status": "notice",
            "action": "export",
            "message": "已准备好查询结果，可下载文件。",
            "result_id": result_id,
            "export": metadata,
        }
    )


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        "query_data",
        "执行通过校验的单期查询计划",
        QueryDataInput,
        QueryDataOutput,
        query_data,
        timeout=75,
        warehouse_calls=1,
    )
    registry.register(
        "compare_data",
        "执行两期可比查询并计算变化",
        QueryDataInput,
        QueryDataOutput,
        compare_data,
        timeout=75,
        warehouse_calls=2,
    )
    registry.register(
        "get_metric_definition",
        "获取已登记指标及计算口径",
        MetadataInput,
        MetadataOutput,
        get_metric_definition,
        timeout=5,
    )
    registry.register(
        "search_metadata",
        "检索表、字段、指标和相关业务定义",
        MetadataInput,
        MetadataOutput,
        search_metadata,
        timeout=10,
    )
    registry.register(
        "retrieve_history",
        "读取当前授权会话中对应的历史计划和结果",
        RetrieveHistoryInput,
        RetrieveHistoryOutput,
        retrieve_history,
        timeout=15,
    )
    registry.register(
        "calculate_statistics",
        "按已保存结果计算统计指标",
        StatisticsInput,
        PresentationOutput,
        calculate_statistics,
        timeout=5,
    )
    registry.register(
        "generate_chart",
        "由查询结果生成图表配置",
        ChartInput,
        PresentationOutput,
        generate_chart,
        timeout=5,
    )
    registry.register(
        "export_data",
        "为授权查询结果准备下载信息",
        ExportInput,
        PresentationOutput,
        export_data,
        timeout=5,
    )
    return registry
