"""Derive comparison and presentation results from authorized query outputs."""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.agent.olist_catalog import METRICS
from app.agent.query_context import PARTIAL_COVERAGE_NOTICE, DateRange, QueryContext

METRIC_COLUMNS = {key: metric.column for key, metric in METRICS.items()}
METRIC_LABELS = {metric.column: metric.label for metric in METRICS.values()}
PERCENT_PRECISION = Decimal("0.01")


def percentage_suffix(context: QueryContext) -> str:
    return "pop_pct" if context.comparison == "previous_period" else "yoy_pct"


def rank_rows(context: QueryContext, rows: list[dict]) -> list[dict]:
    """Rank only after both result sets have been joined on comparable dimensions."""
    if context.sort:
        column = METRICS[context.sort.metric].column
        match context.sort.by:
            case "change":
                column += "_change"
            case "pct":
                column += f"_{percentage_suffix(context)}"
        ordered = sorted(
            (row for row in rows if row.get(column) is not None),
            key=lambda row: Decimal(str(row[column])),
            reverse=context.sort.direction == "desc",
        )
        if context.limit is None:
            ordered.extend(row for row in rows if row.get(column) is None)
        rows = ordered
    return rows[: context.limit]


def compare_rows(
    context: QueryContext,
    current: list[dict],
    previous: list[dict],
    baseline_period: DateRange | None = None,
) -> list[dict]:
    """Align time buckets in both fully validated periods before comparing values."""
    dimensions = context.group_by
    month_offset, quarter_offset = 12, 4
    day_offset = timedelta(0)
    if context.period and baseline_period:
        start, baseline_start = context.period.start, baseline_period.start
        year_gap = start.year - baseline_start.year
        month_offset = year_gap * 12 + start.month - baseline_start.month
        quarter_offset = (
            year_gap * 4 + (start.month - 1) // 3 - (baseline_start.month - 1) // 3
        )
        day_offset = start - baseline_start
    suffix = percentage_suffix(context)

    def key_for(row: dict, *, baseline: bool) -> tuple:
        values = []
        for dimension in dimensions:
            value = row[dimension]
            if dimension in ("day", "week"):
                value = date.fromisoformat(value) if isinstance(value, str) else value
                value = (value + day_offset if baseline else value).isoformat()
            if baseline and dimension in ("month", "quarter"):
                year, period = value.split("-")
                if dimension == "month":
                    year, index = divmod(
                        int(year) * 12 + int(period) - 1 + month_offset, 12
                    )
                    value = f"{year:04d}-{index + 1:02d}"
                else:
                    year, index = divmod(
                        int(year) * 4 + int(period[1:]) - 1 + quarter_offset, 4
                    )
                    value = f"{year:04d}-Q{index + 1}"
            values.append(value)
        return tuple(values)

    current_groups = {key_for(row, baseline=False): row for row in current}
    previous_groups = {key_for(row, baseline=True): row for row in previous}
    result = []
    for key in sorted(
        current_groups.keys() | previous_groups.keys(),
        key=lambda values: tuple(str(v) for v in values),
    ):
        row = dict(zip(dimensions, key, strict=True))
        for metric in context.metrics:
            definition = METRICS[metric]
            column_name = definition.column
            default = 0 if definition.additive else None
            current_value = current_groups.get(key, {}).get(column_name, default)
            baseline_value = previous_groups.get(key, {}).get(column_name, default)
            now = Decimal(str(current_value)) if current_value is not None else None
            old = Decimal(str(baseline_value)) if baseline_value is not None else None
            change = now - old if now is not None and old is not None else None
            as_value = int if definition.integer else money
            row.update(
                {
                    column_name: as_value(now) if now is not None else None,
                    f"{column_name}_previous": as_value(old)
                    if old is not None
                    else None,
                    f"{column_name}_change": as_value(change)
                    if change is not None
                    else None,
                    f"{column_name}_{suffix}": (
                        format(
                            (100 * change / old).quantize(
                                PERCENT_PRECISION, rounding=ROUND_HALF_UP
                            ),
                            ".2f",
                        )
                        if old and change is not None
                        else None
                    ),
                }
            )
        result.append(row)
    return result


def money(value: Decimal) -> str:
    return format(value, ".2f")


def summarize_result(source: dict | None, statistic: str) -> dict:
    message = "请先查出一份含单个指标的数据，我可以直接在结果上计算。"
    if not source or len(source["context"]["metrics"]) != 1:
        return {"status": "notice", "message": message}
    context = QueryContext.model_validate(source["context"])
    definition = METRICS[context.metrics[0]]
    values = [
        (Decimal(str(row[definition.column])), row)
        for row in source.get("data", [])
        if row.get(definition.column) is not None
    ]
    if not values:
        return {"status": "notice", "message": "这份结果没有可计算的数值。"}
    highest = max(values, key=lambda item: item[0])
    lowest = min(values, key=lambda item: item[0])
    if statistic in ("max", "min"):
        value, row = highest if statistic == "max" else lowest
        dimensions = " · ".join(str(row.get(key, "未知")) for key in context.group_by)
        label = "最高" if statistic == "max" else "最低"
        message = f"{definition.label}{label}为 {money(value)}。"
        if dimensions:
            message = f"{dimensions}的" + message
    elif statistic == "range":
        value = highest[0] - lowest[0]
        message = f"原结果中最高与最低的{definition.label}相差 {money(value)}。"
    else:
        value = sum(item[0] for item in values) / len(values)
        message = (
            f"原结果中 {len(values)} 个分组的{definition.label}平均为 {money(value)}。"
        )
    return {
        "status": "notice",
        "action": "summarize",
        "message": message,
        "result_id": source["result_id"],
        "derived": {
            "statistic": statistic,
            "metric": context.metrics[0],
            "value": money(value),
        },
    }


def describe_comparison(result: dict) -> str:
    rows = result["data"]
    if not rows:
        return "两期都没有匹配订单。可以放宽筛选条件后重新比较。"

    context = QueryContext.model_validate(result["context"])
    label = "环比" if context.comparison == "previous_period" else "同比"
    details = []
    for metric in context.metrics:
        definition = METRICS[metric]
        column_name = definition.column
        change_key = f"{column_name}_change"
        comparable = [row for row in rows if row.get(change_key) is not None]
        if not comparable:
            details.append(f"{definition.label}缺少可比较的两期指标值。")
            continue
        format_value = (
            money if not definition.integer else lambda value: str(int(value))
        )
        if not context.group_by or (
            definition.additive
            and "product_category" not in context.group_by
            and context.limit is None
        ):
            change = sum(Decimal(str(row[change_key])) for row in comparable)
            details.append(f"{definition.label}{label}变化 {format_value(change)}。")
        worst = min(comparable, key=lambda row: Decimal(str(row[change_key])))
        if context.group_by and Decimal(str(worst[change_key])) < 0:
            group_label = " · ".join(
                str(worst[dimension] or "未知") for dimension in context.group_by
            )
            details.append(
                f"{group_label} 的{definition.label}下降最多，降幅为 {format_value(abs(Decimal(str(worst[change_key]))))}。"
            )
    if not context.group_by:
        details.append("可以按月或买家州分组，进一步查看各组的变化。")
    return "".join(details)


def replay_result(
    intent: Literal["reference", "visualize", "analysis"], source: dict | None
) -> dict:
    if not source:
        return {
            "status": "notice",
            "message": "当前找不到可引用的查询结果，请先完成一轮问数。",
        }
    coverage_notice = (
        "\n" + PARTIAL_COVERAGE_NOTICE
        if (source.get("time_coverage") or {}).get("status") == "partial"
        else ""
    )
    if intent == "reference":
        return {
            **source,
            "action": "reference",
            "changed": [],
            "message": "已恢复这次查询的结果和条件。" + coverage_notice,
        }
    if intent == "analysis":
        if not source.get("comparison_period"):
            return {
                "status": "notice",
                "message": "请先做同比或环比，我会基于两期结果拆解变化。",
            }
        return {
            "status": "notice",
            "action": "analysis",
            "message": describe_comparison(source),
            "result_id": source["result_id"],
        }

    context = QueryContext.model_validate(source["context"])
    if context.group_by != ("month",) or not context.metrics or not source.get("data"):
        return {
            "status": "notice",
            "message": "折线图需要有数据的按月结果。请先说「按月统计」。",
        }
    series = []
    for metric in context.metrics:
        key = METRIC_COLUMNS[metric]
        label = METRIC_LABELS[key]
        series.append({"key": key, "label": label})
        if source.get("comparison_period"):
            baseline_label = (
                "上期" if context.comparison == "previous_period" else "去年同期"
            )
            series.append(
                {"key": f"{key}_previous", "label": f"{baseline_label}{label}"}
            )
    return {
        **source,
        "status": "notice",
        "action": "visualize",
        "changed": [],
        "message": "已用这次保存的按月结果绘制折线图。" + coverage_notice,
        "chart": {"x": "month", "series": series},
    }
