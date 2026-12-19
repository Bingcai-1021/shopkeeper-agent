"""Independent MySQL reference for the Olist conversation evaluation."""

from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import bindparam, text

SNAPSHOT_START = date(2016, 9, 4)
SNAPSHOT_END = date(2018, 10, 18)
CENT = Decimal("0.01")
MONEY_OR_COUNT = frozenset(
    {
        "gmv",
        "freight_amount",
        "paid_amount",
        "payment_orders",
        "order_count",
        "units_sold",
    }
)
DELIVERED_ONLY = frozenset({"gmv", "units_sold", "aov"})
METRICS = {
    "order_count": ("order_count", "COUNT(*)"),
    "payment_orders": ("payment_orders", "COUNT(o.paid_order_id)"),
    "gmv": (
        "gmv_brl",
        "COALESCE(SUM(IF(o.order_status = 'delivered', o.sales, 0)), 0)",
    ),
    "freight_amount": ("freight_brl", "COALESCE(SUM(o.freight), 0)"),
    "paid_amount": ("paid_brl", "COALESCE(SUM(o.paid), 0)"),
    "aov": ("aov_brl", "AVG(IF(o.order_status = 'delivered', o.sales, NULL))"),
    "units_sold": (
        "units_sold",
        "COALESCE(SUM(IF(o.order_status = 'delivered', o.units, 0)), 0)",
    ),
    "avg_review_score": ("avg_review_score", "AVG(r.review_score)"),
    "avg_delivery_days": (
        "avg_delivery_days",
        """CAST(SUM(IF(o.order_status = 'delivered' AND o.actual >= o.purchased,
                   TIMESTAMPDIFF(SECOND, o.purchased, o.actual), NULL)) AS DECIMAL(30, 12))
           / (86400.000000 * NULLIF(SUM(o.order_status = 'delivered' AND o.actual >= o.purchased), 0))""",
    ),
    "late_delivery_rate": (
        "late_delivery_rate",
        """CAST(SUM(IF(o.order_status = 'delivered' AND o.actual IS NOT NULL AND o.estimated IS NOT NULL,
                 IF(DATE(o.actual) > DATE(o.estimated), 100, 0), NULL)) AS DECIMAL(30, 12))
           / NULLIF(SUM(o.order_status = 'delivered' AND o.actual IS NOT NULL AND o.estimated IS NOT NULL), 0)""",
    ),
}
DIMENSIONS = {
    "day": "DATE(o.purchased)",
    "week": "DATE_SUB(DATE(o.purchased), INTERVAL WEEKDAY(o.purchased) DAY)",
    "month": "DATE_FORMAT(o.purchased, '%Y-%m')",
    "quarter": "CONCAT(YEAR(o.purchased), '-Q', QUARTER(o.purchased))",
    "customer_state": "o.customer_state",
    "customer_city": "o.customer_city",
    "product_category": "o.product_category",
    "seller_state": "o.seller_state",
    "seller_id": "o.seller_id",
    "seller_city": "o.seller_city",
    "payment_type": "o.payment_type",
}
ITEM_GROUPS = {
    "product_category": (
        "p.category_en",
        "JOIN products p ON p.product_id = i.product_id",
    ),
    "seller_state": ("s.seller_state", "JOIN sellers s ON s.seller_id = i.seller_id"),
    "seller_id": ("i.seller_id", ""),
    "seller_city": ("s.seller_city", "JOIN sellers s ON s.seller_id = i.seller_id"),
}


def _day(value: date | str) -> date:
    return date.fromisoformat(value) if isinstance(value, str) else value


def _move_by_months(value: date, count: int) -> date:
    year, month = divmod(value.year * 12 + value.month - 1 + count, 12)
    month += 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def reference_periods(
    context: dict,
) -> tuple[tuple[date, date], tuple[date, date] | None] | None:
    """Return the independently aligned current and comparison windows, if queryable."""
    if not (period := context.get("period")):
        return None
    start, end = _day(period["start"]), _day(period["end"])
    current = max(start, SNAPSHOT_START), min(end, SNAPSHOT_END)
    if current[0] >= current[1]:
        return None
    if not (comparison := context.get("comparison")):
        return current, None
    if comparison == "previous_year":
        current = (
            max(current[0], _move_by_months(SNAPSHOT_START, 12)),
            min(current[1], _move_by_months(SNAPSHOT_END, 12)),
        )
        baseline = tuple(_move_by_months(day, -12) for day in current)
    elif comparison == "previous_period":
        months = 12 * (end.year - start.year) + end.month - start.month
        if start.day != 1 or end.day != 1 or months not in (1, 3):
            return None
        if months == 3 and start.month not in (1, 4, 7, 10):
            return None
        if (start, end) != current:
            return None
        baseline = _move_by_months(start, -months), start
    else:
        return None
    if (
        current[0] >= current[1]
        or not SNAPSHOT_START <= baseline[0] < baseline[1] <= SNAPSHOT_END
        or current[1] - current[0] != baseline[1] - baseline[0]
        or "week" in context.get("group_by", ())
        and (current[0] - baseline[0]).days % 7
    ):
        return None
    return current, baseline


def compare_reference_periods(context: dict, outcome: dict) -> list[str]:
    """Check response coverage metadata independently of the data aggregates."""
    if not (periods := reference_periods(context)):
        return ["no valid reference period for the reported query"]
    current, baseline = periods
    expected_current = dict(
        zip(("start", "end"), (day.isoformat() for day in current), strict=True)
    )
    requested = context["period"]
    coverage = outcome.get("time_coverage") or {}
    issues = []
    if coverage.get("effective_period") != expected_current:
        issues.append(
            f"effective period: expected {expected_current}, got {coverage.get('effective_period')}"
        )
    expected_status = (
        "full"
        if all(
            _day(requested[key]).isoformat() == value
            for key, value in expected_current.items()
        )
        else "partial"
    )
    if coverage.get("status") != expected_status:
        issues.append(
            f"coverage status: expected {expected_status}, got {coverage.get('status')}"
        )
    expected_baseline = (
        dict(zip(("start", "end"), (day.isoformat() for day in baseline), strict=True))
        if baseline
        else None
    )
    if outcome.get("comparison_period") != expected_baseline:
        issues.append(
            f"comparison period: expected {expected_baseline}, got {outcome.get('comparison_period')}"
        )
    if (
        baseline
        and (outcome.get("comparison_coverage") or {}).get("effective_period")
        != expected_baseline
    ):
        issues.append(f"comparison coverage does not match {expected_baseline}")
    return issues


def _membership(column: str, key: str, mode: str, values: tuple, params: dict) -> str:
    if not values:
        return "0 = 1" if mode == "include" else "1 = 1"
    params[key] = values
    operator = "NOT IN" if mode == "exclude" else "IN"
    return f"{column} {operator} :{key}"


async def _query_rows(session, context: dict, bounds: tuple[date, date]) -> list[dict]:
    """Aggregate source tables at independently selected order and dimension grains."""
    metrics = tuple(context["metrics"])
    groups = tuple(context.get("group_by", ()))
    item_groups = [name for name in groups if name in ITEM_GROUPS]
    params = {"start": bounds[0], "end": bounds[1]}
    predicates = [
        "o.order_purchase_timestamp >= :start",
        "o.order_purchase_timestamp < :end",
    ]
    if all(metric in DELIVERED_ONLY for metric in metrics):
        predicates.append("o.order_status = 'delivered'")
    if statuses := context.get("order_statuses"):
        predicates.append(
            _membership(
                "o.order_status", "statuses", "include", tuple(statuses), params
            )
        )
    item_predicates = []
    item_dimensions = set(item_groups)
    if context.get("state_mode") or context.get("customer_states"):
        seller_scope = context.get("state_role") == "seller"
        state_filter = _membership(
            "s.seller_state" if seller_scope else "c.customer_state",
            "states",
            context.get("state_mode") or "include",
            tuple(context.get("customer_states", ())),
            params,
        )
        if seller_scope:
            item_dimensions.add("seller_state")
            item_predicates.append(state_filter)
        else:
            predicates.append(state_filter)
    if categories := context.get("product_categories"):
        item_dimensions.add("product_category")
        item_predicates.append(
            _membership(
                "p.category_en", "categories", "include", tuple(categories), params
            )
        )
    if (review_score_lt := context.get("review_score_lt")) is not None:
        params["review_score_lt"] = review_score_lt
        predicates.append(
            "EXISTS (SELECT 1 FROM order_reviews score "
            "WHERE score.order_id = o.order_id AND score.review_score < :review_score_lt)"
        )

    ctes = [
        f"""scoped_orders AS (
            SELECT o.order_id, o.order_status, c.customer_state, c.customer_city,
                   o.order_purchase_timestamp AS purchased,
                   o.order_delivered_customer_date AS actual,
                   o.order_estimated_delivery_date AS estimated
            FROM orders o JOIN customers c ON c.customer_id = o.customer_id
            WHERE {" AND ".join(predicates)}
        )"""
    ]
    joins = []
    source_columns = []
    if item_dimensions or set(metrics).intersection(
        {"gmv", "freight_amount", "aov", "units_sold"}
    ):
        extra_selects = "".join(
            f", {ITEM_GROUPS[name][0]} AS {name}" for name in item_groups
        )
        extra_joins = " ".join(
            ITEM_GROUPS[name][1]
            for name in sorted(item_dimensions)
            if ITEM_GROUPS[name][1]
        )
        where_items = (
            f"WHERE {' AND '.join(item_predicates)}" if item_predicates else ""
        )
        extra_grouping = "".join(f", {ITEM_GROUPS[name][0]}" for name in item_groups)
        ctes.append(f"""items AS (
            SELECT i.order_id, SUM(i.price) AS sales, SUM(i.freight_value) AS freight,
                   COUNT(i.order_item_id) AS units {extra_selects}
            FROM scoped_orders so JOIN order_items i ON i.order_id = so.order_id
            {extra_joins} {where_items}
            GROUP BY i.order_id {extra_grouping}
        )""")
        joins.append(
            f"{'JOIN' if item_dimensions else 'LEFT JOIN'} items i ON i.order_id = so.order_id"
        )
        source_columns.extend(
            f"COALESCE(i.{name}, 0) AS {name}" for name in ("sales", "freight", "units")
        )
        source_columns.extend(f"i.{name}" for name in item_groups)

    if (
        "paid_amount" in metrics
        or "payment_orders" in metrics
        or "payment_type" in groups
    ):
        by_type = "payment_type" in groups
        payment_type = ", pay.payment_type" if by_type else ""
        ctes.append(f"""payments AS (
            SELECT pay.order_id, SUM(pay.payment_value) AS paid {payment_type}
            FROM scoped_orders so JOIN order_payments pay ON pay.order_id = so.order_id
            GROUP BY pay.order_id {payment_type}
        )""")
        joins.append(
            f"{'JOIN' if by_type else 'LEFT JOIN'} payments p ON p.order_id = so.order_id"
        )
        source_columns.append("COALESCE(p.paid, 0) AS paid")
        source_columns.append("p.order_id AS paid_order_id")
        if by_type:
            source_columns.append("p.payment_type")

    base_columns = ", ".join(["so.*", *source_columns])
    ctes.append(
        f"order_buckets AS (SELECT {base_columns} FROM scoped_orders so {' '.join(joins)})"
    )
    extra_projection = [f"{DIMENSIONS[name]} AS `{name}`" for name in groups]
    projection = ", ".join(
        extra_projection
        + [f"{METRICS[name][1]} AS {METRICS[name][0]}" for name in metrics]
    )
    review_join = (
        "LEFT JOIN order_reviews r ON r.order_id = o.order_id"
        if "avg_review_score" in metrics
        else ""
    )
    grouping = ", ".join(f"`{key}`" for key in groups)
    group_by = f"GROUP BY {grouping}" if grouping else ""
    statement = text(f"""WITH {", ".join(ctes)}
        SELECT {projection} FROM order_buckets o {review_join}
        {group_by} HAVING COUNT(*) > 0""")
    for name in ("categories", "states", "statuses"):
        if name in params:
            statement = statement.bindparams(bindparam(name, expanding=True))
    result = await session.execute(statement, params)
    return [dict(row) for row in result.mappings()]


def _calendar_key(value, group, current, baseline):
    if value is None or baseline is None:
        return value
    month_gap = 12 * (current.year - baseline.year) + current.month - baseline.month
    if group == "day":
        return _day(value) + (current - baseline)
    if group == "week":
        current_monday = current - timedelta(days=current.weekday())
        baseline_monday = baseline - timedelta(days=baseline.weekday())
        return _day(value) + (current_monday - baseline_monday)
    if group in ("month", "quarter"):
        year, part = str(value).split("-")
        start_month = (int(part[1:]) - 1) * 3 + 1 if group == "quarter" else int(part)
        shifted = _move_by_months(date(int(year), start_month, 1), month_gap)
        if group == "quarter":
            return f"{shifted.year:04d}-Q{(shifted.month - 1) // 3 + 1}"
        return shifted.isoformat()[:7]
    return value


def _decimal(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _with_comparison(
    context: dict,
    current_rows: list[dict],
    baseline_rows: list[dict],
    current: date,
    baseline: date,
) -> list[dict]:
    groups = tuple(context.get("group_by", ()))
    key_current = {tuple(row[name] for name in groups): row for row in current_rows}
    key_baseline = {
        tuple(_calendar_key(row[name], name, current, baseline) for name in groups): row
        for row in baseline_rows
    }
    suffix = "pop_pct" if context["comparison"] == "previous_period" else "yoy_pct"
    output = []
    for key in key_current.keys() | key_baseline.keys():
        row = dict(zip(groups, key, strict=True))
        for metric in context["metrics"]:
            column = METRICS[metric][0]
            default = 0 if metric in MONEY_OR_COUNT else None
            new = _decimal(key_current.get(key, {}).get(column, default))
            old = _decimal(key_baseline.get(key, {}).get(column, default))
            change = None if new is None or old is None else new - old
            percent = (
                None
                if not old or change is None
                else (100 * change / old).quantize(CENT, rounding=ROUND_HALF_UP)
            )
            row.update(
                {
                    column: new,
                    f"{column}_previous": old,
                    f"{column}_change": change,
                    f"{column}_{suffix}": percent,
                }
            )
        output.append(row)
    return output


def _sort_rows(context: dict, rows: list[dict], comparison: bool) -> list[dict]:
    groups = context.get("group_by", ())
    # MySQL orders NULL before regular dimension labels. Comparison is sorted in Python.
    rows = sorted(
        rows,
        key=lambda row: tuple(
            ((str(value),) if comparison else (value is not None, str(value)))
            for value in (row[name] for name in groups)
        ),
    )
    if sort := context.get("sort"):
        column = METRICS[sort["metric"]][0]
        if sort.get("by") == "change":
            column += "_change"
        elif sort.get("by") == "pct":
            column += (
                "_pop_pct"
                if context.get("comparison") == "previous_period"
                else "_yoy_pct"
            )
        measurable = [row for row in rows if row[column] is not None]

        # Comparison differences are displayed at two decimals and ranked at that precision.
        def rank(row):
            value = _decimal(row[column])
            return value.quantize(CENT) if comparison else value

        ranked = sorted(
            measurable, key=rank, reverse=sort.get("direction", "desc") == "desc"
        )
        if context.get("limit") is None:
            ranked.extend(row for row in rows if row[column] is None)
        rows = ranked
    return rows[: context.get("limit")]


async def reference_rows(session, context: dict, outcome: dict) -> list[dict] | None:
    """Return expected rows using raw warehouse data and an explicit evaluation plan.

    An unstructured exploration requires a test-owned plan with canonical metrics and
    dimensions. Other unsupported combinations return None. Runtime SQL and data from
    the response are never used by this oracle.
    """
    if outcome.get("status") not in (None, "ok", "empty", "notice"):
        return None
    metrics = set(context.get("metrics", ()))
    groups = set(context.get("group_by", ()))
    sort = context.get("sort") or {}
    item_slice = (
        groups.intersection(ITEM_GROUPS)
        or context.get("product_categories")
        or context.get("state_role") == "seller"
        and (context.get("state_mode") or context.get("customer_states"))
    )
    if (
        not metrics
        or metrics - METRICS.keys()
        or groups - DIMENSIONS.keys()
        or sort
        and sort.get("metric") not in metrics
        or sort.get("by") in {"change", "pct"}
        and not context.get("comparison")
        or item_slice
        and metrics.intersection({"paid_amount", "payment_orders", "aov"})
        or "payment_type" in groups
        and (metrics - {"order_count", "paid_amount", "payment_orders"} or item_slice)
    ):
        return None
    if not (periods := reference_periods(context)):
        return None
    current, baseline = periods
    rows = await _query_rows(session, context, current)
    if baseline:
        previous = await _query_rows(session, context, baseline)
        rows = _with_comparison(context, rows, previous, current[0], baseline[0])
    return _sort_rows(context, rows, baseline is not None)


def _same(column: str, actual, expected) -> bool:
    if actual is None or expected is None:
        return actual is expected
    if column in DIMENSIONS:
        return str(actual) == str(expected)
    try:
        actual, expected = _decimal(actual), _decimal(expected)
    except InvalidOperation, ValueError, TypeError:
        return actual == expected
    if not actual.is_finite() or not expected.is_finite():
        return False
    if (
        column.endswith(("_pct", "_previous", "_change"))
        or "avg_" in column
        or column == "late_delivery_rate"
        or column == "aov_brl"
    ):
        return abs(actual - expected) <= Decimal("0.005001")
    return actual == expected


def compare_reference_rows(
    actual: list[dict], expected: list[dict], *, ordered: bool = True
) -> list[str]:
    """Report field-level differences and detect missing, duplicate, or misordered rows."""
    if len(actual) != len(expected):
        return [f"row count: expected {len(expected)}, got {len(actual)}"]
    if not ordered:

        def dimensions(row):
            return tuple(str(row[name]) for name in DIMENSIONS if name in row)

        actual = sorted(actual, key=dimensions)
        expected = sorted(expected, key=dimensions)
    issues = []
    for position, (got, want) in enumerate(zip(actual, expected, strict=True), 1):
        if got.keys() != want.keys():
            issues.append(
                f"row {position} columns: expected {sorted(want)}, got {sorted(got)}"
            )
            continue
        for column, value in want.items():
            if not _same(column, got[column], value):
                issues.append(
                    f"row {position} {column}: expected {value!r}, got {got[column]!r}"
                )
    return issues
