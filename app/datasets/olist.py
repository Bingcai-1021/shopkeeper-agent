"""Load the Olist CSV snapshot and expose order-level financials and reviews."""

from csv import DictReader
from datetime import UTC, datetime
from decimal import Decimal
from io import TextIOWrapper
from itertools import batched
from pathlib import Path
from zipfile import ZipFile

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    select,
    text,
)
from sqlalchemy.engine import Connection

OLIST_WAREHOUSE = "dw_olist"
metadata = MetaData()

customers = Table(
    "customers",
    metadata,
    Column("customer_id", String(32), primary_key=True),
    Column("customer_unique_id", String(32), nullable=False, index=True),
    Column("customer_zip_code_prefix", String(5)),
    Column("customer_city", String(128)),
    Column("customer_state", String(2), index=True),
)
products = Table(
    "products",
    metadata,
    Column("product_id", String(32), primary_key=True),
    Column("product_category_name", String(128)),
    Column("category_en", String(128), index=True),
    Column("product_name_length", Integer),
    Column("product_description_length", Integer),
    Column("product_photos_qty", Integer),
    Column("product_weight_g", Integer),
    Column("product_length_cm", Integer),
    Column("product_height_cm", Integer),
    Column("product_width_cm", Integer),
)
sellers = Table(
    "sellers",
    metadata,
    Column("seller_id", String(32), primary_key=True),
    Column("seller_zip_code_prefix", String(5)),
    Column("seller_city", String(128)),
    Column("seller_state", String(2), index=True),
)
orders = Table(
    "orders",
    metadata,
    Column("order_id", String(32), primary_key=True),
    Column("customer_id", ForeignKey(customers.c.customer_id), nullable=False),
    Column("order_status", String(24), nullable=False),
    Column("order_purchase_timestamp", DateTime, nullable=False, index=True),
    Column("order_approved_at", DateTime),
    Column("order_delivered_carrier_date", DateTime),
    Column("order_delivered_customer_date", DateTime),
    Column("order_estimated_delivery_date", DateTime),
)
order_items = Table(
    "order_items",
    metadata,
    Column("order_id", ForeignKey(orders.c.order_id), primary_key=True),
    Column("order_item_id", Integer, primary_key=True),
    Column("product_id", ForeignKey(products.c.product_id), nullable=False, index=True),
    Column("seller_id", ForeignKey(sellers.c.seller_id), nullable=False, index=True),
    Column("shipping_limit_date", DateTime),
    Column("price", Numeric(12, 2), nullable=False),
    Column("freight_value", Numeric(12, 2), nullable=False),
)
order_payments = Table(
    "order_payments",
    metadata,
    Column("order_id", ForeignKey(orders.c.order_id), primary_key=True),
    Column("payment_sequential", Integer, primary_key=True),
    Column("payment_type", String(24), nullable=False),
    Column("payment_installments", Integer),
    Column("payment_value", Numeric(12, 2), nullable=False),
)
order_reviews = Table(
    "order_reviews",
    metadata,
    Column("order_id", ForeignKey(orders.c.order_id), primary_key=True),
    Column("review_score", Integer, nullable=False),
    CheckConstraint("review_score BETWEEN 1 AND 5", name="ck_order_reviews_score"),
)

REVIEW_SOURCE = "olist_order_reviews_dataset.csv"

ORDER_FINANCIALS = """
SELECT o.order_id,
       COALESCE(i.merchandise_amount, 0) AS merchandise_amount,
       COALESCE(i.freight_amount, 0) AS freight_amount,
       COALESCE(p.paid_amount, 0) AS paid_amount,
       COALESCE(i.item_count, 0) AS item_count,
       COALESCE(p.payment_count, 0) AS payment_count
FROM orders AS o
LEFT JOIN (
    SELECT order_id, SUM(price) AS merchandise_amount, SUM(freight_value) AS freight_amount,
           COUNT(*) AS item_count
    FROM order_items GROUP BY order_id
) AS i ON i.order_id = o.order_id
LEFT JOIN (
    SELECT order_id, SUM(payment_value) AS paid_amount, COUNT(*) AS payment_count
    FROM order_payments GROUP BY order_id
) AS p ON p.order_id = o.order_id
"""

SOURCE_NAMES = {
    "product_name_length": "product_name_lenght",
    "product_description_length": "product_description_lenght",
}


def _convert(column: Column, value: str | None):
    if value is None or value == "":
        return None
    if isinstance(column.type, DateTime):
        return datetime.fromisoformat(value)
    if isinstance(column.type, Integer):
        return int(value)
    if isinstance(column.type, Numeric):
        return Decimal(value)
    return value


def _rows(archive: ZipFile, table: Table, translations: dict[str, str]):
    filename = f"olist_{table.name}_dataset.csv"
    with archive.open(filename) as csv_file:
        reader = DictReader(TextIOWrapper(csv_file, encoding="utf-8-sig", newline=""))
        required = {
            SOURCE_NAMES.get(column.name, column.name)
            for column in table.columns
            if not column.nullable
        }
        missing = required.difference(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{filename} 缺少必需字段：{', '.join(sorted(missing))}")
        for raw in reader:
            record = {
                column.name: _convert(
                    column, raw.get(SOURCE_NAMES.get(column.name, column.name))
                )
                for column in table.columns
                if column.name != "category_en"
            }
            if table is products:
                record["category_en"] = translations.get(
                    record["product_category_name"]
                )
            yield record


def _review_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.min
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(UTC).replace(tzinfo=None)
    return timestamp


def _review_rows(archive: ZipFile) -> list[dict[str, str | int]]:
    if REVIEW_SOURCE not in archive.namelist():
        raise ValueError(f"Olist ZIP 缺少文件：{REVIEW_SOURCE}")

    latest: dict[str, tuple[datetime, datetime, str, int]] = {}
    with archive.open(REVIEW_SOURCE) as csv_file:
        reader = DictReader(TextIOWrapper(csv_file, encoding="utf-8-sig", newline=""))
        if missing := {"order_id", "review_score"}.difference(reader.fieldnames or ()):
            raise ValueError(
                f"{REVIEW_SOURCE} 缺少必需字段：{', '.join(sorted(missing))}"
            )
        for raw in reader:
            order_id = (raw["order_id"] or "").strip()
            try:
                score = int(raw["review_score"] or "")
            except ValueError:
                continue
            if not order_id or not 1 <= score <= 5:
                continue
            rank = (
                _review_timestamp(raw.get("review_answer_timestamp")),
                _review_timestamp(raw.get("review_creation_date")),
                raw.get("review_id") or "",
                score,
            )
            if order_id not in latest or rank > latest[order_id]:
                latest[order_id] = rank

    if not latest:
        raise ValueError(f"Olist 快照中的 {order_reviews.name} 表缺少有效评分")
    return [
        {"order_id": order_id, "review_score": rank[-1]}
        for order_id, rank in latest.items()
    ]


def _validate_target(connection: Connection) -> None:
    if (
        connection.dialect.name == "mysql"
        and connection.engine.url.database != OLIST_WAREHOUSE
    ):
        raise ValueError(f"Olist 导入的目标必须是 {OLIST_WAREHOUSE}")


def import_reviews(connection: Connection, archive_path: Path) -> dict[str, int]:
    """Add ratings to an existing warehouse without replacing any rows."""
    _validate_target(connection)
    with ZipFile(archive_path) as archive:
        rows = _review_rows(archive)

    with connection.begin():
        order_reviews.create(connection, checkfirst=True)

    count = 0
    with connection.begin():
        existing = set(connection.scalars(select(order_reviews.c.order_id)))
        missing = (row for row in rows if row["order_id"] not in existing)
        for batch in batched(missing, 1000):
            connection.execute(order_reviews.insert(), list(batch))
            count += len(batch)
    return {order_reviews.name: count}


def import_snapshot(connection: Connection, archive_path: Path) -> dict[str, int]:
    """Replace the seven tables in one transaction after creating the schema objects."""
    _validate_target(connection)

    tables = (
        customers,
        products,
        sellers,
        orders,
        order_items,
        order_payments,
        order_reviews,
    )
    with ZipFile(archive_path) as archive:
        expected_files = {f"olist_{table.name}_dataset.csv" for table in tables}
        expected_files.add("product_category_name_translation.csv")
        if missing := expected_files.difference(archive.namelist()):
            raise ValueError(f"Olist ZIP 缺少文件：{', '.join(sorted(missing))}")

        with archive.open("product_category_name_translation.csv") as csv_file:
            reader = DictReader(
                TextIOWrapper(csv_file, encoding="utf-8-sig", newline="")
            )
            translations = {
                row["product_category_name"]: row["product_category_name_english"]
                for row in reader
            }
        reviews = _review_rows(archive)

        with connection.begin():
            metadata.create_all(connection)
            view_prefix = (
                "CREATE OR REPLACE VIEW"
                if connection.dialect.name == "mysql"
                else "CREATE VIEW IF NOT EXISTS"
            )
            connection.execute(
                text(f"{view_prefix} order_financials AS {ORDER_FINANCIALS}")
            )

        counts = {}
        with connection.begin():
            for table in reversed(tables):
                connection.execute(table.delete())
            for table in tables:
                counts[table.name] = 0
                rows = (
                    reviews
                    if table is order_reviews
                    else _rows(archive, table, translations)
                )
                for batch in batched(rows, 1000):
                    connection.execute(table.insert(), list(batch))
                    counts[table.name] += len(batch)
                if not counts[table.name]:
                    raise ValueError(f"Olist 快照中的 {table.name} 表为空")
    return counts
