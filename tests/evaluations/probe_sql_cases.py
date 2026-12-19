"""Real few-shot integration probe using training-only cases and a changed period."""

import argparse
import asyncio
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def canonical(rows):
    return sorted(
        [
            (
                str(row[0]) if row[0] is not None else "",
                format(Decimal(str(row[1])).normalize(), "f")
                if row[1] is not None
                else "",
            )
            for row in rows
        ]
    )


async def run(output: Path):
    from sqlalchemy import text

    from app.agent.query_context import DateRange
    from app.api.dependencies import get_query_service
    from app.clients.embedding_client_manager import embedding_client_manager
    from app.clients.es_client_manager import es_client_manager
    from app.clients.mysql_client_manager import (
        dw_mysql_client_manager,
        meta_mysql_client_manager,
    )
    from app.clients.qdrant_client_manager import qdrant_client_manager
    from app.repositories.es.value_es_repository import ValueESRepository
    from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
    from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
    from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
    from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
    from app.scripts.seed_verified_olist_cases import EXAMPLES
    from main import app

    example = EXAMPLES[0]
    period = DateRange(start=date(2018, 2, 1), end=date(2018, 3, 1))
    plan = example.draft.context.model_copy(
        update={"period": period, "exploration": "按支付方式求单条支付记录金额的最大值"}
    )
    async with app.router.lifespan_context(app):
        async with (
            meta_mysql_client_manager.session_factory() as meta,
            dw_mysql_client_manager.session_factory() as dw,
        ):
            service = await get_query_service(
                MetaMySQLRepository(meta),
                embedding_client_manager.client,
                DWMySQLRepository(dw),
                ColumnQdrantRepository(qdrant_client_manager.client),
                MetricQdrantRepository(qdrant_client_manager.client),
                ValueESRepository(es_client_manager.client),
            )
            rows, proof = await service.explore(plan, lambda event: None)
            expected = await dw.execute(
                text(example.reference_sql), {"start": period.start, "end": period.end}
            )
            expected_rows = [tuple(row) for row in expected.all()]
            # The model may return a Chinese column alias. Match the known
            # dimension value and the independently computed numeric measure.
            valid = all(len(row) == 2 for row in rows)
            categories = {row[0] for row in expected_rows}
            observed_rows = []
            for row in rows:
                values = list(row.values())
                keys = [value for value in values if value in categories]
                if len(keys) != 1:
                    valid = False
                    break
                observed_rows.append(
                    (keys[0], next(value for value in values if value != keys[0]))
                )
            matched = valid and canonical(observed_rows) == canonical(expected_rows)
            trace = proof.get("case_trace", {})
            result = {
                "scope": "training-only probe; excluded from held-out scores",
                "injected_case_ids": trace.get("injected", []),
                "case_trace": trace,
                "matched_independent_sql": matched,
                "rows": len(rows),
                "sql": proof["sql"],
                "status": "PASS" if matched and trace.get("injected") else "FAIL",
            }
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(result, ensure_ascii=False))
            return result["status"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.output)) == "PASS" else 1)
