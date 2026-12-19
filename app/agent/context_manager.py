"""Select, retrieve, and budget the context for each conversation stage."""

import asyncio
import json
import re
from datetime import date
from uuid import UUID

from pydantic import ValidationError

from app.agent.context_budget import ContextBudget, invoke_model
from app.agent.context_models import IntentContext, TaskContext
from app.agent.history_retrieval import (
    HistoryQuery,
    HistoryRetriever,
    choose_candidate,
)
from app.agent.olist_catalog import DIMENSIONS, prompt_catalog
from app.agent.query_context import (
    CustomerScopeValue,
    DateRange,
    GroupChange,
    MetricChange,
    QueryContext,
    QueryDelta,
    ResultById,
    StatesChange,
    TimeGrain,
    UserPreference,
)
from app.conf.app_config import app_config
from app.core.log import logger
from app.prompt.prompt_loader import load_prompt

_HISTORY_CUE = re.compile(
    r"之前|以前|先前|早先|上次|刚才|刚刚|那个|那份|那次|历史|最早|上一份"
)
_EXPLICIT_REFERENCE = re.compile(
    r"第\s*(?:\d+|[一二三四五六七八九十两]+)\s*次|第一次|首次|最新一条"
)
_PREFERENCE_LANGUAGE = re.compile(r"忘记|以后|默认|偏好|记住|删除.*(?:偏好|默认)")
_GLOBAL_SCOPE_LANGUAGE = re.compile(r"所有|全部|任何|每个指标|各种指标")
_MAINTENANCE: set[asyncio.Task] = set()


def _date_range(question: str) -> DateRange | None:
    match = re.search(r"(20\d{2})\s*年", question)
    if not match:
        return None
    year = int(match.group(1))
    if "上半年" in question:
        return DateRange(start=date(year, 1, 1), end=date(year, 7, 1))
    if "下半年" in question:
        return DateRange(start=date(year, 7, 1), end=date(year + 1, 1, 1))
    return DateRange(start=date(year, 1, 1), end=date(year + 1, 1, 1))


def _metric_mentions(question: str) -> tuple[str, ...]:
    matches: dict[str, int] = {}
    for key, entry in prompt_catalog()["metrics"].items():
        terms = [entry["label"], *entry.get("aliases", []), key]
        for term in terms:
            if term and term.lower() in question.lower():
                matches[key] = max(matches.get(key, 0), len(term))
    return tuple(matches)


def _dimension_mentions(question: str) -> tuple[str, ...]:
    found = {
        key
        for key, label in DIMENSIONS.items()
        if label and label in question
    }
    patterns = {
        "month": r"按月|每月|各月",
        "quarter": r"按季度|每季度|各季度",
        "week": r"按周|每周|各周",
        "day": r"按日|每天|每日",
        "customer_state": r"各州|每个州",
        "product_category": r"各品类|每个品类|按商品品类|按品类",
    }
    found.update(key for key, pattern in patterns.items() if re.search(pattern, question))
    return tuple(found)


def _history_query(question: str) -> HistoryQuery:
    return HistoryQuery(
        metrics=_metric_mentions(question),
        dimensions=_dimension_mentions(question),
        period=_date_range(question),
        period_match="overlap",
        semantic_text=question,
    )


class ContextManager:
    """Owns dynamic context construction and bounded memory maintenance."""

    def __init__(
        self,
        repository,
        embedding_client=None,
        *,
        embedding_model: str | None = None,
        summarizer=None,
        history_limit: int = 512,
        top_k: int = 5,
        summary_min_new: int = 8,
        summary_recent_window: int = 4,
        summary_chars: int = 1800,
        summary_timeout: float = 25.0,
    ):
        self.repository = repository
        self.embedding_client = embedding_client
        self.embedding_model = embedding_model or app_config.embedding.model
        self.summary_min_new = summary_min_new
        self.summary_recent_window = summary_recent_window
        self.summary_chars = summary_chars
        self.retriever = HistoryRetriever(
            repository,
            embedding_client,
            embedding_model=self.embedding_model,
            limit=history_limit,
            top_k=top_k,
            summarizer=summarizer or self._summarize_dialogue,
            summary_timeout=summary_timeout,
        )

    async def build_intent_context(self, turn, question: str) -> IntentContext:
        active = turn.active_plan
        pending = turn.pending_plan
        if active is None and pending is None and not turn.is_pending:
            active = turn.context if turn.context != QueryContext() else None
        if pending is None and turn.is_pending:
            pending = turn.context

        recent = await self.repository.recent_context(
            turn.conversation_id, turn.owner
        )

        summary = None
        if turn.topic_id:
            stored = await self.repository.load_summary(
                turn.conversation_id, turn.owner, turn.topic_id
            )
            summary = stored.get("summary") if stored else None

        preferences = await self.preferences(turn.owner)
        candidates = []
        match = None
        if (
            _HISTORY_CUE.search(question)
            and not _EXPLICIT_REFERENCE.search(question)
            and not _PREFERENCE_LANGUAGE.search(question)
        ):
            rows = await self.retriever.search(
                turn.conversation_id,
                turn.owner,
                _history_query(question),
            )
            candidates = rows
            chosen = choose_candidate(rows)
            if chosen and chosen.get("result_id"):
                match = ResultById(result_id=UUID(chosen["result_id"]))

        return IntentContext(
            question=question,
            as_of=turn.as_of or date.today(),
            active_plan=active,
            pending_plan=pending,
            awaiting_clarification=pending is not None,
            recent=recent,
            summary=summary,
            preferences=preferences,
            historical_candidates=candidates,
            history_match=match,
            catalog=prompt_catalog(),
            topic_id=turn.topic_id,
        )

    async def preferences(self, owner: str) -> list[UserPreference]:
        preferences = []
        for raw in await self.repository.get_preferences(owner):
            try:
                preferences.append(UserPreference.model_validate(raw))
            except ValidationError:
                logger.warning("忽略无法校验的用户偏好记录")
        return preferences

    async def build_task_context(
        self, intent: IntentContext, delta: QueryDelta
    ) -> TaskContext:
        effective = delta
        if (
            effective.intent in ("reference", "visualize", "analysis", "summarize", "export")
            and effective.reference is None
            and intent.history_match is not None
        ):
            effective = effective.model_copy(
                update={"reference": intent.history_match}
            )
        effective = self._bind_preference_scope(intent, effective)

        if effective.intent == "new_topic" or effective.start_new:
            previous = QueryContext()
        elif intent.pending_plan is not None:
            previous = intent.pending_plan
        elif intent.active_plan is not None:
            previous = intent.active_plan
        else:
            previous = intent.context

        effective, applied = self._apply_preference_defaults(
            intent, effective, previous
        )
        return TaskContext(
            intent=intent,
            delta=effective,
            previous=previous,
            applied_preferences=applied,
        )

    @staticmethod
    def _bind_preference_scope(
        intent: IntentContext, delta: QueryDelta
    ) -> QueryDelta:
        """Prefer updating the single active metric when the user did not say all metrics."""
        change = delta.preference
        if (
            delta.intent != "preference"
            or change is None
            or change.operation != "set"
            or change.key not in ("time_grain", "customer_scope")
            or change.metric_scope is not None
            or _GLOBAL_SCOPE_LANGUAGE.search(intent.question)
        ):
            return delta
        plan = intent.context
        if len(plan.metrics) != 1:
            return delta
        preference = change.model_copy(update={"metric_scope": plan.metrics[0]})
        return delta.model_copy(update={"preference": preference})

    def _apply_preference_defaults(
        self,
        intent: IntentContext,
        delta: QueryDelta,
        previous: QueryContext,
    ) -> tuple[QueryDelta, tuple[str, ...]]:
        new_plan = delta.intent == "new_topic" or (
            delta.start_new and delta.intent in ("clarify", "compare")
        )
        if (
            not new_plan
            or delta.intent in ("preference", "forget", "explore")
        ):
            return delta, ()

        changes = list(delta.changes)
        explicit_groups = any(change.op == "set_group_by" for change in changes)
        explicit_metrics = any(
            change.op in ("set_metrics", "add_metrics") for change in changes
        )
        explicit_states = any(
            change.op
            in (
                "set_states",
                "add_states",
                "remove_states",
                "set_excluded_states",
                "clear_states",
            )
            for change in changes
        )

        metrics = list(previous.metrics)
        for change in changes:
            if change.op == "set_metrics":
                metrics = list(change.values)
            elif change.op == "add_metrics":
                metrics.extend(change.values)
        if not (delta.intent == "new_topic" or delta.start_new):
            metrics = list(previous.metrics)

        applied = []
        if not explicit_metrics:
            default_metrics = next(
                (
                    preference.value
                    for preference in reversed(intent.preferences)
                    if preference.key == "metrics"
                    and isinstance(preference.value, tuple)
                ),
                None,
            )
            if default_metrics:
                changes.append(
                    MetricChange(op="set_metrics", values=tuple(default_metrics))
                )
                metrics = list(default_metrics)
                applied.append("metrics")

        if not explicit_groups:
            grain = self._default_grain(intent.preferences, metrics)
            if grain:
                changes.append(GroupChange(op="set_group_by", values=(grain,)))
                applied.append("time_grain")

        if not explicit_states:
            scope = self._default_scope(intent.preferences, metrics)
            if scope is not None:
                action = (
                    "set_excluded_states"
                    if scope.state_mode == "exclude"
                    else "set_states"
                )
                changes.append(
                    StatesChange(
                        op=action, values=tuple(scope.customer_states)
                    )
                )
                applied.append("customer_scope")

        if not applied:
            return delta, ()
        return delta.model_copy(
            update={"changes": tuple(changes)}
        ), tuple(applied)

    @staticmethod
    def _default_grain(
        preferences: list[UserPreference], metrics: list[str]
    ) -> TimeGrain | None:
        global_grain = None
        scoped_grain = None
        for preference in preferences:
            if preference.key != "time_grain" or not isinstance(
                preference.value, str
            ):
                continue
            if preference.metric_scope is None:
                global_grain = preference.value
            elif preference.metric_scope in metrics:
                scoped_grain = preference.value
        return scoped_grain or global_grain

    @staticmethod
    def _default_scope(
        preferences: list[UserPreference], metrics: list[str]
    ) -> CustomerScopeValue | None:
        global_scope = None
        scoped_scope = None
        for preference in preferences:
            if preference.key != "customer_scope" or not isinstance(
                preference.value, CustomerScopeValue
            ):
                continue
            if preference.metric_scope is None:
                global_scope = preference.value
            elif preference.metric_scope in metrics:
                scoped_scope = preference.value
        return scoped_scope or global_scope

    async def refresh_summary(
        self,
        conversation_id: str,
        owner: str,
        topic_id: str,
    ) -> None:
        entries = await self.repository.memory_entries(
            conversation_id, owner, limit=self.retriever.limit
        )
        await self.retriever.update_summary(
            conversation_id,
            owner,
            topic_id,
            entries,
            recent_window=self.summary_recent_window,
            min_new=self.summary_min_new,
            max_chars=self.summary_chars,
        )

    def schedule_summary_refresh(
        self,
        conversation_id: str,
        owner: str,
        topic_id: str | None,
    ) -> None:
        if not topic_id:
            return
        try:
            task = asyncio.create_task(
                self.refresh_summary(conversation_id, owner, topic_id)
            )
        except RuntimeError:
            return
        _MAINTENANCE.add(task)

        def finished(done: asyncio.Task) -> None:
            _MAINTENANCE.discard(done)
            try:
                if error := done.exception():
                    logger.warning("会话摘要维护失败：{}", error)
            except asyncio.CancelledError:
                pass

        task.add_done_callback(finished)

    async def _summarize_dialogue(self, dialogue: list[dict]) -> list[dict]:
        if not dialogue:
            return []
        from app.agent.llm import llm

        options = {"response_format": {"type": "json_object"}}
        if app_config.llm.base_url.rstrip("/") == "https://api.deepseek.com":
            options["extra_body"] = {"thinking": {"type": "disabled"}}
        packed = ContextBudget().pack(
            "summary",
            load_prompt("summarize_conversation"),
            {"task": "summarize_conversation"},
            {"entries": dialogue[:64]},
        )
        if not packed.payload.get("entries"):
            return []
        response = await invoke_model(
            "summary", llm.bind(**options), packed.messages
        )
        payload = json.loads(response.content if isinstance(response.content, str) else "")
        items = (
            payload
            if isinstance(payload, list)
            else payload.get("summaries", [])
            if isinstance(payload, dict)
            else []
        )
        if not isinstance(items, list):
            return []
        return [
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("turn_id"), str)
            and isinstance(item.get("summary"), str)
        ]
