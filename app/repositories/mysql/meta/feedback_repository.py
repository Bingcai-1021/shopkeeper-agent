"""Owner-scoped user feedback with human review and audit history."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.agent.feedback import (
    FeedbackReview,
    FeedbackStatus,
    FeedbackSubmission,
)
from app.models.base import Base


class AgentFeedback(Base):
    __tablename__ = "agent_feedback"
    __table_args__ = (UniqueConstraint("owner", "turn_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation.id"), nullable=False, index=True
    )
    turn_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation_turn.id"), nullable=False, index=True
    )
    result_id: Mapped[str | None] = mapped_column(String(36))
    trace_id: Mapped[str | None] = mapped_column(String(64))
    original_request_id: Mapped[str | None] = mapped_column(String(36))
    client_request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    verdict: Mapped[str] = mapped_column(String(20), nullable=False)
    user_reasons: Mapped[list] = mapped_column(JSON, nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    expected_context: Mapped[dict | None] = mapped_column(JSON)
    expected_result: Mapped[list | None] = mapped_column(JSON)
    suggested_sql: Mapped[str | None] = mapped_column(Text)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=FeedbackStatus.NEW.value, index=True
    )
    root_cause: Mapped[str | None] = mapped_column(String(32))
    severity: Mapped[str | None] = mapped_column(String(16))
    reviewer: Mapped[str | None] = mapped_column(String(100))
    review_note: Mapped[str | None] = mapped_column(Text)
    review_evidence: Mapped[dict | None] = mapped_column(JSON)
    resolution: Mapped[str | None] = mapped_column(String(32))
    eval_case_id: Mapped[str | None] = mapped_column(String(120), index=True)
    sql_case_id: Mapped[str | None] = mapped_column(String(120), index=True)
    duplicate_of: Mapped[str | None] = mapped_column(String(36))
    review_history: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)

    def as_user_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "verdict": self.verdict,
            "reasons": self.user_reasons,
            "comment": self.comment,
            "status": self.status,
            "revision": self.revision,
            "created_at": self.created_at.replace(tzinfo=UTC),
            "updated_at": self.updated_at.replace(tzinfo=UTC),
        }

    def as_dict(self, *, include_snapshot: bool = False) -> dict[str, Any]:
        result = {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "result_id": self.result_id,
            "trace_id": self.trace_id,
            "verdict": self.verdict,
            "reasons": self.user_reasons,
            "comment": self.comment,
            "status": self.status,
            "root_cause": self.root_cause,
            "severity": self.severity,
            "reviewer": self.reviewer,
            "review_note": self.review_note,
            "resolution": self.resolution,
            "eval_case_id": self.eval_case_id,
            "sql_case_id": self.sql_case_id,
            "revision": self.revision,
            "created_at": self.created_at.replace(tzinfo=UTC),
            "updated_at": self.updated_at.replace(tzinfo=UTC),
            "reviewed_at": (
                self.reviewed_at.replace(tzinfo=UTC) if self.reviewed_at else None
            ),
        }
        if include_snapshot:
            result["snapshot"] = self.snapshot
        return result


FEEDBACK_TABLES = (AgentFeedback.__table__,)


class FeedbackConflict(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class FeedbackRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def upsert(
        self,
        *,
        owner: str,
        conversation_id: str,
        turn_id: str,
        submission: FeedbackSubmission,
        snapshot: dict[str, Any],
    ) -> AgentFeedback:
        now = _now()
        payload = submission.model_dump(mode="json")
        snapshot_result = snapshot.get("result") or {}
        async with self.sessions.begin() as session:
            existing = await session.scalar(
                select(AgentFeedback)
                .where(
                    AgentFeedback.owner == owner,
                    AgentFeedback.turn_id == turn_id,
                )
                .with_for_update()
            )
            if existing is not None:
                if existing.client_request_id == str(submission.client_request_id):
                    return existing
                if existing.status != FeedbackStatus.NEW.value:
                    raise FeedbackConflict("该反馈已经开始核验，不能直接修改。")
                existing.client_request_id = str(submission.client_request_id)
                existing.verdict = payload["verdict"]
                existing.user_reasons = payload["reasons"]
                existing.comment = payload["comment"]
                existing.expected_context = payload["expected_context"]
                existing.expected_result = payload["expected_result"]
                existing.suggested_sql = payload["suggested_sql"]
                existing.snapshot = snapshot
                existing.result_id = snapshot_result.get("result_id")
                existing.trace_id = snapshot.get("trace_id")
                existing.original_request_id = snapshot.get("original_request_id")
                existing.status = FeedbackStatus.NEW.value
                existing.root_cause = None
                existing.severity = None
                existing.reviewer = None
                existing.review_note = None
                existing.review_evidence = None
                existing.resolution = None
                existing.eval_case_id = None
                existing.sql_case_id = None
                existing.duplicate_of = None
                existing.review_history = []
                existing.revision += 1
                existing.updated_at = now
                existing.reviewed_at = None
                return existing

            record = AgentFeedback(
                id=str(uuid4()),
                owner=owner,
                conversation_id=conversation_id,
                turn_id=turn_id,
                result_id=snapshot_result.get("result_id"),
                trace_id=snapshot.get("trace_id"),
                original_request_id=snapshot.get("original_request_id"),
                client_request_id=str(submission.client_request_id),
                verdict=payload["verdict"],
                user_reasons=payload["reasons"],
                comment=payload["comment"],
                expected_context=payload["expected_context"],
                expected_result=payload["expected_result"],
                suggested_sql=payload["suggested_sql"],
                snapshot=snapshot,
                status=FeedbackStatus.NEW.value,
                review_history=[],
                revision=1,
                created_at=now,
                updated_at=now,
            )
            session.add(record)
            return record

    async def get(
        self, feedback_id: str | UUID, *, owner: str | None = None
    ) -> AgentFeedback | None:
        async with self.sessions() as session:
            record = await session.get(AgentFeedback, str(feedback_id))
            if record is None:
                return None
            if owner is not None and record.owner != owner:
                return None
            return record

    async def get_for_turn(
        self, owner: str, turn_id: str
    ) -> AgentFeedback | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(AgentFeedback).where(
                    AgentFeedback.owner == owner,
                    AgentFeedback.turn_id == turn_id,
                )
            )

    async def list(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[AgentFeedback]:
        query = select(AgentFeedback).order_by(
            AgentFeedback.created_at.desc(), AgentFeedback.id.desc()
        )
        if status is not None:
            query = query.where(AgentFeedback.status == status)
        query = query.limit(min(max(limit, 1), 500))
        async with self.sessions() as session:
            return list((await session.scalars(query)).all())

    async def review(
        self,
        feedback_id: str | UUID,
        review: FeedbackReview,
    ) -> AgentFeedback:
        now = _now()
        payload = review.model_dump(mode="json")
        async with self.sessions.begin() as session:
            record = await session.get(
                AgentFeedback, str(feedback_id), with_for_update=True
            )
            if record is None:
                raise ValueError("反馈不存在。")
            if (
                review.expected_revision is not None
                and record.revision != review.expected_revision
            ):
                raise FeedbackConflict("反馈已更新，请先重新查看最新版本。")
            if review.decision == "triaged":
                if record.status != FeedbackStatus.NEW.value:
                    raise ValueError("只有新反馈可以分诊。")
            elif review.decision == "verified":
                if record.status not in (
                    FeedbackStatus.NEW.value,
                    FeedbackStatus.TRIAGED.value,
                ):
                    raise ValueError("只有新反馈或已分诊反馈可以确认。")
                if (
                    record.verdict == "incorrect"
                    and review.root_cause is None
                ):
                    raise ValueError("错误反馈确认时必须填写根因分类。")
            elif review.decision == "fixed":
                if record.status != FeedbackStatus.VERIFIED.value:
                    raise ValueError("只有已确认反馈可以标记修复完成。")
            elif record.status != FeedbackStatus.NEW.value and (
                record.status != FeedbackStatus.TRIAGED.value
            ):
                raise ValueError("当前反馈状态不允许关闭。")

            if review.decision == "triaged":
                record.status = FeedbackStatus.TRIAGED.value
                record.root_cause = payload["root_cause"]
                record.severity = payload["severity"]
                record.reviewer = payload["reviewer"]
                record.review_note = payload["review_note"]
            elif review.decision == "verified":
                record.status = FeedbackStatus.VERIFIED.value
                record.root_cause = payload["root_cause"] or record.root_cause
                record.severity = payload["severity"] or record.severity
                record.reviewer = payload["reviewer"]
                record.review_note = payload["review_note"]
                record.review_evidence = payload["evidence"]
                record.resolution = payload["resolution"]
                record.eval_case_id = payload["eval_case_id"]
                record.sql_case_id = payload["sql_case_id"]
            elif review.decision == "fixed":
                record.status = FeedbackStatus.FIXED.value
                record.reviewer = payload["reviewer"]
                record.review_note = payload["review_note"]
                record.review_evidence = payload["evidence"] or record.review_evidence
                record.resolution = payload["resolution"] or record.resolution
                record.eval_case_id = payload["eval_case_id"] or record.eval_case_id
                record.sql_case_id = payload["sql_case_id"] or record.sql_case_id
            elif review.decision == "duplicate":
                record.status = FeedbackStatus.DUPLICATE.value
                record.duplicate_of = str(review.duplicate_of)
                record.reviewer = payload["reviewer"]
                record.review_note = payload["review_note"]
            else:
                record.status = FeedbackStatus.REJECTED.value
                record.reviewer = payload["reviewer"]
                record.review_note = payload["review_note"]

            record.reviewed_at = now
            record.updated_at = now
            record.revision += 1
            history = list(record.review_history or [])
            history.append(
                {
                    "decision": review.decision,
                    "reviewer": review.reviewer,
                    "root_cause": payload["root_cause"],
                    "severity": payload["severity"],
                    "note": review.review_note,
                    "resolution": payload["resolution"],
                    "eval_case_id": payload["eval_case_id"],
                    "sql_case_id": payload["sql_case_id"],
                    "reviewed_at": now.isoformat(),
                }
            )
            record.review_history = history
            return record
