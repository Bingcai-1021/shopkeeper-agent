"""Business state and validated changes for a conversation turn."""

from calendar import monthrange
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Metric = Literal["gmv", "order_count"]
Dimension = Literal["month", "quarter", "customer_state"]
StateCode = Literal[
    "AC",
    "AL",
    "AP",
    "AM",
    "BA",
    "CE",
    "DF",
    "ES",
    "GO",
    "MA",
    "MT",
    "MS",
    "MG",
    "PA",
    "PB",
    "PR",
    "PE",
    "PI",
    "RJ",
    "RN",
    "RS",
    "RO",
    "RR",
    "SC",
    "SP",
    "SE",
    "TO",
]
ContextField = Literal[
    "metrics", "period", "group_by", "customer_states", "comparison", "exploration"
]

OLIST_START = date(2016, 9, 4)
OLIST_END = date(2018, 10, 18)


class QueryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResultOrdinal(QueryModel):
    ordinal: int = Field(ge=1, le=1000000)


class ResultById(QueryModel):
    result_id: UUID


ResultReference = Literal["first", "latest"] | ResultOrdinal | ResultById


class DateRange(QueryModel):
    start: date
    end: date

    @model_validator(mode="after")
    def check_range(self):
        if self.start >= self.end:
            raise ValueError("日期范围的结束日应晚于起始日")
        return self

    def previous_year(self) -> "DateRange":
        def shift(day: date) -> date:
            year = day.year - 1
            return date(year, day.month, min(day.day, monthrange(year, day.month)[1]))

        return DateRange(start=shift(self.start), end=shift(self.end))


class QueryContext(QueryModel):
    metrics: tuple[Metric, ...] = ()
    period: DateRange | None = None
    group_by: tuple[Dimension, ...] = ()
    customer_states: tuple[StateCode, ...] = ()
    state_mode: Literal["include", "exclude"] | None = None
    comparison: Literal["previous_year"] | None = None
    exploration: str | None = Field(default=None, min_length=1, max_length=400)

    @model_validator(mode="before")
    @classmethod
    def restore_state_mode(cls, data):
        if (
            isinstance(data, dict)
            and data.get("customer_states")
            and not data.get("state_mode")
        ):
            return {**data, "state_mode": "include"}
        return data


class MetricChange(QueryModel):
    op: Literal["set_metrics", "add_metrics"]
    values: tuple[Metric, ...] = Field(min_length=1, max_length=2)


class GroupChange(QueryModel):
    op: Literal["set_group_by"]
    values: tuple[Dimension, ...] = Field(max_length=2)

    @model_validator(mode="after")
    def one_time_grain(self):
        if "month" in self.values and "quarter" in self.values:
            raise ValueError("每次查询只能选择一种时间粒度")
        return self


class StatesChange(QueryModel):
    op: Literal["set_states", "add_states", "remove_states", "set_excluded_states"]
    values: tuple[StateCode, ...] = Field(min_length=1, max_length=27)


class ClearStates(QueryModel):
    op: Literal["clear_states"]


class ClearComparison(QueryModel):
    op: Literal["clear_comparison"]


class SetPeriod(DateRange):
    op: Literal["set_period"]


class RelativePeriod(QueryModel):
    op: Literal["set_relative_period"]
    unit: Literal["month", "year"]
    offset: int = Field(ge=-120, le=120)

    def resolve(self, as_of: date) -> DateRange:
        if self.unit == "year":
            year = as_of.year + self.offset
            return DateRange(start=date(year, 1, 1), end=date(year + 1, 1, 1))

        month = as_of.year * 12 + as_of.month - 1 + self.offset
        year, index = divmod(month, 12)
        next_year, next_index = divmod(month + 1, 12)
        return DateRange(
            start=date(year, index + 1, 1), end=date(next_year, next_index + 1, 1)
        )


class QueryDelta(QueryModel):
    intent: Literal[
        "new_topic",
        "refine",
        "clarify",
        "unsupported",
        "compare",
        "analysis",
        "reference",
        "visualize",
        "reset",
        "chat",
        "preference",
        "forget",
        "explore",
    ]
    changes: tuple[
        Annotated[
            MetricChange
            | GroupChange
            | StatesChange
            | ClearStates
            | ClearComparison
            | SetPeriod
            | RelativePeriod,
            Field(discriminator="op"),
        ],
        ...,
    ] = Field(default=(), max_length=12)
    message: str = Field(default="", max_length=256)
    reference: ResultReference | None = None
    start_new: bool = False
    explain: bool = False
    task: str | None = Field(default=None, min_length=1, max_length=400)

    @model_validator(mode="after")
    def validate_action(self):
        if self.changes and self.intent not in (
            "new_topic",
            "refine",
            "clarify",
            "compare",
            "explore",
        ):
            raise ValueError("该意图不能同时修改查询条件")
        if self.explain and self.intent != "compare":
            raise ValueError("只有同比意图可以开启新的对比计划或附加分析")
        if self.start_new and self.intent not in ("compare", "explore"):
            raise ValueError("该意图不支持另开查询计划")
        if (self.task is not None) != (self.intent == "explore"):
            raise ValueError("复杂分析必须明确分析目标")
        if self.task is not None and any(
            isinstance(change, MetricChange) for change in self.changes
        ):
            raise ValueError("复杂分析的指标应写在分析目标中")
        if self.reference is not None and (
            self.start_new
            or self.intent
            not in (
                "refine",
                "compare",
                "clarify",
                "reference",
                "analysis",
                "visualize",
                "explore",
            )
        ):
            raise ValueError("该意图不支持引用历史查询")
        return self


class ResolvedQuery(QueryModel):
    status: Literal["ready", "clarification", "outside_coverage", "unsupported"]
    context: QueryContext
    changed: tuple[ContextField, ...]
    message: str = ""
    comparison_period: DateRange | None = None


def resolve_query(
    delta: QueryDelta, previous: QueryContext, as_of: date
) -> ResolvedQuery:
    """Apply the validated changes and gate execution on complete, covered input."""
    if delta.intent == "unsupported":
        return ResolvedQuery(
            status="unsupported",
            context=previous,
            changed=(),
            message=delta.message
            or "当前支持按月份、季度和买家州查询商品销售额或订单数。",
        )

    base = (
        QueryContext() if delta.intent == "new_topic" or delta.start_new else previous
    )
    revised = base.model_dump()
    if delta.intent == "compare":
        revised["comparison"] = "previous_year"
    if delta.intent == "explore":
        revised.update(exploration=delta.task, metrics=(), comparison=None)
    for change in delta.changes:
        match change.op:
            case "set_metrics":
                revised["metrics"] = tuple(dict.fromkeys(change.values))
                revised["exploration"] = None
            case "add_metrics":
                revised["metrics"] = tuple(
                    dict.fromkeys((*revised["metrics"], *change.values))
                )
                revised["exploration"] = None
            case "set_group_by":
                revised["group_by"] = tuple(dict.fromkeys(change.values))
            case "set_states" | "set_excluded_states":
                revised["customer_states"] = tuple(sorted(set(change.values)))
                revised["state_mode"] = (
                    "include" if change.op == "set_states" else "exclude"
                )
            case "add_states":
                states = set(revised["customer_states"])
                if revised["state_mode"] == "exclude":
                    states.difference_update(change.values)
                    revised["state_mode"] = "exclude" if states else None
                else:
                    states.update(change.values)
                    revised["state_mode"] = "include"
                revised["customer_states"] = tuple(sorted(states))
            case "remove_states":
                states = set(revised["customer_states"])
                if revised["state_mode"] == "include":
                    states.difference_update(change.values)
                else:
                    states.update(change.values)
                    revised["state_mode"] = "exclude"
                revised["customer_states"] = tuple(sorted(states))
            case "clear_states":
                revised["customer_states"] = ()
                revised["state_mode"] = None
            case "clear_comparison":
                revised["comparison"] = None
            case "set_period":
                revised["period"] = DateRange(start=change.start, end=change.end)
            case "set_relative_period":
                revised["period"] = change.resolve(as_of)

    context = QueryContext.model_validate(revised)
    changed = tuple(
        field
        for field in (
            "metrics",
            "period",
            "group_by",
            "customer_states",
            "comparison",
            "exploration",
        )
        if getattr(previous, field) != getattr(context, field)
        or (field == "customer_states" and previous.state_mode != context.state_mode)
    )

    if context.period and (
        context.period.start < OLIST_START or context.period.end > OLIST_END
    ):
        return ResolvedQuery(
            status="outside_coverage",
            context=context,
            changed=changed,
            message="Olist 数据覆盖 2016-09-04 至 2018-10-17。请将整个查询时段调整到这个范围内。",
        )

    missing = []
    if not context.metrics and not context.exploration:
        missing.append("要查的指标（商品销售额或订单数）")
    if not context.period:
        missing.append("下单时间范围")
    if delta.intent == "clarify" or missing:
        message = delta.message or (
            f"请补充{'和'.join(missing)}。" if missing else "请确认本轮要调整的条件。"
        )
        return ResolvedQuery(
            status="clarification", context=context, changed=changed, message=message
        )

    comparison_period = None
    if context.exploration and context.comparison:
        return ResolvedQuery(
            status="unsupported",
            context=previous,
            changed=(),
            message="这个分析口径暂时只能按单个时段查询。可以先查一个时段，再指定另一个时段复查。",
        )
    if context.comparison and context.period:
        try:
            comparison_period = context.period.previous_year()
        except ValueError:
            return ResolvedQuery(
                status="clarification",
                context=context,
                changed=changed,
                message="这段时间无法对应到去年的有效区间，请调整同比日期。",
            )
        if comparison_period.start < OLIST_START or comparison_period.end > OLIST_END:
            return ResolvedQuery(
                status="outside_coverage",
                context=context,
                changed=changed,
                message="去年同期超出 Olist 数据覆盖范围（2016-09-04 至 2018-10-17），请调整当前时段。",
            )

    return ResolvedQuery(
        status="ready",
        context=context,
        changed=changed,
        comparison_period=comparison_period,
    )
