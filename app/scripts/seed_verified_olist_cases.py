"""Explicitly admit two training-only examples after independent MySQL reconciliation."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text

from app.agent.query_context import DateRange, QueryContext
from app.agent.sql_cases import (
    CaseDraft,
    CaseEvidence,
    SQLCase,
    current_sql_case_fingerprint,
)
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.models.base import Base
from app.repositories.mysql.dw.scoped_olist_query import ScopedOlistRepository
from app.repositories.mysql.meta.sql_case_repository import (
    SQL_CASE_TABLES,
    SQLCaseRecord,
    SQLCaseRepository,
)

PERIOD = DateRange(start=date(2017, 11, 1), end=date(2017, 12, 1))


@dataclass(frozen=True)
class Example:
    draft: CaseDraft
    reference_sql: str


EXAMPLES = (
    Example(
        CaseDraft(
            family="train_max_single_payment_record",
            question="2017年11月每种支付方式最大的单条支付记录金额是多少？",
            sql="""SELECT p.payment_type AS payment_type, MAX(p.payment_value) AS max_payment_brl
FROM orders o JOIN order_payments p ON p.order_id = o.order_id
GROUP BY p.payment_type""",
            description="按支付记录粒度求单条记录最大值，非订单实付总额。",
            context=QueryContext(
                period=PERIOD,
                group_by=("payment_type",),
                exploration="各支付方式最大单条记录金额",
            ),
        ),
        """SELECT payment_type, MAX(payment_value) AS max_payment_brl
FROM order_payments WHERE order_id IN (
  SELECT order_id FROM orders WHERE order_purchase_timestamp >= :start
  AND order_purchase_timestamp < :end
) GROUP BY payment_type""",
    ),
    Example(
        CaseDraft(
            family="train_max_product_weight_in_purchased_category",
            question="2017年11月买家下单涉及的商品中，每个英文品类的最大商品重量是多少克？",
            sql="""SELECT p.category_en AS product_category, MAX(p.product_weight_g) AS max_weight_g
FROM orders o JOIN order_items i ON i.order_id = o.order_id
JOIN products p ON p.product_id = i.product_id GROUP BY p.category_en""",
            description="在期间内被下单的商品中按英文品类统计最大单件重量，单位克。",
            context=QueryContext(
                period=PERIOD,
                group_by=("product_category",),
                exploration="每个商品品类最大商品重量",
            ),
        ),
        """SELECT category_en AS product_category, MAX(product_weight_g) AS max_weight_g
FROM products WHERE product_id IN (
  SELECT product_id FROM order_items WHERE order_id IN (
    SELECT order_id FROM orders WHERE order_purchase_timestamp >= :start
    AND order_purchase_timestamp < :end
  )
) GROUP BY category_en""",
    ),
)


def row_digest(rows: list[dict]) -> str:
    def comparable(value):
        return format(value.normalize(), "f") if isinstance(value, Decimal) else value

    canonical = sorted(
        json.dumps(
            {key: comparable(value) for key, value in row.items()},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        for row in rows
    )
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()


async def verify_example(example: Example, repository: SQLCaseRepository) -> SQLCase:
    draft = example.draft
    async with dw_mysql_client_manager.session_factory() as session:
        warehouse = ScopedOlistRepository(session, draft.context)
        await warehouse.validate(draft.sql)
        observed = await warehouse.run(draft.sql)
        response = await session.execute(
            text(example.reference_sql), {"start": PERIOD.start, "end": PERIOD.end}
        )
        expected = [dict(row) for row in response.mappings()]
    expected_digest, observed_digest = row_digest(expected), row_digest(observed)
    if (
        not expected
        or len(expected) != len(observed)
        or expected_digest != observed_digest
    ):
        raise ValueError(f"Independent reconciliation failed: {draft.family}")
    evidence = CaseEvidence(
        reference=example.reference_sql,
        details=f"Read-only MySQL independent query; {len(expected)} rows; 2017-11-01 to 2017-12-01 exclusive; matching SHA-256 of sorted canonical result rows.",
        expected=expected_digest,
        observed=observed_digest,
    )
    async with repository.sessions() as session:
        record = await session.scalar(
            select(SQLCaseRecord).where(SQLCaseRecord.family == draft.family)
        )
        previous = SQLCase.model_validate(record.record) if record else None
    if previous is None:
        previous = await repository.create(draft)
    elif (
        CaseDraft.model_validate(
            previous.model_dump(include=set(CaseDraft.model_fields))
        )
        != draft
    ):
        raise ValueError(f"Existing case has different content: {draft.family}")
    elif (
        previous.status == "verified"
        and previous.fingerprint == current_sql_case_fingerprint()
        and previous.evidence == evidence
    ):
        return previous
    elif previous.status != "draft":
        previous = await repository.edit(
            previous.id, draft, expected_revision=previous.revision
        )
    return await repository.verify(
        previous.id,
        "independent_sql_oracle",
        evidence,
        expected_revision=previous.revision,
    )


async def main():
    meta_mysql_client_manager.init()
    dw_mysql_client_manager.init()
    try:
        async with meta_mysql_client_manager.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=SQL_CASE_TABLES)
        repository = SQLCaseRepository(meta_mysql_client_manager.session_factory)
        for example in EXAMPLES:
            case = await verify_example(example, repository)
            print(
                json.dumps(
                    {
                        "family": case.family,
                        "case_id": str(case.id),
                        "status": case.status,
                        "revision": case.revision,
                        "reference_digest": case.evidence.expected,
                    },
                    ensure_ascii=False,
                )
            )
    finally:
        await dw_mysql_client_manager.close()
        await meta_mysql_client_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
