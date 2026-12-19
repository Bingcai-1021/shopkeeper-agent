"""Explicit administrator workflow for reviewed SQL experience (never executes case SQL)."""

import argparse
import asyncio
import json
from pathlib import Path

from yaml import safe_load

from app.agent.sql_cases import CaseDraft, CaseEvidence, SQLCaseRetriever
from app.clients.mysql_client_manager import meta_mysql_client_manager
from app.models.base import Base
from app.repositories.mysql.meta.sql_case_repository import (
    SQL_CASE_TABLES,
    SQLCaseRepository,
)


def read_drafts(path: Path) -> list[CaseDraft]:
    payload = safe_load(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "cases" in payload:
        payload = payload["cases"]
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or not payload:
        raise ValueError("案例文件应为单项或非空案例列表。")
    return [CaseDraft.model_validate(item) for item in payload]


async def _index(repository: SQLCaseRepository) -> int:
    from app.clients.embedding_client_manager import embedding_client_manager
    from app.clients.es_client_manager import es_client_manager
    from app.clients.qdrant_client_manager import qdrant_client_manager
    from app.conf.app_config import app_config
    from app.repositories.es.sql_case_es_repository import SQLCaseESIndex
    from app.repositories.qdrant.sql_case_qdrant_repository import SQLCaseQdrantIndex

    embedding_client_manager.init()
    qdrant_client_manager.init()
    es_client_manager.init()
    try:
        return await SQLCaseRetriever(
            repository,
            embedding_client_manager.client,
            SQLCaseQdrantIndex(
                qdrant_client_manager.client,
                embedding_size=app_config.qdrant.embedding_size,
            ),
            SQLCaseESIndex(es_client_manager.client),
        ).index_verified()
    finally:
        await qdrant_client_manager.close()
        await es_client_manager.close()


async def run(args):
    meta_mysql_client_manager.init()
    try:
        async with meta_mysql_client_manager.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=SQL_CASE_TABLES)
        repository = SQLCaseRepository(meta_mysql_client_manager.session_factory)
        match args.command:
            case "import":
                result = [
                    await repository.create(draft) for draft in read_drafts(args.path)
                ]
            case "edit":
                drafts = read_drafts(args.path)
                if len(drafts) != 1:
                    raise ValueError("编辑时只能提供一条 SQL 案例。")
                result = await repository.edit(
                    args.case_id, drafts[0], expected_revision=args.revision
                )
            case "verify":
                evidence = CaseEvidence(
                    reference=args.reference,
                    details=args.details,
                    expected=args.expected,
                    observed=args.observed,
                )
                result = await repository.verify(
                    args.case_id,
                    args.reviewer,
                    evidence,
                    expected_revision=args.revision,
                )
            case "reject" | "invalidate":
                method = getattr(repository, args.command)
                result = await method(
                    args.case_id,
                    args.reviewer,
                    args.reason,
                    expected_revision=args.revision,
                )
            case "get":
                result = await repository.get(args.case_id)
            case "history":
                result = await repository.revisions(args.case_id)
            case "index":
                print(
                    json.dumps(
                        {"indexed": await _index(repository)}, ensure_ascii=False
                    )
                )
                return
        if isinstance(result, list):
            output = [item.model_dump(mode="json") for item in result]
        else:
            output = result.model_dump(mode="json") if result else None
        print(json.dumps(output, ensure_ascii=False, indent=2))
    finally:
        await meta_mysql_client_manager.close()


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    import_command = commands.add_parser("import", help="导入待审核草稿")
    import_command.add_argument("path", type=Path)
    edit = commands.add_parser("edit", help="编辑并重置审核状态")
    edit.add_argument("case_id")
    edit.add_argument("path", type=Path)
    edit.add_argument("--revision", type=int, required=True)
    verify = commands.add_parser("verify", help="凭独立证据审核 SQL 案例")
    verify.add_argument("case_id")
    verify.add_argument("--reviewer", required=True)
    verify.add_argument("--revision", type=int, required=True)
    verify.add_argument("--reference", required=True)
    verify.add_argument("--details", required=True)
    verify.add_argument("--expected")
    verify.add_argument("--observed")
    for command in ("reject", "invalidate"):
        change = commands.add_parser(command)
        change.add_argument("case_id")
        change.add_argument("--reviewer", required=True)
        change.add_argument("--reason", required=True)
        change.add_argument("--revision", type=int, required=True)
    for command in ("get", "history"):
        commands.add_parser(command).add_argument("case_id")
    commands.add_parser("index", help="重建已审核且口径版本有效的 SQL 案例索引")
    return result


if __name__ == "__main__":
    asyncio.run(run(parser().parse_args()))
