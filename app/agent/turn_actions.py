"""Derive comparison and presentation results from authorized query outputs."""

from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.agent.query_context import QueryContext

METRIC_COLUMNS = {"gmv": "gmv_brl", "order_count": "order_count"}
METRIC_LABELS = {"gmv_brl": "商品销售额（BRL）", "order_count": "订单数"}
PERCENT_PRECISION = Decimal("0.01")


def compare_rows(
    context: QueryContext, current: list[dict], previous: list[dict]
) -> list[dict]:
    """Align last year's periods with the current periods and compare group values."""
    dimensions = context.group_by

    def key_for(row: dict, *, baseline: bool) -> tuple:
        values = []
        for dimension in dimensions:
            value = row[dimension]
            if baseline and dimension in ("month", "quarter"):
                year, period = value.split("-")
                value = f"{int(year) + 1:04d}-{period}"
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
            column_name = METRIC_COLUMNS[metric]
            now = Decimal(str(current_groups.get(key, {}).get(column_name, 0)))
            old = Decimal(str(previous_groups.get(key, {}).get(column_name, 0)))
            change = now - old
            as_value = int if metric == "order_count" else money
            row.update(
                {
                    column_name: as_value(now),
                    f"{column_name}_previous": as_value(old),
                    f"{column_name}_change": as_value(change),
                    f"{column_name}_yoy_pct": (
                        format(
                            (100 * change / old).quantize(
                                PERCENT_PRECISION, rounding=ROUND_HALF_UP
                            ),
                            ".2f",
                        )
                        if old
                        else None
                    ),
                }
            )
        result.append(row)
    return result


def money(value: Decimal) -> str:
    return format(value, ".2f")


def describe_comparison(result: dict) -> str:
    rows = result["data"]
    if not rows:
        return "两期都没有匹配订单。可以放宽筛选条件后重新比较。"

    context = QueryContext.model_validate(result["context"])
    details = []
    for metric in context.metrics:
        column_name = METRIC_COLUMNS[metric]
        change_key = f"{column_name}_change"
        change = sum(Decimal(str(row[change_key])) for row in rows)
        unit = " BRL" if metric == "gmv" else " 笔"
        format_value = money if metric == "gmv" else lambda value: str(int(value))
        details.append(
            f"{METRIC_LABELS[column_name]}同比变化 {format_value(change)}{unit}。"
        )
        worst = min(rows, key=lambda row: Decimal(str(row[change_key])))
        if context.group_by and Decimal(str(worst[change_key])) < 0:
            label = " · ".join(
                str(worst[dimension] or "未知") for dimension in context.group_by
            )
            details.append(
                f"{label} 的下降额最大，为 {format_value(abs(Decimal(str(worst[change_key]))))}{unit}。"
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
    if intent == "reference":
        return {
            **source,
            "action": "reference",
            "changed": [],
            "message": "已恢复这次查询的结果和条件。",
        }
    if intent == "analysis":
        if not source.get("comparison_period"):
            return {
                "status": "notice",
                "message": "请先说「和去年同期比较」，我会基于两期结果拆解变化。",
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
            series.append({"key": f"{key}_previous", "label": f"去年同期{label}"})
    return {
        **source,
        "status": "notice",
        "action": "visualize",
        "changed": [],
        "message": "已用这次保存的按月结果绘制折线图。",
        "chart": {"x": "month", "series": series},
    }
