"""Business state and validated changes for a conversation turn."""

from calendar import monthrange
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Metric = Literal["gmv", "order_count"]
Dimension = Literal["month", "customer_state"]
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
ContextField = Literal["metrics", "period", "group_by", "customer_states", "comparison"]
ResultReference = Literal["first", "latest"]

OLIST_START = date(2016, 9, 4)
OLIST_END = date(2018, 10, 18)


class QueryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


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
    comparison: Literal["previous_year"] | None = None


class MetricChange(QueryModel):
    op: Literal["set_metrics", "add_metrics"]
    values: tuple[Metric, ...] = Field(min_length=1, max_length=2)


class GroupChange(QueryModel):
    op: Literal["set_group_by"]
    values: tuple[Dimension, ...] = Field(max_length=2)


class StatesChange(QueryModel):
    op: Literal["set_states", "add_states", "remove_states"]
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
    reference: ResultReference = "latest"
    start_new: bool = False
    explain: bool = False

    @model_validator(mode="after")
    def validate_action(self):
        if self.changes and self.intent not in (
            "new_topic",
            "refine",
            "clarify",
            "compare",
        ):
            raise ValueError("该意图不能同时修改查询条件")
        if (self.start_new or self.explain) and self.intent != "compare":
            raise ValueError("只有同比意图可以开启新的对比计划或附加分析")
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
            message=delta.message or "当前支持按月份和买家州查询商品销售额或订单数。",
        )

    base = (
        QueryContext() if delta.intent == "new_topic" or delta.start_new else previous
    )
    revised = base.model_dump()
    if delta.intent == "compare":
        revised["comparison"] = "previous_year"
    for change in delta.changes:
        match change.op:
            case "set_metrics":
                revised["metrics"] = tuple(dict.fromkeys(change.values))
            case "add_metrics":
                revised["metrics"] = tuple(
                    dict.fromkeys((*revised["metrics"], *change.values))
                )
            case "set_group_by":
                revised["group_by"] = tuple(dict.fromkeys(change.values))
            case "set_states":
                revised["customer_states"] = tuple(sorted(set(change.values)))
            case "add_states":
                revised["customer_states"] = tuple(
                    sorted(set(revised["customer_states"]) | set(change.values))
                )
            case "remove_states":
                revised["customer_states"] = tuple(
                    sorted(set(revised["customer_states"]) - set(change.values))
                )
            case "clear_states":
                revised["customer_states"] = ()
            case "clear_comparison":
                revised["comparison"] = None
            case "set_period":
                revised["period"] = DateRange(start=change.start, end=change.end)
            case "set_relative_period":
                revised["period"] = change.resolve(as_of)

    context = QueryContext.model_validate(revised)
    changed = tuple(
        field
        for field in QueryContext.model_fields
        if getattr(previous, field) != getattr(context, field)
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
    if not context.metrics:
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
