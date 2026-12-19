"""Bounded hybrid retrieval used by the initial and repair paths."""

from dataclasses import asdict

import httpx
from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.hybrid_retrieval import HybridRetriever, RetrievalConfig
from app.agent.state import DataAgentState
from app.conf.app_config import app_config
from app.core.log import logger


def retrieval_mode(state: dict) -> str:
    mode = state.get("rag_mode", app_config.rag.mode)
    if mode not in ("legacy", "hybrid", "reranked", "cases"):
        raise ValueError(f"Invalid RAG mode: {mode}")
    return mode


def choose_recall(state: DataAgentState):
    if retrieval_mode(state) == "legacy":
        return ["recall_column", "recall_metric", "recall_value"]
    return "hybrid_recall"


async def cross_encoder(question: str, texts: list[str]) -> list[float]:
    """Optional TEI-compatible rerank endpoint; never required for retrieval."""
    async with httpx.AsyncClient(timeout=app_config.rag.rerank_timeout) as client:
        response = await client.post(
            app_config.rag.reranker_url, json={"query": question, "texts": texts}
        )
        response.raise_for_status()
        rows = response.json()
    if not isinstance(rows, list) or len(rows) != len(texts):
        raise ValueError("Invalid reranker response")
    indices = {item["index"]: float(item["score"]) for item in rows}
    if set(indices) != set(range(len(texts))):
        raise ValueError("Invalid reranker indices")
    return [indices[index] for index in range(len(texts))]


def make_retriever(context: dict, mode: str) -> HybridRetriever:
    settings = asdict(app_config.rag)
    config = RetrievalConfig.model_validate(
        {
            **{
                key: value
                for key, value in settings.items()
                if key in RetrievalConfig.model_fields
            },
            "enable_rule_rerank": mode in ("reranked", "cases"),
            "enable_reranker": bool(
                app_config.rag.enable_reranker
                and app_config.rag.reranker_url
                and mode in ("reranked", "cases")
            ),
        }
    )
    dependencies = dict(context)
    if config.enable_reranker:
        dependencies.setdefault("reranker", cross_encoder)
    return HybridRetriever(dependencies, config)


async def hybrid_recall(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    writer = runtime.stream_writer
    step = "混合检索业务知识"
    writer({"type": "progress", "step": step, "status": "running"})
    try:
        result = await make_retriever(runtime.context, retrieval_mode(state)).retrieve(
            state["query"], plan=state.get("query_plan"), keywords=state.get("keywords")
        )
        writer({"type": "progress", "step": step, "status": "success"})
        logger.info("Hybrid retrieval trace: {}", result.trace)
        return {
            "retrieved_column_infos": result.columns,
            "retrieved_metric_infos": result.metrics,
            "retrieved_value_infos": result.values,
            "retrieval_trace": result.trace,
            "retrieval_embedding": result.embedding,
        }
    except Exception:
        writer({"type": "progress", "step": step, "status": "error"})
        raise
