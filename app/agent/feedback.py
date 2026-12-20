"""Typed user feedback, review decisions, and immutable turn snapshots."""

import hashlib
import json
import os
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.query_context import QueryContext
from app.agent.sql_cases import CaseEvidence, current_sql_case_fingerprint
from app.conf.app_config import app_config


class FeedbackVerdict(StrEnum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    UNSURE = "unsure"


class FeedbackCategory(StrEnum):
    INTENT = "intent"
    CONTEXT = "context"
    ROUTING = "routing"
    RAG_RETRIEVAL = "rag_retrieval"
    SQL_GENERATION = "sql_generation"
    METRIC = "metric"
    SQL_EXECUTION = "sql_execution"
    PRESENTATION = "presentation"
    OTHER = "other"
    USER_EXPECTATION = "user_expectation"


class FeedbackStatus(StrEnum):
    NEW = "new"
    TRIAGED = "triaged"
    VERIFIED = "verified"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    FIXED = "fixed"


FeedbackResolution = Literal["regression_case", "sql_case", "documentation", "none"]
FeedbackSeverity = Literal["low", "medium", "high"]

CATEGORY_LABELS = {
    FeedbackCategory.INTENT: "意图识别错误",
    FeedbackCategory.CONTEXT: "上下文继承错误",
    FeedbackCategory.ROUTING: "路由选择错误",
    FeedbackCategory.RAG_RETRIEVAL: "RAG 检索错误",
    FeedbackCategory.SQL_GENERATION: "SQL 生成错误",
    FeedbackCategory.METRIC: "指标口径错误",
    FeedbackCategory.SQL_EXECUTION: "SQL 执行错误",
    FeedbackCategory.PRESENTATION: "结果展示错误",
    FeedbackCategory.OTHER: "其他问题",
    FeedbackCategory.USER_EXPECTATION: "用户预期与业务口径不符",
}


class FeedbackSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: FeedbackVerdict
    reasons: tuple[FeedbackCategory, ...] = Field(default=(), max_length=10)
    comment: str = Field(default="", max_length=2000)
    expected_context: QueryContext | None = None
    expected_result: list[dict[str, Any]] | None = Field(default=None, max_length=200)
    suggested_sql: str | None = Field(default=None, max_length=12000)
    client_request_id: UUID

    @model_validator(mode="after")
    def validate_feedback(self):
        if (
            self.verdict == FeedbackVerdict.INCORRECT
            and not self.reasons
            and not self.comment.strip()
        ):
            raise ValueError("反馈结果错误时，请选择原因或填写说明。")
        if self.expected_result is not None:
            size = len(
                json.dumps(
                    self.expected_result, ensure_ascii=False, default=str
                ).encode("utf-8")
            )
            if size > 50_000:
                raise ValueError("预期结果过大，请只提供关键行或摘要。")
        return self


class FeedbackReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Literal["triaged", "verified", "rejected", "duplicate", "fixed"]
    root_cause: FeedbackCategory | None = None
    severity: FeedbackSeverity | None = None
    reviewer: str = Field(min_length=1, max_length=100)
    review_note: str = Field(min_length=1, max_length=4000)
    evidence: CaseEvidence | None = None
    resolution: FeedbackResolution | None = None
    eval_case_id: str | None = Field(default=None, max_length=120)
    sql_case_id: str | None = Field(default=None, max_length=120)
    duplicate_of: UUID | None = None
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_decision(self):
        if self.decision == "triaged" and self.root_cause is None:
            raise ValueError("分诊需要填写错误根因分类。")
        if self.decision == "verified" and self.evidence is None:
            raise ValueError("确认反馈需要提供独立证据或人工核验说明。")
        if self.decision == "verified" and self.resolution is None:
            raise ValueError("确认反馈时必须填写后续处理方式。")
        if self.decision == "duplicate" and self.duplicate_of is None:
            raise ValueError("重复反馈需要填写已有反馈编号。")
        if self.decision == "fixed" and (
            self.eval_case_id is None and self.sql_case_id is None
        ):
            raise ValueError("修复完成需要关联回归用例或 SQL 案例。")
        return self


def _digest(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def suggest_categories(outcome: dict[str, Any]) -> tuple[str, ...]:
    """Return non-authoritative hints for the reviewer, never a final verdict."""
    failure = outcome.get("sql_failure") or {}
    category = failure.get("category")
    mapped = {
        "syntax": "sql_generation",
        "join": "sql_generation",
        "grain": "sql_generation",
        "schema": "rag_retrieval",
        "metric": "metric",
        "plan": "context",
        "performance": "sql_execution",
        "resource": "sql_execution",
        "permission": "sql_execution",
        "connection": "sql_execution",
        "security": "sql_generation",
    }.get(category)
    if mapped:
        return (mapped,)
    code = str(outcome.get("error_code") or "")
    if code.startswith("sql_") or code in {
        "warehouse_query_failed",
        "query_timeout",
        "review_data_unavailable",
    }:
        return ("sql_execution",)
    if code == "invalid_exploration_sql":
        return ("sql_generation",)
    if code == "history_reference_not_found":
        return ("context",)
    return ()


def build_feedback_snapshot(turn: dict[str, Any]) -> dict[str, Any]:
    """Copy the minimum immutable execution evidence without duplicating rows."""
    outcome = turn.get("outcome") or {}
    data = outcome.get("data")
    result_rows = data if isinstance(data, list) else []
    try:
        fingerprint = current_sql_case_fingerprint()
    except OSError:
        fingerprint = "unavailable"
    snapshot = {
        "turn_id": turn.get("id"),
        "conversation_id": turn.get("conversation_id"),
        "position": turn.get("position"),
        "query": turn.get("query"),
        "original_request_id": turn.get("request_id"),
        "trace_id": outcome.get("trace_id") or turn.get("trace_id"),
        "status": outcome.get("status"),
        "message": outcome.get("message"),
        "context": outcome.get("context"),
        "changed": outcome.get("changed"),
        "route": outcome.get("route"),
        "engine": outcome.get("engine"),
        "sql": outcome.get("sql"),
        "error_code": outcome.get("error_code"),
        "sql_failure": outcome.get("sql_failure"),
        "governance": outcome.get("governance"),
        "sql_trace": outcome.get("sql_trace"),
        "retrieval_trace": outcome.get("retrieval_trace"),
        "case_trace": outcome.get("case_trace"),
        "tool_trace": outcome.get("tool_trace"),
        "diagnostic_hints": suggest_categories(outcome),
        "time_coverage": outcome.get("time_coverage"),
        "comparison_period": outcome.get("comparison_period"),
        "result": {
            "result_id": outcome.get("result_id"),
            "row_count": len(result_rows),
            "digest": _digest(result_rows) if result_rows else None,
            "truncated": bool(outcome.get("truncated")),
        },
        "versions": {
            "app_version": os.getenv("SHOPKEEPER_APP_VERSION", "dev"),
            "model": app_config.llm.model_name,
            "embedding_model": app_config.embedding.model,
            "rag_mode": app_config.rag.mode,
            "sql_case_fingerprint": fingerprint,
        },
    }
    return snapshot
