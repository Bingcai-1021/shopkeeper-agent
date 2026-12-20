"""Internal CLI for evidence-backed feedback triage and verification.

This is intentionally not exposed as an unauthenticated HTTP admin endpoint.
"""

import argparse
import asyncio
import json
from uuid import UUID

from app.agent.feedback import FeedbackCategory, FeedbackReview
from app.agent.sql_cases import CaseEvidence
from app.clients.mysql_client_manager import meta_mysql_client_manager
from app.models.base import Base
from app.repositories.mysql.meta.conversation_repository import CONVERSATION_TABLES
from app.repositories.mysql.meta.feedback_repository import (
    FEEDBACK_TABLES,
    FeedbackRepository,
)


async def run(args):
    meta_mysql_client_manager.init()
    try:
        async with meta_mysql_client_manager.engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=(*CONVERSATION_TABLES, *FEEDBACK_TABLES),
            )
        repository = FeedbackRepository(meta_mysql_client_manager.session_factory)

        if args.command == "list":
            records = await repository.list(status=args.status, limit=args.limit)
            print(
                json.dumps(
                    [
                        {
                            "id": record.id,
                            "status": record.status,
                            "verdict": record.verdict,
                            "turn_id": record.turn_id,
                            "comment": record.comment[:120],
                            "reasons": record.user_reasons,
                        }
                        for record in records
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return

        record = await repository.get(args.feedback_id)
        if record is None:
            raise SystemExit("反馈不存在。")
        if args.command == "show":
            print(
                json.dumps(
                    record.as_dict(include_snapshot=True),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return

        evidence = None
        if args.reference or args.details:
            if not args.reference or not args.details:
                raise SystemExit("独立证据需要同时提供 --reference 和 --details。")
            evidence = CaseEvidence(
                reference=args.reference,
                details=args.details,
                expected=args.expected,
                observed=args.observed,
            )
        review = FeedbackReview(
            decision=args.decision,
            root_cause=args.root_cause,
            severity=args.severity,
            reviewer=args.reviewer,
            review_note=args.note,
            evidence=evidence,
            resolution=args.resolution,
            eval_case_id=args.eval_case_id,
            sql_case_id=args.sql_case_id,
            duplicate_of=UUID(args.duplicate_of) if args.duplicate_of else None,
            expected_revision=args.expected_revision,
        )
        reviewed = await repository.review(args.feedback_id, review)
        print(
            json.dumps(
                reviewed.as_dict(include_snapshot=True),
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    finally:
        await meta_mysql_client_manager.close()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    listing = commands.add_parser("list")
    listing.add_argument("--status")
    listing.add_argument("--limit", type=int, default=50)

    for name in ("show", "review"):
        command = commands.add_parser(name)
        command.add_argument("feedback_id")
        if name == "show":
            continue
        command.add_argument(
            "--decision",
            required=True,
            choices=["triaged", "verified", "rejected", "duplicate", "fixed"],
        )
        command.add_argument(
            "--root-cause",
            choices=[category.value for category in FeedbackCategory],
        )
        command.add_argument("--severity", choices=["low", "medium", "high"])
        command.add_argument("--reviewer", required=True)
        command.add_argument("--note", required=True)
        command.add_argument("--reference")
        command.add_argument("--details")
        command.add_argument("--expected")
        command.add_argument("--observed")
        command.add_argument(
            "--resolution",
            choices=["regression_case", "sql_case", "documentation", "none"],
        )
        command.add_argument("--eval-case-id")
        command.add_argument("--sql-case-id")
        command.add_argument("--duplicate-of")
        command.add_argument("--expected-revision", type=int)
    return root


if __name__ == "__main__":
    asyncio.run(run(parser().parse_args()))
