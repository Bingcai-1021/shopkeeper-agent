"""Render an owned saved result as a downloadable CSV or JSON response."""

import csv
import io
import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

ExportFormat = Literal["csv", "json"]
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)


def _rows(source: dict) -> list[dict]:
    data = source.get("data")
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("这份历史结果没有可导出的表格数据。")
    return data


def _json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"无法导出 {type(value).__name__} 类型")


def _safe_csv_cell(value):
    if isinstance(value, str):
        stripped = value.lstrip().lstrip("\ufeff").lstrip()
        if value.startswith(("\t", "\r", "\n")) or (
            stripped.startswith(("=", "+", "-", "@")) and not _NUMBER.fullmatch(value)
        ):
            return "'" + value
        return value
    if isinstance(value, (dict, list)):
        return _safe_csv_cell(
            json.dumps(value, ensure_ascii=False, default=_json_value)
        )
    return value


def export_result(source: dict, format: ExportFormat) -> dict:
    """Return download metadata. The authenticated endpoint renders the file on demand."""
    if format not in ("csv", "json"):
        raise ValueError("仅支持 CSV 或 JSON 导出。")
    rows = _rows(source)
    result_id = source.get("result_id")
    if not result_id:
        raise ValueError("这份结果没有可引用的结果编号。")
    return {
        "format": format,
        "result_id": str(result_id),
        "row_count": len(rows),
        "truncated": bool(source.get("truncated")),
    }


def render_export(source: dict, format: ExportFormat) -> bytes:
    """Return actual saved rows without modifying their business values or querying again."""
    rows = _rows(source)
    if format == "json":
        return json.dumps(
            rows, ensure_ascii=False, indent=2, default=_json_value
        ).encode("utf-8")
    if format != "csv":
        raise ValueError("仅支持 CSV 或 JSON 导出。")
    columns = list(dict.fromkeys(key for row in rows for key in row))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    if columns:
        writer.writerow([_safe_csv_cell(column) for column in columns])
    for row in rows:
        writer.writerow([_safe_csv_cell(row.get(column)) for column in columns])
    return stream.getvalue().encode("utf-8-sig")
