"""Fetch reviewed SQL examples for optional few-shot context."""

import asyncio
from time import perf_counter

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.nodes.hybrid_recall import retrieval_mode
from app.agent.olist_catalog import METRICS
from app.agent.state import DataAgentState
from app.conf.app_config import app_config
from app.core.log import logger


async def recall_sql_cases(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    retriever = runtime.context.get("sql_case_retriever")
    if (
        retrieval_mode(state) != "cases"
        or retriever is None
        or app_config.rag.case_limit <= 0
    ):
        return {}
    started = perf_counter()
    try:
        async with asyncio.timeout(app_config.rag.case_timeout):
            retrieved = await retriever.search(
                state["query"],
                limit=min(12, app_config.rag.case_limit * 3),
                embedding=state.get("retrieval_embedding"),
            )
        plan = state.get("query_plan") or {}
        requested = {
            term.casefold()
            for metric in plan.get("metrics", [])
            if metric in METRICS
            for term in (metric, METRICS[metric].metadata)
        }
        cases = []
        for item in retrieved:
            case = item.prompt_record()
            context = getattr(item, "context", None)
            metrics = {
                str(metric).casefold()
                for metric in (context.metrics if context else ())
            }
            if requested and not requested.intersection(metrics):
                continue
            dimensions = set(plan.get("group_by", []))
            if plan.get("dynamic_dimension"):
                dimensions.add(plan["dynamic_dimension"])
            example_dimensions = set(context.group_by) if context else set()
            if context and getattr(context, "dynamic_dimension", None):
                example_dimensions.add(context.dynamic_dimension)
            if dimensions and not dimensions.intersection(example_dimensions):
                continue
            cases.append(
                {
                    "case_id": str(case["case_id"]),
                    "revision": case.get("revision"),
                    "question": case["question"],
                    "sql": case["sql"],
                    "description": case.get("description", ""),
                    "metrics": list(context.metrics) if context else [],
                    "dimensions": list(context.group_by) if context else [],
                }
            )
            if len(cases) >= min(3, app_config.rag.case_limit):
                break
        trace = {
            "retrieved": [item["case_id"] for item in cases],
            "duration_ms": round((perf_counter() - started) * 1000),
            "status": "ok",
        }
        logger.info("SQL case retrieval {}", trace)
        return {"sql_cases": cases, "case_trace": trace}
    except Exception as error:
        logger.warning("SQL case retrieval unavailable: {}", type(error).__name__)
        return {
            "sql_cases": [],
            "case_trace": {
                "status": "degraded",
                "duration_ms": round((perf_counter() - started) * 1000),
                "error": type(error).__name__,
            },
        }
