"""Authoritative and revisioned SQL experience repository."""

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.agent.sql_cases import (
    CaseDraft,
    CaseEvidence,
    SQLCase,
    current_sql_case_fingerprint,
    is_evaluation_duplicate,
    normalize_question,
    normalize_sql,
    validate_case_sql,
)
from app.models.base import Base


class SQLCaseRecord(Base):
    __tablename__ = "agent_sql_case"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    fingerprint: Mapped[str | None] = mapped_column(String(64), index=True)
    family: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    split: Mapped[str] = mapped_column(String(20), nullable=False)
    question_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    sql_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SQLCaseRevision(Base):
    __tablename__ = "agent_sql_case_revision"

    case_id: Mapped[str] = mapped_column(
        ForeignKey("agent_sql_case.id"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)


SQL_CASE_TABLES = (
    SQLCaseRecord.__table__,
    SQLCaseRevision.__table__,
)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _keys(draft: CaseDraft) -> tuple[str, str]:
    try:
        sql = normalize_sql(draft.sql)
    except ValueError:
        sql = " ".join(draft.sql.split())
    return _digest(normalize_question(draft.question)), _digest(sql)


class SQLCaseRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def _assert_distinct(
        self, session: AsyncSession, draft: CaseDraft, *, case_id: str | None = None
    ) -> None:
        if draft.split == "train" and is_evaluation_duplicate(
            draft.question, draft.family
        ):
            raise ValueError("SQL 案例与保留评测题目或评测家族重合。")
        question_key, sql_key = _keys(draft)
        query = select(SQLCaseRecord).where(
            (SQLCaseRecord.question_key == question_key)
            | (SQLCaseRecord.sql_key == sql_key)
            | (SQLCaseRecord.family == draft.family.casefold())
        )
        if case_id:
            query = query.where(SQLCaseRecord.id != case_id)
        for item in (await session.scalars(query)).all():
            if item.question_key == question_key or item.sql_key == sql_key:
                raise ValueError("SQL 案例的问题或 SQL 与已有案例重复。")
            if (item.split == "train") != (draft.split == "train"):
                raise ValueError("同一 SQL 案例家族不能横跨训练和评测集合。")

    @staticmethod
    def _record(case: SQLCase) -> dict:
        question_key, sql_key = _keys(case)
        return {
            "revision": case.revision,
            "status": case.status,
            "fingerprint": case.fingerprint,
            "family": case.family.casefold(),
            "split": case.split,
            "question_key": question_key,
            "sql_key": sql_key,
            "record": case.model_dump(mode="json"),
            "updated_at": case.updated_at,
        }

    async def create(self, draft: CaseDraft | dict) -> SQLCase:
        draft = CaseDraft.model_validate(draft)
        now = _now()
        case = SQLCase(
            **draft.model_dump(), id=uuid4(), revision=1, created_at=now, updated_at=now
        )
        try:
            async with self.sessions.begin() as session:
                await self._assert_distinct(session, draft)
                session.add(SQLCaseRecord(id=str(case.id), **self._record(case)))
                await session.flush()
                session.add(
                    SQLCaseRevision(
                        case_id=str(case.id),
                        revision=1,
                        record=case.model_dump(mode="json"),
                    )
                )
        except IntegrityError as error:
            raise ValueError("SQL 案例问题或 SQL 重复。") from error
        return case

    async def get(self, case_id: str | UUID) -> SQLCase | None:
        async with self.sessions() as session:
            record = await session.get(SQLCaseRecord, str(case_id))
            return SQLCase.model_validate(record.record) if record else None

    async def revisions(self, case_id: str | UUID) -> list[SQLCase]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(SQLCaseRevision)
                .where(SQLCaseRevision.case_id == str(case_id))
                .order_by(SQLCaseRevision.revision)
            )
            return [SQLCase.model_validate(row.record) for row in rows]

    async def _lock(
        self, session: AsyncSession, case_id: str | UUID, expected_revision: int | None
    ) -> tuple[SQLCaseRecord, SQLCase]:
        record = await session.get(SQLCaseRecord, str(case_id), with_for_update=True)
        if record is None:
            raise ValueError("SQL 案例不存在。")
        if expected_revision is not None and record.revision != expected_revision:
            raise ValueError("SQL 案例已更新，请重新审阅最新版本。")
        return record, SQLCase.model_validate(record.record)

    def _write_revision(
        self, session: AsyncSession, record: SQLCaseRecord, case: SQLCase
    ):
        for field, value in self._record(case).items():
            setattr(record, field, value)
        session.add(
            SQLCaseRevision(
                case_id=str(case.id),
                revision=case.revision,
                record=case.model_dump(mode="json"),
            )
        )

    async def edit(
        self, case_id: str | UUID, draft: CaseDraft | dict, *, expected_revision=None
    ) -> SQLCase:
        draft = CaseDraft.model_validate(draft)
        try:
            async with self.sessions.begin() as session:
                record, previous = await self._lock(session, case_id, expected_revision)
                await self._assert_distinct(session, draft, case_id=str(previous.id))
                case = SQLCase(
                    **draft.model_dump(),
                    id=previous.id,
                    revision=previous.revision + 1,
                    created_at=previous.created_at,
                    updated_at=_now(),
                )
                self._write_revision(session, record, case)
        except IntegrityError as error:
            raise ValueError("SQL 案例问题或 SQL 重复。") from error
        return case

    async def verify(
        self,
        case_id: str | UUID,
        reviewer: str,
        evidence: CaseEvidence | dict,
        *,
        fingerprint: str | None = None,
        expected_revision: int | None = None,
    ) -> SQLCase:
        reviewer = reviewer.strip()
        if not reviewer:
            raise ValueError("请提供审核者。")
        evidence = CaseEvidence.model_validate(evidence)
        current = current_sql_case_fingerprint()
        if fingerprint is not None and fingerprint != current:
            raise ValueError("SQL 案例的元数据版本已过期。")
        async with self.sessions.begin() as session:
            record, previous = await self._lock(session, case_id, expected_revision)
            if previous.status != "draft":
                raise ValueError("只有待审核草稿可以验证。")
            draft = CaseDraft.model_validate(
                previous.model_dump(include=set(CaseDraft.model_fields))
            )
            await self._assert_distinct(session, draft, case_id=str(previous.id))
            validate_case_sql(previous.sql, previous.context)
            if (
                evidence.expected is not None
                and evidence.reference.lstrip().casefold().startswith("select")
            ):
                if normalize_sql(evidence.reference) == normalize_sql(previous.sql):
                    raise ValueError("独立对账 SQL 不能与候选 SQL 相同。")
            case = previous.model_copy(
                update={
                    "status": "verified",
                    "revision": previous.revision + 1,
                    "fingerprint": current,
                    "reviewer": reviewer,
                    "evidence": evidence,
                    "updated_at": _now(),
                }
            )
            self._write_revision(session, record, case)
        return case

    async def _close(
        self,
        case_id: str | UUID,
        reviewer: str,
        reason: str,
        status: str,
        *,
        expected_revision: int | None = None,
    ) -> SQLCase:
        if not reviewer.strip() or not reason.strip():
            raise ValueError("请提供审核者和原因。")
        async with self.sessions.begin() as session:
            record, previous = await self._lock(session, case_id, expected_revision)
            required = "draft" if status == "rejected" else "verified"
            if previous.status != required:
                raise ValueError("该 SQL 案例无法进行指定的状态变更。")
            case = previous.model_copy(
                update={
                    "status": status,
                    "revision": previous.revision + 1,
                    "reviewer": reviewer.strip(),
                    "review_reason": reason.strip(),
                    "updated_at": _now(),
                }
            )
            self._write_revision(session, record, case)
        return case

    async def reject(
        self, case_id: str | UUID, reviewer: str, reason: str, *, expected_revision=None
    ) -> SQLCase:
        return await self._close(
            case_id, reviewer, reason, "rejected", expected_revision=expected_revision
        )

    async def invalidate(
        self, case_id: str | UUID, reviewer: str, reason: str, *, expected_revision=None
    ) -> SQLCase:
        return await self._close(
            case_id,
            reviewer,
            reason,
            "invalidated",
            expected_revision=expected_revision,
        )

    async def list_train(self) -> list[SQLCase]:
        """All train examples, used by the evaluation/fixture leakage guard."""
        async with self.sessions() as session:
            rows = await session.scalars(
                select(SQLCaseRecord)
                .where(SQLCaseRecord.split == "train")
                .order_by(SQLCaseRecord.updated_at.desc(), SQLCaseRecord.id)
            )
            return [SQLCase.model_validate(row.record) for row in rows]

    async def list_verified(
        self, fingerprint: str, *, case_ids=None, limit: int | None = None
    ) -> list[SQLCase]:
        if fingerprint != current_sql_case_fingerprint():
            return []
        async with self.sessions() as session:
            query = (
                select(SQLCaseRecord)
                .where(
                    SQLCaseRecord.status == "verified",
                    SQLCaseRecord.fingerprint == fingerprint,
                    SQLCaseRecord.split == "train",
                )
                .order_by(SQLCaseRecord.updated_at.desc(), SQLCaseRecord.id)
            )
            if case_ids is not None:
                query = query.where(SQLCaseRecord.id.in_(case_ids))
            if limit is not None:
                query = query.limit(limit)
            cases = [
                SQLCase.model_validate(row.record)
                for row in (await session.scalars(query)).all()
            ]
        return [
            case
            for case in cases
            if case.status == "verified"
            and case.evidence is not None
            and case.reviewer
            and case.fingerprint == fingerprint
            and not is_evaluation_duplicate(case.question, case.family)
        ]
