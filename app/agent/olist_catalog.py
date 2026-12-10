"""Business names shared by the intent resolver and the deterministic SQL engine."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator
from yaml import safe_load

CONFIG_DIR = Path(__file__).resolve().parents[2] / "conf"


@dataclass(frozen=True)
class MetricDefinition:
    label: str
    column: str
    metadata: str
    aggregate: str
    source: str | None = None
    additive: bool = True
    integer: bool = False
    by_category: bool = True


def _load(name: str) -> dict:
    with (CONFIG_DIR / name).open(encoding="utf-8") as file:
        return safe_load(file)


_catalog = _load("olist_query_catalog.yaml")
METRICS = {key: MetricDefinition(**entry) for key, entry in _catalog["metrics"].items()}
DIMENSIONS = _catalog["dimensions"]
PAYMENT_TYPES = _catalog["payment_types"]
DYNAMIC_DIMENSIONS = _catalog.get("dynamic_dimensions", {})
_business_definitions = {
    item["name"]: {"definition": item["description"], "aliases": item.get("alias", [])}
    for item in _load("olist_meta_config.yaml")["metrics"]
}


def metric_key(key: str) -> str:
    if key not in METRICS:
        raise ValueError(f"未知指标 {key}")
    return key


def dimension_key(key: str) -> str:
    if key not in DIMENSIONS:
        raise ValueError(f"未知维度 {key}")
    return key


def payment_type_key(key: str) -> str:
    if key not in PAYMENT_TYPES:
        raise ValueError(f"未知支付方式 {key}")
    return key


Metric = Annotated[str, AfterValidator(metric_key)]
Dimension = Annotated[str, AfterValidator(dimension_key)]
PaymentType = Annotated[str, AfterValidator(payment_type_key)]


def prompt_catalog() -> dict:
    return {
        "metrics": {
            key: {
                "label": item.label,
                **_business_definitions[item.metadata],
                "by_category": item.by_category,
            }
            for key, item in METRICS.items()
        },
        "dimensions": DIMENSIONS,
        "payment_types": PAYMENT_TYPES,
        "dynamic_dimensions": {
            key: entry["label"] for key, entry in DYNAMIC_DIMENSIONS.items()
        },
    }


def requested_dynamic_dimension(question: str) -> str | None:
    return next(
        (
            key
            for key, entry in DYNAMIC_DIMENSIONS.items()
            if any(
                re.search(pattern, question, re.IGNORECASE)
                for pattern in entry["patterns"]
            )
        ),
        None,
    )
