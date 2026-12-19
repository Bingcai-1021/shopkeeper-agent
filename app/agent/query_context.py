"""Business state and validated changes for a conversation turn."""

from calendar import monthrange
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.agent.olist_catalog import (
    DYNAMIC_DIMENSIONS,
    METRICS,
    PAYMENT_TYPES,
    Dimension,
    Metric,
    PaymentType,
    requested_dynamic_dimension,
)

ComparisonKind = Literal["previous_year", "previous_period", "custom"]
OrderStatus = Literal[
    "created",
    "approved",
    "invoiced",
    "processing",
    "shipped",
    "delivered",
    "unavailable",
    "canceled",
]
StateRole = Literal["customer", "seller"]
Category = Annotated[
    str, StringConstraints(min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$")
]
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
    "metrics",
    "period",
    "group_by",
    "customer_states",
    "order_statuses",
    "payment_types",
    "comparison",
    "custom_baseline",
    "exploration",
    "sort",
    "limit",
    "state_role",
    "product_categories",
    "review_score_lt",
    "dynamic_dimension",
]

OLIST_START = date(2016, 9, 4)
OLIST_END = date(2018, 10, 18)
PARTIAL_COVERAGE_NOTICE = "数据不完整，本次只统计 Olist 快照中有覆盖的日期。"


class QueryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResultOrdinal(QueryModel):
    ordinal: int = Field(ge=1, le=1000000)


class ResultById(QueryModel):
    result_id: UUID


ResultReference = Literal["first", "latest"] | ResultOrdinal | ResultById

TimeGrain = Literal["day", "week", "month", "quarter"]
PreferenceKey = Literal["time_grain", "metrics", "customer_scope"]


class CustomerScopeValue(QueryModel):
    customer_states: tuple[StateCode, ...] = Field(min_length=1, max_length=27)
    state_mode: Literal["include", "exclude"] = "include"


PreferenceValue = TimeGrain | tuple[Metric, ...] | CustomerScopeValue


def _validate_preference_value(
    key: PreferenceKey,
    value: PreferenceValue,
    metric_scope: Metric | None,
) -> None:
    if key == "time_grain":
        if not isinstance(value, str):
            raise ValueError("默认时间粒度必须是 day、week、month 或 quarter。")
    elif key == "metrics":
        if metric_scope is not None:
            raise ValueError("默认指标不能绑定到另一个指标。")
        if not isinstance(value, tuple) or not value:
            raise ValueError("默认指标必须是非空指标列表。")
    elif not isinstance(value, CustomerScopeValue):
        raise ValueError("默认地区必须是州代码和包含或排除方式。")


class PreferenceChange(QueryModel):
    """One explicit, owner-scoped long-term preference operation."""

    operation: Literal["set", "forget"]
    key: PreferenceKey
    metric_scope: Metric | None = None
    value: PreferenceValue | None = None
    all_scopes: bool = False

    @model_validator(mode="after")
    def validate_operation(self):
        if self.operation == "set":
            if self.all_scopes:
                raise ValueError("保存偏好时不能同时要求清除其他范围。")
            if self.value is None:
                raise ValueError("保存偏好必须给出值。")
            _validate_preference_value(self.key, self.value, self.metric_scope)
        else:
            if self.value is not None:
                raise ValueError("遗忘偏好时不能同时给出新值。")
            if self.all_scopes and self.metric_scope is not None:
                raise ValueError("全部遗忘时不能同时限定指标范围。")
        return self


class UserPreference(QueryModel):
    key: PreferenceKey
    metric_scope: Metric | None = None
    value: PreferenceValue
    updated_at: datetime
    source_turn_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_value(self):
        _validate_preference_value(self.key, self.value, self.metric_scope)
        return self


def shift_months(day: date, offset: int) -> date:
    year, index = divmod(day.year * 12 + day.month - 1 + offset, 12)
    month = index + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


class DateRange(QueryModel):
    start: date
    end: date

    @model_validator(mode="after")
    def check_range(self):
        if self.start >= self.end:
            raise ValueError("日期范围的结束日应晚于起始日")
        return self

    def previous_year(self) -> "DateRange":
        return DateRange(
            start=shift_months(self.start, -12), end=shift_months(self.end, -12)
        )

    def previous_period(self) -> "DateRange":
        months = (
            (self.end.year - self.start.year) * 12 + self.end.month - self.start.month
        )
        if (
            self.start.day != 1
            or self.end.day != 1
            or months not in (1, 3)
            or (months == 3 and (self.start.month - 1) % 3)
        ):
            raise ValueError("环比需要一个完整自然月或自然季度")
        return DateRange(start=shift_months(self.start, -months), end=self.start)


class TimeCoverage(QueryModel):
    status: Literal["full", "partial", "none", "unspecified"]
    requested_period: DateRange | None = None
    effective_period: DateRange | None = None


def measure_coverage(period: DateRange | None) -> TimeCoverage:
    if period is None:
        return TimeCoverage(status="unspecified")
    start, end = max(period.start, OLIST_START), min(period.end, OLIST_END)
    if start >= end:
        return TimeCoverage(status="none", requested_period=period)
    effective = DateRange(start=start, end=end)
    return TimeCoverage(
        status="full" if effective == period else "partial",
        requested_period=period,
        effective_period=effective,
    )


class SortSpec(QueryModel):
    metric: Metric
    direction: Literal["asc", "desc"] = "desc"
    by: Literal["value", "change", "pct"] = "value"


class QueryContext(QueryModel):
    metrics: tuple[Metric, ...] = ()
    period: DateRange | None = None
    group_by: tuple[Dimension, ...] = ()
    customer_states: tuple[StateCode, ...] = ()
    state_mode: Literal["include", "exclude"] | None = None
    state_role: StateRole = "customer"
    product_categories: tuple[Category, ...] = ()
    review_score_lt: int | None = Field(default=None, ge=1, le=6)
    order_statuses: tuple[OrderStatus, ...] = ()
    payment_types: tuple[PaymentType, ...] = ()
    comparison: ComparisonKind | None = None
    custom_baseline: DateRange | None = None
    exploration: str | None = Field(default=None, min_length=1, max_length=400)
    dynamic_dimension: str | None = None
    sort: SortSpec | None = None
    limit: int | None = Field(default=None, ge=1, le=200)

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
    values: tuple[Metric, ...] = Field(min_length=1, max_length=len(METRICS))


class GroupChange(QueryModel):
    op: Literal["set_group_by"]
    values: tuple[Dimension, ...] = Field(max_length=3)

    @model_validator(mode="after")
    def one_time_grain(self):
        if len(set(self.values) & {"day", "week", "month", "quarter"}) > 1:
            raise ValueError("每次查询只能选择一种时间粒度")
        return self


class StatesChange(QueryModel):
    op: Literal["set_states", "add_states", "remove_states", "set_excluded_states"]
    values: tuple[StateCode, ...] = Field(min_length=1, max_length=27)


class ClearStates(QueryModel):
    op: Literal["clear_states"]


class SetOrderStatuses(QueryModel):
    op: Literal["set_order_statuses"]
    values: tuple[OrderStatus, ...] = Field(max_length=8)


class SetPaymentTypes(QueryModel):
    op: Literal["set_payment_types"]
    values: tuple[PaymentType, ...] = Field(max_length=len(PAYMENT_TYPES))


class SetStateRole(QueryModel):
    op: Literal["set_state_role"]
    value: StateRole


class SetCategories(QueryModel):
    op: Literal["set_categories"]
    values: tuple[Category, ...] = Field(max_length=75)


class SetReviewScoreMax(QueryModel):
    op: Literal["set_review_score_max"]
    value: int | None = Field(ge=1, le=6)


class SetOrderBy(SortSpec):
    op: Literal["set_order_by"]


class SetLimit(QueryModel):
    op: Literal["set_limit"]
    value: int | None = Field(ge=1, le=200)


class ClearOrderBy(QueryModel):
    op: Literal["clear_order_by"]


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


StatisticKind = Literal["max", "min", "range", "mean", "sum", "share"]
ChartType = Literal["bar", "line"]
ExportFormat = Literal["csv", "json"]


class StatisticsAction(QueryModel):
    op: Literal["statistics"]
    statistic: StatisticKind
    metric: Metric | None = None
    share_value: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_share(self):
        if self.share_value is not None and self.statistic != "share":
            raise ValueError("只有占比计算可以指定要比较的分组值。")
        return self


class ChartAction(QueryModel):
    op: Literal["chart"]
    chart_type: ChartType | None = None


class ExportAction(QueryModel):
    op: Literal["export"]
    format: ExportFormat


class QueryDelta(QueryModel):
    intent: Literal[
        "new_topic",
        "refine",
        "clarify",
        "unsupported",
        "compare",
        "analysis",
        "reference",
        "summarize",
        "visualize",
        "export",
        "reset",
        "chat",
        "capabilities",
        "knowledge",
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
            | SetOrderStatuses
            | SetPaymentTypes
            | SetStateRole
            | SetCategories
            | SetReviewScoreMax
            | SetOrderBy
            | ClearOrderBy
            | SetLimit
            | ClearComparison
            | SetPeriod
            | RelativePeriod,
            Field(discriminator="op"),
        ],
        ...,
    ] = Field(default=(), max_length=12)
    message: str = Field(default="", max_length=256)
    preference: PreferenceChange | None = None
    reference: ResultReference | None = None
    start_new: bool = False
    explain: bool = False
    comparison: ComparisonKind | None = None
    custom_baseline: DateRange | None = None
    task: str | None = Field(default=None, min_length=1, max_length=400)
    dynamic_dimension: str | None = None
    statistic: StatisticKind | None = None
    statistic_metric: Metric | None = None
    share_value: str | None = Field(default=None, min_length=1, max_length=200)
    chart_type: ChartType | None = None
    export_format: ExportFormat | None = None
    post_actions: tuple[
        Annotated[
            StatisticsAction | ChartAction | ExportAction, Field(discriminator="op")
        ],
        ...,
    ] = Field(default=(), max_length=3)
    full_result: bool = False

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
        if (self.explain or self.comparison is not None) and self.intent != "compare":
            raise ValueError("只有对比意图可以指定对比方式或附加分析")
        if self.custom_baseline is not None and (
            self.intent != "compare" or self.comparison != "custom"
        ):
            raise ValueError("指定对照期需要自定义时段对比。")
        if self.start_new and self.intent not in ("compare", "explore", "clarify"):
            raise ValueError("该意图不支持另开查询计划")
        if (self.task is not None) != (self.intent == "explore"):
            raise ValueError("复杂分析必须明确分析目标")
        if self.intent in ("preference", "forget"):
            if self.preference is None:
                raise ValueError("偏好意图必须说明具体的偏好操作。")
            expected = "set" if self.intent == "preference" else "forget"
            if self.preference.operation != expected:
                raise ValueError("偏好操作与意图不一致。")
        elif self.preference is not None:
            raise ValueError("只有偏好或遗忘意图可以修改长期记忆")
        if self.dynamic_dimension is not None and (
            self.intent != "explore" or self.dynamic_dimension not in DYNAMIC_DIMENSIONS
        ):
            raise ValueError("动态维度需要走元数据检索")
        if (self.statistic is not None) != (self.intent == "summarize"):
            raise ValueError("结果计算需要明确计算方式")
        if self.statistic_metric is not None and self.intent != "summarize":
            raise ValueError("只有结果计算可以指定统计指标。")
        if self.share_value is not None and self.statistic != "share":
            raise ValueError("只有占比计算可以指定要比较的分组值。")
        if self.chart_type is not None and self.intent != "visualize":
            raise ValueError("只有绘图意图可以指定图表类型。")
        if self.export_format is not None and self.intent != "export":
            raise ValueError("只有导出意图可以指定文件类型。")
        if self.post_actions:
            if self.intent not in (
                "new_topic",
                "refine",
                "compare",
                "explore",
                "reference",
            ):
                raise ValueError("该意图不能附带后续结果操作。")
            if len({action.op for action in self.post_actions}) != len(
                self.post_actions
            ):
                raise ValueError("同一结果操作只允许一次。")
        if self.full_result and self.intent not in (
            "visualize",
            "summarize",
            "analysis",
            "export",
        ):
            raise ValueError("只在历史结果分析或图表引用时使用完整结果选项")
        if self.reference is not None and (
            self.start_new
            or self.intent
            not in (
                "refine",
                "compare",
                "clarify",
                "reference",
                "summarize",
                "analysis",
                "visualize",
                "export",
                "explore",
            )
        ):
            raise ValueError("该意图不支持引用历史查询")
        return self


def normalize_delta(question: str, delta: QueryDelta) -> QueryDelta:
    if delta.intent not in ("new_topic", "refine", "explore"):
        return delta
    if required := requested_dynamic_dimension(question):
        changes = []
        mistaken_group = {
            "seller_id": "seller_state",
            "seller_city": "seller_state",
            "customer_city": "customer_state",
        }[required]
        for change in delta.changes:
            if isinstance(change, GroupChange) and mistaken_group in change.values:
                change = change.model_copy(
                    update={
                        "values": tuple(
                            value for value in change.values if value != mistaken_group
                        )
                    }
                )
            changes.append(change)
        return delta.model_copy(
            update={
                "intent": "explore",
                "task": delta.task or question[:400],
                "changes": tuple(changes),
                "start_new": delta.start_new or delta.intent == "new_topic",
                "dynamic_dimension": required,
            }
        )
    if delta.intent == "new_topic" and not any(
        isinstance(change, (SetPeriod, RelativePeriod)) for change in delta.changes
    ):
        return delta.model_copy(update={"intent": "clarify", "start_new": True})
    return delta


class ResolvedQuery(QueryModel):
    status: Literal["ready", "clarification", "outside_coverage", "unsupported"]
    context: QueryContext
    changed: tuple[ContextField, ...]
    time_coverage: TimeCoverage
    message: str = ""
    comparison_period: DateRange | None = None
    comparison_coverage: TimeCoverage | None = None


def resolve_query(
    delta: QueryDelta, previous: QueryContext, as_of: date
) -> ResolvedQuery:
    """Apply the validated changes and gate execution on complete, covered input."""
    if delta.intent == "unsupported":
        return ResolvedQuery(
            status="unsupported",
            context=previous,
            changed=(),
            time_coverage=measure_coverage(previous.period),
            message=delta.message
            or "当前支持按月份、季度和买家州查询商品销售额或订单数。",
        )

    base = (
        QueryContext() if delta.intent == "new_topic" or delta.start_new else previous
    )
    revised = base.model_dump()
    if delta.intent == "compare":
        revised["comparison"] = delta.comparison or "previous_year"
        revised["custom_baseline"] = delta.custom_baseline
    if delta.intent == "explore":
        revised.update(
            exploration=delta.task,
            dynamic_dimension=delta.dynamic_dimension,
            metrics=(),
            comparison=None,
            custom_baseline=None,
        )
    for change in delta.changes:
        match change.op:
            case "set_metrics":
                revised["metrics"] = tuple(dict.fromkeys(change.values))
                if delta.intent != "explore":
                    revised["exploration"] = None
                    revised["dynamic_dimension"] = None
            case "add_metrics":
                revised["metrics"] = tuple(
                    dict.fromkeys((*revised["metrics"], *change.values))
                )
                if delta.intent != "explore":
                    revised["exploration"] = None
                    revised["dynamic_dimension"] = None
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
            case "set_state_role":
                old_role = revised["state_role"]
                revised["state_role"] = change.value
                old_dimension, new_dimension = (
                    f"{old_role}_state",
                    f"{change.value}_state",
                )
                revised["group_by"] = tuple(
                    dict.fromkeys(
                        new_dimension if dimension == old_dimension else dimension
                        for dimension in revised["group_by"]
                    )
                )
            case "set_categories":
                revised["product_categories"] = tuple(dict.fromkeys(change.values))
            case "set_review_score_max":
                revised["review_score_lt"] = change.value
            case "set_order_statuses":
                revised["order_statuses"] = tuple(dict.fromkeys(change.values))
            case "set_payment_types":
                revised["payment_types"] = tuple(dict.fromkeys(change.values))
            case "set_order_by":
                revised["sort"] = change.model_dump(exclude={"op"})
            case "clear_order_by":
                revised["sort"] = None
            case "set_limit":
                revised["limit"] = change.value
            case "clear_comparison":
                revised["comparison"] = None
                revised["custom_baseline"] = None
            case "set_period":
                revised["period"] = DateRange(start=change.start, end=change.end)
            case "set_relative_period":
                revised["period"] = change.resolve(as_of)

    explicit_sort = any(isinstance(change, SetOrderBy) for change in delta.changes)
    if not explicit_sort and revised["sort"] and not revised["exploration"]:
        sort = revised["sort"]
        if sort["metric"] not in revised["metrics"]:
            revised["sort"] = (
                {**sort, "metric": revised["metrics"][0]}
                if len(revised["metrics"]) == 1
                else None
            )
        if not revised["comparison"] and revised["sort"]:
            revised["sort"]["by"] = "value"
    context = QueryContext.model_validate(revised)
    changed = tuple(
        field
        for field in (
            "metrics",
            "period",
            "group_by",
            "customer_states",
            "state_role",
            "product_categories",
            "review_score_lt",
            "order_statuses",
            "payment_types",
            "comparison",
            "custom_baseline",
            "exploration",
            "dynamic_dimension",
            "sort",
            "limit",
        )
        if getattr(previous, field) != getattr(context, field)
        or (field == "customer_states" and previous.state_mode != context.state_mode)
    )

    coverage = measure_coverage(context.period)
    if coverage.status == "none":
        return ResolvedQuery(
            status="outside_coverage",
            context=context,
            changed=changed,
            time_coverage=coverage,
            message=f"请求时间与 Olist 数据覆盖范围没有重叠。可查询 {OLIST_START} 至 {OLIST_END - timedelta(days=1)}。",
        )

    missing = []
    if not context.metrics and not context.exploration:
        missing.append("要查的指标（商品销售额或订单数）")
    if not context.period:
        missing.append("下单时间范围")
    if context.comparison == "custom" and context.custom_baseline is None:
        missing.append("自定义对照期起止日期")
    if (
        context.sort
        and not context.exploration
        and context.sort.metric not in context.metrics
    ):
        missing.append("作为排序依据的查询指标")
    if context.sort and context.sort.by != "value" and not context.comparison:
        missing.append("要使用的对比方式（同比或环比）")
    if delta.intent == "clarify" or missing:
        message = delta.message or (
            f"请补充{'和'.join(missing)}。" if missing else "请确认本轮要调整的条件。"
        )
        return ResolvedQuery(
            status="clarification",
            context=context,
            changed=changed,
            time_coverage=coverage,
            message=message,
        )

    if context.exploration and context.payment_types:
        return ResolvedQuery(
            status="unsupported",
            context=previous,
            changed=(),
            time_coverage=measure_coverage(previous.period),
            message="支付方式筛选暂适用于标准问数。可以按时间或买家州统计指定支付方式的支付金额和订单数。",
        )

    sliced_items = bool(
        {"product_category", "seller_state"} & set(context.group_by)
        or context.product_categories
        or (context.state_role == "seller" and context.state_mode)
    )
    category_mismatch = sliced_items and any(
        not METRICS[metric].by_category for metric in context.metrics
    )
    payment_mismatch = "payment_type" in context.group_by and (
        sliced_items
        or set(context.metrics) - {"payment_orders", "paid_amount", "order_count"}
    )
    if (
        (context.exploration and context.comparison)
        or category_mismatch
        or payment_mismatch
    ):
        return ResolvedQuery(
            status="unsupported",
            context=previous,
            changed=(),
            time_coverage=measure_coverage(previous.period),
            message="支付方式分组可用于支付金额和支付订单数，请将支付明细与商品明细分别分析。"
            if payment_mismatch
            else "整笔订单的支付金额或客单价无法直接归给其中一个品类或卖家。请改为按买家州或时间分组。"
            if category_mismatch
            else "这个分析口径暂时只能按单个时段查询。可以先查一个时段，再指定另一个时段复查。",
        )
    if context.comparison and context.period:
        return resolve_comparison(context, changed, coverage)

    return ResolvedQuery(
        status="ready",
        context=context,
        changed=changed,
        time_coverage=coverage,
    )


def resolve_comparison(
    context: QueryContext, changed: tuple[ContextField, ...], coverage: TimeCoverage
) -> ResolvedQuery:
    period = coverage.requested_period
    assert period is not None
    try:
        if context.comparison == "custom":
            if context.custom_baseline is None:
                raise ValueError("缺少自定义对照期")
            baseline = context.custom_baseline
        else:
            baseline = (
                period.previous_period()
                if context.comparison == "previous_period"
                else period.previous_year()
            )
    except ValueError:
        return ResolvedQuery(
            status="clarification",
            context=context,
            changed=changed,
            time_coverage=coverage,
            message={
                "previous_period": "请指定一个完整自然月或自然季度进行环比。",
                "previous_year": "这段时间无法对应到去年的有效区间，请调整同比日期。",
                "custom": "请给出有明确起止日期的自定义对照期。",
            }.get(context.comparison, "请调整查询时段。"),
        )

    baseline_coverage = measure_coverage(baseline)
    current_effective = coverage.effective_period
    baseline_effective = baseline_coverage.effective_period
    if (
        context.comparison == "previous_year"
        and current_effective
        and baseline_effective
    ):
        start = max(current_effective.start, shift_months(baseline_effective.start, 12))
        end = min(current_effective.end, shift_months(baseline_effective.end, 12))
        if start < end:
            aligned_current = DateRange(start=start, end=end)
            try:
                aligned_baseline = aligned_current.previous_year()
            except ValueError:
                aligned_baseline = None
            if (
                aligned_baseline
                and baseline_effective.start <= aligned_baseline.start
                and aligned_baseline.end <= baseline_effective.end
            ):
                coverage = coverage.model_copy(
                    update={
                        "status": "full" if aligned_current == period else "partial",
                        "effective_period": aligned_current,
                    }
                )
                baseline_coverage = baseline_coverage.model_copy(
                    update={
                        "status": "full" if aligned_baseline == baseline else "partial",
                        "effective_period": aligned_baseline,
                    }
                )
                current_effective, baseline_effective = (
                    aligned_current,
                    aligned_baseline,
                )
            else:
                current_effective = baseline_effective = None
        else:
            current_effective = baseline_effective = None

    details = dict(
        context=context,
        changed=changed,
        time_coverage=coverage,
        comparison_coverage=baseline_coverage,
    )
    incomplete = [
        label
        for label, window in (("本期", coverage), ("对照期", baseline_coverage))
        if window.status != "full"
    ]
    if (
        not current_effective
        or not baseline_effective
        or (context.comparison in ("previous_period", "custom") and incomplete)
    ):
        return ResolvedQuery(
            status="outside_coverage",
            **details,
            message="两期在 Olist 快照中没有可对齐的日期。请调整查询时段。"
            if context.comparison == "previous_year"
            else f"{'和'.join(incomplete)}缺少完整的 Olist 数据。请指定两期均有完整数据的查询时段。",
        )
    current_days = (current_effective.end - current_effective.start).days
    baseline_days = (baseline_effective.end - baseline_effective.start).days
    time_groups = {"day", "week", "month", "quarter"} & set(context.group_by)
    if context.comparison == "custom" and time_groups & {"month", "quarter"}:
        grain = "month" if "month" in time_groups else "quarter"
        if calendar_bucket_lengths(current_effective, grain) != calendar_bucket_lengths(
            baseline_effective, grain
        ):
            return ResolvedQuery(
                status="clarification",
                **details,
                message="自定义两期的时间分组无法逐项对齐，请选择相同长度的日期分组或改为总量对比。",
            )
    if (
        "week" in context.group_by
        and (current_effective.start - baseline_effective.start).days % 7
    ):
        return ResolvedQuery(
            status="clarification",
            **details,
            message="两期的星期起点不同，按自然周比较会把不同天数组合在一起。请确认改按日或月比较。",
        )
    if current_days != baseline_days:
        if context.comparison == "custom" and not time_groups:
            if context.sort and context.sort.by == "pct":
                return ResolvedQuery(
                    status="clarification",
                    **details,
                    message="自定义两期天数不同，增长率无法直接比较。请改按绝对值或差额排序。",
                )
            return ResolvedQuery(
                status="ready", comparison_period=baseline_effective, **details
            )
        suggestion = (
            "请选择天数相同的相邻自然月或季度。"
            if context.comparison == "previous_period"
            else "请调整为天数相同的时段后再比较。"
        )
        return ResolvedQuery(
            status="clarification",
            **details,
            message=f"本期有 {current_days} 天，对照期有 {baseline_days} 天。{suggestion}",
        )
    return ResolvedQuery(
        status="ready", comparison_period=baseline_effective, **details
    )


def calendar_bucket_lengths(
    period: DateRange, grain: Literal["month", "quarter"]
) -> list[int]:
    """Sizes of the successive (possibly partial) calendar buckets in a period."""
    lengths = []
    current = period.start
    while current < period.end:
        month = current.month if grain == "month" else (current.month - 1) // 3 * 3 + 1
        boundary = shift_months(
            date(current.year, month, 1), 1 if grain == "month" else 3
        )
        end = min(boundary, period.end)
        lengths.append((end - current).days)
        current = end
    return lengths
