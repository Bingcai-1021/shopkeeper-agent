from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from sqlalchemy import create_engine, inspect, text


class OlistDatasetTests(TestCase):
    def test_runtime_config_uses_one_account_for_both_olist_schemas(self):
        with patch.dict(
            "os.environ",
            {"LLM_API_KEY": "offline-test", "SHOPKEEPER_MYSQL_PASSWORD": "mysql-test"},
        ):
            from app.conf.app_config import load_app_config

            olist = load_app_config()

        self.assertEqual(
            (olist.db_dw.database, olist.db_meta.database), ("dw_olist", "meta_olist")
        )
        for database in (olist.db_dw, olist.db_meta):
            self.assertEqual(database.user, "baicai1021")
            self.assertEqual(database.password, "mysql-test")

    def test_reimport_keeps_one_order_and_does_not_multiply_money(self):
        from app.datasets.olist import import_snapshot

        files = {
            "customers": (
                "customer_id,customer_unique_id,customer_zip_code_prefix,customer_city,customer_state\n"
                "customer,person,01234,são paulo,SP\n"
            ),
            "products": "product_id,product_category_name\nproduct,beleza_saude\n",
            "sellers": (
                "seller_id,seller_zip_code_prefix,seller_city,seller_state\n"
                "seller,04567,são paulo,SP\n"
            ),
            "orders": (
                "order_id,customer_id,order_status,order_purchase_timestamp,"
                "order_delivered_customer_date,order_estimated_delivery_date\n"
                "order,customer,delivered,2018-03-01 15:00:00,,2018-03-05 00:00:00\n"
            ),
            "order_items": (
                "order_id,order_item_id,product_id,seller_id,shipping_limit_date,price,freight_value\n"
                "order,1,product,seller,2018-03-02 00:00:00,10.50,1.10\n"
                "order,2,product,seller,2018-03-02 00:00:00,20.75,2.20\n"
            ),
            "order_payments": (
                "order_id,payment_sequential,payment_type,payment_installments,payment_value\n"
                "order,1,credit_card,1,30.00\n"
                "order,2,voucher,1,4.55\n"
            ),
            "order_reviews": "order_id,review_score\norder,4\n",
        }
        with TemporaryDirectory() as directory:
            archive_path = Path(directory) / "olist.zip"
            with ZipFile(archive_path, "w") as archive:
                for name, contents in files.items():
                    archive.writestr(f"olist_{name}_dataset.csv", contents)
                archive.writestr(
                    "product_category_name_translation.csv",
                    "product_category_name,product_category_name_english\n"
                    "beleza_saude,health_beauty\n",
                )

            engine = create_engine("sqlite://")
            try:
                with engine.connect() as connection:
                    for _ in range(2):
                        counts = import_snapshot(connection, archive_path)
                        self.assertEqual(counts["orders"], 1)
                        self.assertEqual(counts.get("order_reviews"), 1)
                    financials = connection.execute(
                        text(
                            "SELECT order_id, merchandise_amount, freight_amount, paid_amount, "
                            "item_count, payment_count FROM order_financials"
                        )
                    ).one()
                    self.assertEqual(financials.order_id, "order")
                    self.assertAlmostEqual(financials.merchandise_amount, 31.25)
                    self.assertAlmostEqual(financials.freight_amount, 3.30)
                    self.assertAlmostEqual(financials.paid_amount, 34.55)
                    self.assertEqual(
                        (financials.item_count, financials.payment_count), (2, 2)
                    )
                    category = connection.scalar(
                        text("SELECT category_en FROM products")
                    )
                    self.assertEqual(category, "health_beauty")
                    self.assertEqual(
                        connection.scalar(
                            text("SELECT review_score FROM order_reviews")
                        ),
                        4,
                    )
            finally:
                engine.dispose()

    def test_additive_review_import_selects_one_valid_latest_score_per_order(self):
        from app.datasets import olist

        with TemporaryDirectory() as directory:
            archive_path = Path(directory) / "olist.zip"
            with ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "olist_order_reviews_dataset.csv",
                    "review_id,order_id,review_score,review_creation_date,review_answer_timestamp\n"
                    "a,answer,5,2018-01-02,2018-01-03\n"
                    "b,answer,1,2018-01-03,2018-01-02\n"
                    "c,answer,6,2018-01-04,2018-01-04\n"
                    "b,created,3,2018-01-01,2018-01-04\n"
                    "a,created,4,2018-01-02,2018-01-04\n"
                    "b,review-id,2,2018-01-02,2018-01-03\n"
                    "a,review-id,5,2018-01-02,2018-01-03\n"
                    "a,tie,4,,\n"
                    "a,tie,2,,\n"
                    "a,invalid,1.5,,\n"
                    "a,invalid,0,,\n"
                    "a,,1,,\n",
                )

            engine = create_engine("sqlite://")
            self.addCleanup(engine.dispose)
            with engine.begin() as connection:
                olist.metadata.create_all(
                    connection, tables=[olist.customers, olist.orders]
                )
                connection.execute(
                    text(
                        "INSERT INTO customers (customer_id, customer_unique_id) VALUES ('customer', 'person')"
                    )
                )
                connection.execute(
                    text(
                        "INSERT INTO orders (order_id, customer_id, order_status, order_purchase_timestamp) "
                        "VALUES (:order_id, 'customer', 'delivered', '2018-01-01')"
                    ),
                    [
                        {"order_id": order_id}
                        for order_id in (
                            "answer",
                            "created",
                            "review-id",
                            "tie",
                            "invalid",
                        )
                    ],
                )
            with engine.connect() as connection:
                import_reviews = getattr(olist, "import_reviews", None)
                self.assertIsNotNone(import_reviews)
                self.assertEqual(
                    import_reviews(connection, archive_path), {"order_reviews": 4}
                )
                self.assertEqual(
                    import_reviews(connection, archive_path), {"order_reviews": 0}
                )
                self.assertEqual(
                    set(inspect(connection).get_table_names()),
                    {"customers", "orders", "order_reviews"},
                )
                result = connection.execute(
                    text(
                        "SELECT orders.order_id, order_reviews.review_score FROM orders "
                        "LEFT JOIN order_reviews ON orders.order_id = order_reviews.order_id"
                    )
                ).all()
                self.assertEqual(
                    dict(result),
                    {
                        "answer": 5,
                        "created": 4,
                        "review-id": 2,
                        "tie": 4,
                        "invalid": None,
                    },
                )
