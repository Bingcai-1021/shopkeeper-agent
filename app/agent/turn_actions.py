"""Derive comparison and presentation results from authorized query outputs."""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.agent.olist_catalog import METRICS
from app.agent.query_context import (
    PARTIAL_COVERAGE_NOTICE,
    ChartType,
    DateRange,
    QueryContext,
    measure_coverage,
)

METRIC_COLUMNS = {key: metric.column for key, metric in METRICS.items()}
METRIC_LABELS = {metric.column: metric.label for metric in METRICS.values()}
PERCENT_PRECISION = Decimal("0.01")


def percentage_suffix(context: QueryContext) -> str:
    return {
        "previous_period": "pop_pct",
        "custom": "custom_pct",
    }.get(context.comparison, "yoy_pct")


def comparison_label(context: QueryContext) -> str:
    return {
        "previous_period": "环比",
        "custom": "指定时段对比",
    }.get(context.comparison, "同比")


def comparison_notice(context: QueryContext, baseline_period: DateRange | None) -> str:
    if context.comparison != "custom" or not context.period or not baseline_period:
        return ""
    current_days = (context.period.end - context.period.start).days
    baseline_days = (baseline_period.end - baseline_period.start).days
    if current_days != baseline_days:
        return (
            f"本期有 {current_days} 天，对照期有 {baseline_days} 天。"
            "两期时长不同，仅展示实际数值和绝对差额，增长率保留为空。"
        )
    return ""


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
    suppress_percentage = bool(
        comparison_notice(context, baseline_period or context.custom_baseline)
    )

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
                        if old and change is not None and not suppress_percentage
                        else None
                    ),
                }
            )
        result.append(row)
    return result


def money(value: Decimal) -> str:
    return format(value, ".2f")


def metric_can_sum(context: QueryContext, metric: str) -> bool:
    """Only aggregate groups that partition the selected metric without overlap."""
    if not METRICS[metric].additive or context.exploration or context.dynamic_dimension:
        return False
    if metric in ("order_count", "payment_orders") and set(context.group_by) & {
        "product_category",
        "seller_state",
        "payment_type",
    }:
        return False
    return True


def summarize_result(
    source: dict | None,
    statistic: str,
    *,
    metric: str | None = None,
    share_value: str | None = None,
) -> dict:
    if not source or not source.get("context"):
        return {"status": "notice", "message": "请先查出一份包含所需指标的数据。"}
    context = QueryContext.model_validate(source["context"])
    if metric is None:
        if len(context.metrics) != 1:
            return {
                "status": "notice",
                "message": "这份结果含多个指标或未指定指标，请告诉我要计算哪个指标。",
            }
        metric = context.metrics[0]
    if metric not in context.metrics:
        return {
            "status": "notice",
            "message": "当前结果中没有指定指标，请选择已查询的指标。",
        }
    definition = METRICS[metric]
    values = [
        (Decimal(str(row[definition.column])), row)
        for row in source.get("data", [])
        if row.get(definition.column) is not None
    ]
    if not values:
        return {"status": "notice", "message": "这份结果没有可计算的数值。"}
    if statistic in ("sum", "share"):
        if not metric_can_sum(context, metric):
            return {
                "status": "notice",
                "message": "该指标在当前分组下不能直接求和，请查询可累加且互不重叠的结果。",
            }
        if context.limit is not None or source.get("truncated"):
            return {
                "status": "notice",
                "message": "保存的结果存在限量或截取，请先查询完整数据再计算总量或占比。",
            }
        if len(values) != len(source.get("data", [])):
            return {
                "status": "notice",
                "message": "该指标存在缺失值，请先取得完整结果。",
            }
    derived = {"statistic": statistic, "metric": metric}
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
    elif statistic == "mean":
        value = sum(item[0] for item in values) / len(values)
        message = (
            f"原结果中 {len(values)} 个分组的{definition.label}平均为 {money(value)}。"
        )
    elif statistic == "sum":
        value = sum(item[0] for item in values)
        message = f"原结果中{definition.label}合计为 {money(value)}。"
    elif statistic == "share":
        coverage = source.get("time_coverage") or {}
        if coverage.get("status", measure_coverage(context.period).status) != "full":
            return {
                "status": "notice",
                "message": "占比需要完整时间范围和分组数据，请先取得完整结果。",
            }
        if len(context.group_by) != 1:
            return {
                "status": "notice",
                "message": "占比需要一个明确的分组维度，请先按该维度查询。",
            }
        dimension = context.group_by[0]
        if any(dimension not in row or row[dimension] is None for _, row in values):
            return {"status": "notice", "message": "结果缺少用于计算占比的分组值。"}
        if len({str(row[dimension]) for _, row in values}) != len(values):
            return {"status": "notice", "message": "结果分组重复，不能直接计算占比。"}
        denominator = sum(item[0] for item in values)
        if denominator <= 0 or any(amount < 0 for amount, _ in values):
            return {
                "status": "notice",
                "message": "指标总量必须大于零且各组非负，才能计算占比。",
            }
        shares = [
            {
                dimension: row[dimension],
                "value": money(amount),
                "share_pct": money(
                    (100 * amount / denominator).quantize(
                        PERCENT_PRECISION, rounding=ROUND_HALF_UP
                    )
                ),
            }
            for amount, row in values
        ]
        derived.update(denominator=money(denominator))
        if share_value is not None:
            selected = [
                item
                for item in shares
                if str(item[dimension]).casefold() == share_value.casefold()
            ]
            if len(selected) != 1:
                return {
                    "status": "notice",
                    "message": "当前结果中没有唯一匹配的分组值，请指定表格中的分组。",
                }
            value = Decimal(selected[0]["share_pct"])
            derived["share_value"] = selected[0][dimension]
            message = f"{selected[0][dimension]} 的{definition.label}占保存结果总量的 {money(value)}%。"
        else:
            lines = [f"{item[dimension]}：{item['share_pct']}%" for item in shares]
            derived["shares"] = shares
            return {
                "status": "notice",
                "action": "summarize",
                "message": f"{definition.label}各组占比（合计 {money(denominator)}）："
                + "；".join(lines),
                "result_id": source["result_id"],
                "derived": derived,
            }
    else:
        return {"status": "notice", "message": "不支持该计算方式。"}
    if context.limit is not None or source.get("truncated"):
        message += " 本计算仅基于保存的限量结果。"
    if (source.get("time_coverage") or {}).get("status") == "partial":
        message += "\n" + PARTIAL_COVERAGE_NOTICE
    return {
        "status": "notice",
        "action": "summarize",
        "message": message,
        "result_id": source["result_id"],
        "derived": {**derived, "value": money(value)},
    }


def describe_comparison(result: dict) -> str:
    rows = result["data"]
    if not rows:
        return "两期都没有匹配订单。可以放宽筛选条件后重新比较。"

    context = QueryContext.model_validate(result["context"])
    label = comparison_label(context)
    raw_baseline = result.get("comparison_period")
    notice = comparison_notice(
        context, DateRange.model_validate(raw_baseline) if raw_baseline else None
    )
    details = [notice] if notice else []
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
            metric_can_sum(context, metric)
            and context.limit is None
            and not result.get("truncated")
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
    if context.limit is not None or result.get("truncated"):
        details.append("本分析仅基于保存的限量结果。")
    return "".join(details)


def replay_result(
    intent: Literal["reference", "visualize", "analysis"],
    source: dict | None,
    *,
    chart_type: ChartType | None = None,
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
                "message": "请先进行两期对比，我会基于保存的两期结果拆解变化。",
            }
        return {
            "status": "notice",
            "action": "analysis",
            "message": describe_comparison(source),
            "result_id": source["result_id"],
        }

    context = QueryContext.model_validate(source["context"])
    if len(context.group_by) != 1 or not context.metrics or not source.get("data"):
        return {
            "status": "notice",
            "message": "图表需要包含单一分组维度和有效指标的结果，请先按时间或类别查询。",
        }
    dimension = context.group_by[0]
    temporal = dimension in ("day", "week", "month", "quarter")
    chart_type = chart_type or ("line" if temporal else "bar")
    if chart_type == "line" and not temporal:
        return {
            "status": "notice",
            "message": "折线图需要有时间顺序的分组，请选择柱状图或按时间查询。",
        }
    series = []
    for metric in context.metrics:
        key = METRIC_COLUMNS[metric]
        label = METRIC_LABELS[key]
        series.append({"key": key, "label": label})
        if source.get("comparison_period"):
            baseline_label = {
                "previous_period": "上期",
                "custom": "对照期",
            }.get(context.comparison, "去年同期")
            series.append(
                {"key": f"{key}_previous", "label": f"{baseline_label}{label}"}
            )
    label = "折线图" if chart_type == "line" else "柱状图"
    description = "按月" if dimension == "month" else "分组"
    return {
        **source,
        "status": "notice",
        "action": "visualize",
        "changed": [],
        "message": f"已用这次保存的{description}结果绘制{label}。" + coverage_notice,
        "chart": {"type": chart_type, "x": dimension, "series": series},
    }
