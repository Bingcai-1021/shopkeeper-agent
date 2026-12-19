"""Determine execution paths from a validated intent and business plan."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.agent.knowledge_answer import explicit_knowledge_question
from app.agent.query_context import QueryContext, QueryDelta, ResolvedQuery

RouteTarget = Literal[
    "structured",
    "rag",
    "historical_result",
    "knowledge",
    "clarification",
    "chat",
    "control",
    "unsupported",
]


class RouteDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    intent: str
    target: RouteTarget
    reason_code: str
    reason: str
    missing_fields: tuple[str, ...] = ()
    requires_warehouse: bool = False


def rag_scope_issue(plan: QueryContext) -> str | None:
    if (
        (plan.state_role == "seller" and plan.state_mode)
        or plan.product_categories
        or plan.review_score_lt is not None
        or plan.payment_types
    ):
        return "当前 RAG 查询不能保证卖家州、品类、评价或支付方式筛选，请调整分析维度。"
    return None


class QueryRouter:
    @staticmethod
    def task_node(delta: QueryDelta, question: str) -> str:
        if delta.intent in ("reference", "visualize", "analysis", "summarize", "export"):
            return "result"
        if delta.intent == "knowledge" or (
            delta.intent == "capabilities" and explicit_knowledge_question(question)
        ):
            return "knowledge"
        if delta.intent in ("chat", "capabilities"):
            return "chat"
        if delta.intent in ("reset", "preference", "forget"):
            return "control"
        return "resolve"

    @staticmethod
    def select_query(delta: QueryDelta, resolved: ResolvedQuery) -> RouteDecision:
        context = resolved.context
        if resolved.status == "clarification":
            missing = []
            if not context.metrics and not context.exploration:
                missing.append("metrics")
            if context.period is None:
                missing.append("period")
            if (
                context.sort
                and not context.exploration
                and context.sort.metric not in context.metrics
            ):
                missing.append("sort_metric")
            if context.sort and context.sort.by != "value" and not context.comparison:
                missing.append("comparison")
            return RouteDecision(
                intent=delta.intent,
                target="clarification",
                reason_code="missing_or_ambiguous_conditions",
                reason=resolved.message,
                missing_fields=tuple(missing),
            )
        if resolved.status != "ready":
            return RouteDecision(
                intent=delta.intent,
                target="unsupported",
                reason_code=resolved.status,
                reason=resolved.message,
            )
        if context.exploration:
            issue = rag_scope_issue(context)
            if issue:
                return RouteDecision(
                    intent=delta.intent,
                    target="unsupported",
                    reason_code="rag_scope_unsupported",
                    reason=issue,
                )
            return RouteDecision(
                intent=delta.intent,
                target="rag",
                reason_code="dynamic_plan_supported",
                reason="已校验的动态分析目标需要元数据检索和 SQL 生成。",
                requires_warehouse=True,
            )
        return RouteDecision(
            intent=delta.intent,
            target="structured",
            reason_code="standard_plan_supported",
            reason="查询指标、维度和筛选通过结构化查询计划校验。",
            requires_warehouse=True,
        )

    def select_task(self, delta: QueryDelta, question: str) -> RouteDecision:
        node = self.task_node(delta, question)
        target, code, reason = {
            "result": (
                "historical_result",
                "saved_result",
                "读取保存的结果并按当前任务处理。",
            ),
            "knowledge": ("knowledge", "metadata_question", "使用已登记的业务元数据。"),
            "chat": ("chat", "conversation_reply", "回答会话或功能说明问题。"),
            "control": ("control", "session_operation", "执行明确的会话或偏好操作。"),
            "resolve": ("unsupported", "plan_unavailable", "未得到可执行查询计划。"),
        }[node]
        return RouteDecision(
            intent=delta.intent, target=target, reason_code=code, reason=reason
        )
