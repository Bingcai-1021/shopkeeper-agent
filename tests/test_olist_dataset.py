from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from sqlalchemy import create_engine, text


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
            finally:
                engine.dispose()
