"""Persist conversation revisions and claim one turn at a time in MySQL."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.agent.query_context import (
    QueryContext,
    ResultById,
    ResultOrdinal,
    ResultReference,
)
from app.models.base import Base

TURN_LEASE = timedelta(minutes=2)


class Conversation(Base):
    __tablename__ = "agent_conversation"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    turn_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_success_id: Mapped[str | None] = mapped_column(String(36))
    pending_id: Mapped[str | None] = mapped_column(String(36))
    active_id: Mapped[str | None] = mapped_column(String(36))


class ConversationTurn(Base):
    __tablename__ = "agent_conversation_turn"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id"),
        UniqueConstraint("conversation_id", "position"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("agent_conversation.id"), nullable=False, index=True
    )
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    outcome: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


CONVERSATION_TABLES = (Conversation.__table__, ConversationTurn.__table__)


class ConversationNotFound(Exception):
    pass


class ConversationConflict(Exception):
    pass


@dataclass(frozen=True)
class ClaimedTurn:
    turn_id: str
    revision: int
    context: QueryContext
    is_pending: bool = False
    outcome: dict | None = None


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ConversationRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def create(self, owner: str) -> str:
        conversation_id = str(uuid4())
        async with self.sessions.begin() as session:
            session.add(Conversation(id=conversation_id, owner=owner))
        return conversation_id

    async def list_conversations(self, owner: str) -> list[dict]:
        first_question = (
            select(ConversationTurn.query)
            .where(
                ConversationTurn.conversation_id == Conversation.id,
                ConversationTurn.position == 1,
            )
            .scalar_subquery()
            .label("first_question")
        )
        last_activity = (
            select(ConversationTurn.created_at)
            .where(ConversationTurn.conversation_id == Conversation.id)
            .order_by(ConversationTurn.position.desc())
            .limit(1)
            .scalar_subquery()
            .label("last_activity")
        )
        statement = (
            select(Conversation.id, first_question, last_activity)
            .where(Conversation.owner == owner)
            .order_by(last_activity.desc(), Conversation.id.desc())
        )
        async with self.sessions() as session:
            result = await session.execute(statement)
            return [
                {
                    "id": row.id,
                    "title": " ".join(row.first_question.split())[:80]
                    if row.first_question
                    else None,
                    "updated_at": row.last_activity.replace(tzinfo=UTC)
                    if row.last_activity
                    else None,
                }
                for row in result
            ]

    async def _get(
        self,
        session: AsyncSession,
        conversation_id: str,
        owner: str,
        *,
        lock: bool = False,
    ) -> Conversation:
        conversation = await session.get(
            Conversation, conversation_id, with_for_update=lock
        )
        if conversation is None or conversation.owner != owner:
            raise ConversationNotFound
        return conversation

    async def history(self, conversation_id: str, owner: str) -> dict:
        async with self.sessions() as session:
            conversation = await self._get(session, conversation_id, owner)
            statement = (
                select(ConversationTurn)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.outcome.is_not(None),
                )
                .order_by(ConversationTurn.position.desc())
                .limit(30)
            )
            return {
                "id": conversation.id,
                "revision": conversation.revision,
                "turns": [
                    {
                        "id": turn.id,
                        "query": turn.query,
                        "outcome": turn.outcome,
                        "created_at": turn.created_at.replace(tzinfo=UTC),
                    }
                    for turn in reversed((await session.scalars(statement)).all())
                ],
            }

    async def claim(
        self,
        conversation_id: str,
        owner: str,
        request_id: str,
        revision: int,
        query: str,
    ) -> ClaimedTurn:
        now = utc_now()
        async with self.sessions.begin() as session:
            conversation = await self._get(session, conversation_id, owner, lock=True)
            existing = await session.scalar(
                select(ConversationTurn).where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.request_id == request_id,
                )
            )
            if existing and existing.query != query:
                raise ConversationConflict("请求编号已用于另一条问题。")
            if existing and existing.outcome is not None:
                return ClaimedTurn(
                    existing.id,
                    conversation.revision,
                    QueryContext(),
                    outcome=existing.outcome,
                )

            if conversation.active_id:
                active = await session.get(ConversationTurn, conversation.active_id)
                if active and active.created_at + TURN_LEASE > now:
                    raise ConversationConflict("上一轮仍在查询，请稍后再试。")
                if active and active.outcome is None:
                    active.outcome = {
                        "status": "interrupted",
                        "message": "上一次查询中断。",
                    }
                conversation.active_id = None

            if existing:
                return ClaimedTurn(
                    existing.id,
                    conversation.revision,
                    QueryContext(),
                    outcome=existing.outcome,
                )
            if revision != conversation.revision:
                raise ConversationConflict("会话已有更新，请以最新记录为准。")

            baseline_id = conversation.pending_id or conversation.last_success_id
            context = QueryContext()
            if baseline_id:
                baseline = await session.get(ConversationTurn, baseline_id)
                context = QueryContext.model_validate(baseline.outcome["context"])

            turn_id = str(uuid4())
            conversation.turn_number += 1
            session.add(
                ConversationTurn(
                    id=turn_id,
                    conversation_id=conversation_id,
                    request_id=request_id,
                    query=query,
                    created_at=now,
                    position=conversation.turn_number,
                )
            )
            conversation.active_id = turn_id
            return ClaimedTurn(
                turn_id, revision, context, is_pending=bool(conversation.pending_id)
            )

    async def query_result(
        self, conversation_id: str, owner: str, reference: ResultReference
    ) -> dict | None:
        async with self.sessions() as session:
            conversation = await self._get(session, conversation_id, owner)
            if reference == "latest":
                if conversation.last_success_id is None:
                    return None
                turn = await session.get(ConversationTurn, conversation.last_success_id)
            else:
                result_id = ConversationTurn.outcome["result_id"].as_string()
                statement = select(ConversationTurn).where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.outcome["status"].as_string().in_(("ok", "empty")),
                    result_id.is_not(None),
                    func.coalesce(ConversationTurn.outcome["action"].as_string(), "")
                    != "reference",
                )
                if isinstance(reference, ResultById):
                    statement = statement.where(result_id == str(reference.result_id))
                if isinstance(reference, ResultOrdinal):
                    statement = statement.offset(reference.ordinal - 1)
                turn = await session.scalar(
                    statement.order_by(ConversationTurn.position).limit(1)
                )
            if turn and turn.outcome and turn.outcome.get("result_id"):
                return turn.outcome
            return None

    async def recent_context(self, conversation_id: str, owner: str) -> list[dict]:
        async with self.sessions() as session:
            await self._get(session, conversation_id, owner)
            statement = (
                select(ConversationTurn.query, ConversationTurn.outcome)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.outcome.is_not(None),
                )
                .order_by(ConversationTurn.position.desc())
                .limit(4)
            )
            recent = []
            for query, outcome in (await session.execute(statement)).all():
                if outcome.get("action") == "reset":
                    break
                rows = outcome.get("data")
                recent.append(
                    {
                        "question": query[:300],
                        "status": outcome["status"],
                        "message": outcome.get("message", "")[:200],
                        "result_id": outcome.get("result_id"),
                        "context": outcome.get("context"),
                        "time_coverage": outcome.get("time_coverage"),
                        "comparison_period": outcome.get("comparison_period"),
                        "row_count": len(rows) if isinstance(rows, list) else None,
                    }
                )
            return recent[::-1]

    async def finish(
        self, conversation_id: str, owner: str, turn_id: str, outcome: dict
    ) -> int:
        async with self.sessions.begin() as session:
            conversation = await self._get(session, conversation_id, owner, lock=True)
            if conversation.active_id != turn_id:
                raise ConversationConflict("本轮的执行已经过期。")
            turn = await session.get(ConversationTurn, turn_id)
            turn.outcome = outcome
            status = outcome["status"]
            if status in ("ok", "empty"):
                conversation.last_success_id = turn_id
                conversation.pending_id = None
            elif status == "clarification":
                conversation.pending_id = turn_id
            elif status == "notice" and outcome.get("action") == "reset":
                conversation.last_success_id = None
                conversation.pending_id = None
            conversation.active_id = None
            conversation.revision += 1
            return conversation.revision
