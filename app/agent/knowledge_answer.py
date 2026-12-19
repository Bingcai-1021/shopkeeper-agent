"""Answer definitions from the existing Olist metadata catalogue."""

import re
from datetime import timedelta
from functools import lru_cache

from yaml import safe_load

from app.agent.olist_catalog import CONFIG_DIR
from app.agent.query_context import OLIST_END, OLIST_START


@lru_cache(maxsize=1)
def catalogue() -> dict:
    with (CONFIG_DIR / "olist_meta_config.yaml").open(encoding="utf-8") as file:
        return safe_load(file)


def _contains(question: str, term: str) -> bool:
    if term.isascii():
        return bool(
            re.search(
                r"(?<![a-zA-Z0-9_])" + re.escape(term) + r"(?![a-zA-Z0-9_])",
                question,
                re.I,
            )
        )
    return term in question


def answer_knowledge(question: str) -> dict | None:
    """Return registered facts only, with their stable catalogue identifiers."""
    if re.search(r"(?:有哪些|包含哪些|有哪几张)(?:数据)?表(?:[？?。]|$)", question):
        tables = catalogue()["tables"]
        return {
            "message": "\n".join(
                f"{table['name']}：{table['description']}" for table in tables
            ),
            "sources": [table["name"] for table in tables],
        }
    if re.search(
        r"(?:数据|数据集|Olist).{0,12}(?:覆盖|时间范围|哪个年份|哪些年份|起止)",
        question,
        re.I,
    ):
        return {
            "message": f"Olist 数据覆盖 {OLIST_START} 至 {OLIST_END - timedelta(days=1)}（含结束日）。",
            "sources": ["olist_snapshot"],
        }
    facts = []
    sources = []
    for metric in catalogue()["metrics"]:
        names = [metric["name"], *metric.get("alias", [])]
        if any(_contains(question, name) for name in names):
            facts.append(
                f"{metric['name']}（{names[1] if len(names) > 1 else names[0]}）\n{metric['description']}"
            )
            sources.append(metric["name"])
    for table in catalogue()["tables"]:
        if _contains(question, table["name"]):
            facts.append(f"{table['name']}\n{table['description']}")
            sources.append(table["name"])
            if re.search(r"字段|列名|表结构", question):
                facts.append(
                    "字段包括 "
                    + "、".join(column["name"] for column in table["columns"])
                    + "。"
                )
        for column in table["columns"]:
            qualified = f"{table['name']}.{column['name']}"
            if _contains(question, column["name"]) and (
                qualified.lower() in question.lower()
                or not _contains(question, table["name"])
            ):
                facts.append(f"{qualified}\n{column['description']}")
                sources.append(qualified)
    if not facts:
        return None
    return {"message": "\n\n".join(facts), "sources": sources}


def explicit_knowledge_question(question: str) -> bool:
    return (
        bool(
            re.search(
                r"是什么|什么意思|如何计算|怎么计算|怎么算|计算口径|统计口径|指标定义|是否包含|有哪些字段|有哪些表|表结构|数据.{0,12}(?:覆盖|时间范围|哪些年份)",
                question,
            )
        )
        and answer_knowledge(question) is not None
    )


def contextual_definition_question(question: str) -> bool:
    """An explicit definition question referring to the active analytical task."""
    return explicit_knowledge_question(question) and bool(
        re.search(r"刚才|刚刚|上次|上一轮|这次|本次|前面|该次", question)
    )


def exact_definition_question(question: str) -> bool:
    """Only bypass the classifier for a bare registered metric definition."""
    normalized = question.strip().rstrip("？?。").strip()
    for metric in catalogue()["metrics"]:
        for name in (metric["name"], *metric.get("alias", [])):
            if re.fullmatch(
                r"(?:请问)?\s*"
                + re.escape(name)
                + r"\s*(?:是什么|什么意思|如何计算|怎么计算|怎么算|的(?:计算|统计)口径是什么)",
                normalized,
                re.I,
            ):
                return True
    return False
