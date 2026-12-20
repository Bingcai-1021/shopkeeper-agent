"""Compare real index retrieval modes without executing business SQL."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from statistics import mean
from time import perf_counter
from types import SimpleNamespace

from eval_manifest import build_manifest
from rag_metrics import average_scores
from run_olist import CALLBACK, TRACE, Usage
from yaml import safe_load

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


async def run(args):
    from app.agent.nodes.extract_keywords import extract_keywords
    from app.agent.nodes.hybrid_recall import make_retriever
    from app.agent.nodes.recall_column import recall_column
    from app.agent.nodes.recall_metric import recall_metric
    from app.agent.nodes.recall_value import recall_value
    from app.agent.sql_cases import current_sql_case_fingerprint
    from app.clients.embedding_client_manager import embedding_client_manager
    from app.clients.es_client_manager import es_client_manager
    from app.clients.mysql_client_manager import meta_mysql_client_manager
    from app.clients.qdrant_client_manager import qdrant_client_manager
    from app.conf.app_config import app_config
    from app.repositories.es.metadata_es_repository import MetadataESRepository
    from app.repositories.es.value_es_repository import ValueESRepository
    from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
    from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
    from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository

    embedding_client_manager.init()
    es_client_manager.init()
    qdrant_client_manager.init()
    meta_mysql_client_manager.init()
    meta_session = meta_mysql_client_manager.session_factory()
    context = {
        "embedding_client": embedding_client_manager.client,
        "column_qdrant_repository": ColumnQdrantRepository(
            qdrant_client_manager.client
        ),
        "metric_qdrant_repository": MetricQdrantRepository(
            qdrant_client_manager.client
        ),
        "value_es_repository": ValueESRepository(es_client_manager.client),
        "metadata_es_repository": MetadataESRepository(es_client_manager.client),
        "meta_mysql_repository": MetaMySQLRepository(meta_session),
    }
    runtime = SimpleNamespace(context=context, stream_writer=lambda _: None)
    fixture = safe_load(args.fixture.read_text(encoding="utf-8"))["queries"]
    report = {
        "manifest": build_manifest(
            fixture=args.fixture,
            source=ROOT,
            app_config=app_config,
            sql_case_fingerprint=current_sql_case_fingerprint(),
            jobs=1,
        ),
        "modes": {},
    }
    try:
        for mode in args.modes.split(","):
            records = []
            for spec in fixture:
                started = perf_counter()
                usage = {"tokens": 0, "model_calls": 0, "usage_calls": 0}
                trace_token = TRACE.set(usage)
                callback_token = CALLBACK.set(Usage())
                row = {
                    "id": spec["id"],
                    "gold": {
                        kind: spec.get(kind, [])
                        for kind in ("columns", "metrics", "values")
                    },
                }
                try:
                    async with asyncio.timeout(45):
                        state = {"query": spec["question"]}
                        state.update(await extract_keywords(state, runtime))
                        if mode == "legacy":
                            parts = await asyncio.gather(
                                recall_column(state, runtime),
                                recall_metric(state, runtime),
                                recall_value(state, runtime),
                            )
                            result = {
                                key: values
                                for part in parts
                                for key, values in part.items()
                            }
                            groups = [
                                result["retrieved_column_infos"],
                                result["retrieved_metric_infos"],
                                result["retrieved_value_infos"],
                            ]
                        else:
                            result = await make_retriever(context, mode).retrieve(
                                state["query"], keywords=state["keywords"]
                            )
                            groups = [result.columns, result.metrics, result.values]
                            row["trace"] = result.trace
                            if result.trace.get("degraded"):
                                row["status"] = "BLOCKED"
                        row["actual"] = {
                            kind: [item.id for item in items]
                            for kind, items in zip(
                                ("columns", "metrics", "values"), groups, strict=True
                            )
                        }
                        row.setdefault("status", "PASS")
                except Exception as error:
                    row.update(status="BLOCKED", error=type(error).__name__)
                finally:
                    CALLBACK.reset(callback_token)
                    TRACE.reset(trace_token)
                row["usage"] = usage
                row["duration_ms"] = round((perf_counter() - started) * 1000)
                records.append(row)
                print(mode, row["id"], row["status"], flush=True)
            measured = [record for record in records if record["status"] == "PASS"]
            latencies = sorted(record["duration_ms"] for record in measured)
            report["modes"][mode] = {
                "records": records,
                "metrics": {
                    kind: {
                        str(k): average_scores(records, kind, k) for k in (5, 10, 15)
                    }
                    for kind in ("columns", "metrics", "values")
                },
                "measured": len(measured),
                "mean_latency_ms": mean(latencies) if latencies else None,
                "p95_latency_ms": latencies[
                    max(0, (95 * len(latencies) + 99) // 100 - 1)
                ]
                if latencies
                else None,
                "mean_tokens": mean(record["usage"]["tokens"] for record in measured)
                if measured
                else None,
            }
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    finally:
        await meta_session.close()
        await meta_mysql_client_manager.close()
        await qdrant_client_manager.close()
        await es_client_manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixture", type=Path, default=Path(__file__).with_name("rag_retrieval.yaml")
    )
    parser.add_argument("--modes", default="legacy,hybrid,reranked")
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
