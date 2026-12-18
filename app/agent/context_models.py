"""Typed context passed between the context manager and conversation graph."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.query_context import (
    QueryContext,
    QueryDelta,
    ResultById,
    UserPreference,
)

ModelStage = Literal[
    "intent",
    "chat",
    "summary",
    "history",
    "recall",
    "filter",
    "generate_sql",
    "correct_sql",
]


class IntentContext(BaseModel):
    """The bounded context available before the intent model is called."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    question: str
    as_of: date
    active_plan: QueryContext | None = None
    pending_plan: QueryContext | None = None
    awaiting_clarification: bool = False
    recent: list[dict] = Field(default_factory=list)
    summary: str | None = None
    preferences: list[UserPreference] = Field(default_factory=list)
    historical_candidates: list[dict] = Field(default_factory=list)
    history_match: ResultById | None = None
    catalog: dict = Field(default_factory=dict)
    topic_id: str | None = None

    @property
    def context(self) -> QueryContext:
        return self.pending_plan or self.active_plan or QueryContext()


class TaskContext(BaseModel):
    """Intent-specific context and the delta after safe defaults are applied."""

    intent: IntentContext
    delta: QueryDelta
    previous: QueryContext
    applied_preferences: tuple[str, ...] = ()

    @property
    def base_plan(self) -> QueryContext:
        return self.previous
