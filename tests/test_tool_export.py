import csv
import io
import json
from decimal import Decimal
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from uuid import uuid4

from app.tools.export_data import export_result, render_export


class ToolExportTests(TestCase):
    def test_csv_preserves_decimal_text_and_neutralizes_formula_strings(self):
        source = {
            "result_id": str(uuid4()),
            "data": [
                {"=header": "=1+1", "amount": Decimal("-10.50"), "text": " +SUM(A1)"},
                {"=header": "@cmd", "amount": "-1.25", "extra": "新列"},
            ],
        }
        output = render_export(source, "csv")
        self.assertTrue(output.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(output.decode("utf-8-sig"))))
        self.assertEqual(
            rows,
            [
                ["'=header", "amount", "text", "extra"],
                ["'=1+1", "-10.50", "' +SUM(A1)", ""],
                ["'@cmd", "-1.25", "", "新列"],
            ],
        )

    def test_json_download_preserves_raw_rows_without_including_sql(self):
        rows = [{"州": "SP", "gmv_brl": "10.20", "value": None}]
        source = {
            "result_id": str(uuid4()),
            "data": rows,
            "sql": "SELECT private_context",
            "truncated": True,
        }
        self.assertEqual(json.loads(render_export(source, "json")), rows)
        self.assertEqual(
            export_result(source, "json"),
            {
                "format": "json",
                "result_id": source["result_id"],
                "row_count": 1,
                "truncated": True,
            },
        )

    def test_empty_and_invalid_exports(self):
        self.assertEqual(json.loads(render_export({"data": []}, "json")), [])
        with self.assertRaises(ValueError):
            render_export({"data": "invalid"}, "csv")


@skipUnless(find_spec("aiosqlite"), "requires optional SQLite test driver")
class ExportHttpTests(IsolatedAsyncioTestCase):
    async def test_export_endpoint_checks_conversation_and_owner(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.api.routers.conversation_router import (
            OWNER_COOKIE,
            get_conversation_repository,
            owner_for,
        )
        from app.api.routers.export_router import export_router
        from app.models.base import Base
        from app.repositories.mysql.meta.conversation_repository import (
            CONVERSATION_TABLES,
            ConversationRepository,
        )

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all, tables=CONVERSATION_TABLES
            )
        repository = ConversationRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        owner = owner_for("correct-browser-token")
        conversation = await repository.create(owner)
        other = await repository.create(owner)
        turn = await repository.claim(conversation, owner, "one", 0, "销售额")
        result_id = str(uuid4())
        await repository.finish(
            conversation,
            owner,
            turn.turn_id,
            {
                "status": "ok",
                "result_id": result_id,
                "context": {},
                "data": [{"gmv_brl": "10.20"}],
            },
        )
        app = FastAPI()
        app.include_router(export_router)
        app.dependency_overrides[get_conversation_repository] = lambda: repository
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            path = f"/api/conversations/{conversation}/results/{result_id}/export?format=json"
            self.assertEqual((await client.get(path)).status_code, 404)
            client.cookies.set(OWNER_COOKIE, "other-browser-token")
            self.assertEqual((await client.get(path)).status_code, 404)
            client.cookies.set(OWNER_COOKIE, "correct-browser-token")
            response = await client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), [{"gmv_brl": "10.20"}])
            self.assertIn("attachment", response.headers["content-disposition"])
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(
                (await client.get(path.replace(conversation, other))).status_code, 404
            )
            self.assertEqual(
                (await client.get(path.replace("json", "csv"))).text,
                "\ufeffgmv_brl\r\n10.20\r\n",
            )
